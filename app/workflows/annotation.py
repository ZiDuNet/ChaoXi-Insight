"""Draw detection and deployment geometry onto a frame for vision models."""

from math import isfinite
from uuid import UUID

from app.workflows.graph import slot_shapes

MAX_OBJECTS = 64
_COLORS = (
    (0, 200, 0),
    (255, 140, 0),
    (0, 190, 255),
    (200, 0, 200),
    (0, 0, 255),
    (255, 0, 0),
)
_DETECTION_COLORS = ((48, 60, 220), (0, 170, 255), (200, 80, 220), (0, 200, 255), (255, 120, 40))


def _box_points(box, width, height):
    try:
        left, top, right, bottom = (float(value) for value in box)
    except (TypeError, ValueError):
        return None
    left, right = sorted((max(0.0, min(width, left)), max(0.0, min(width, right))))
    top, bottom = sorted((max(0.0, min(height, top)), max(0.0, min(height, bottom))))
    if right - left < 1 or bottom - top < 1:
        return None
    return round(left), round(top), round(right), round(bottom)


def _point(value, width, height):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None
    return round(max(0.0, min(1.0, x)) * width), round(max(0.0, min(1.0, y)) * height)


def _polygon_points(points, width, height):
    if not isinstance(points, (list, tuple)) or len(points) < 3:
        return None
    result = [_point(point, width, height) for point in points]
    return None if any(point is None for point in result) else result


def annotate_image(image, objects=(), regions=(), lines=()):
    """Return a copy of ``image`` with boxes, regions and warning lines drawn.

    ``objects`` use detector pixel coordinates; ``regions`` and ``lines`` use
    the normalized deployment geometry (0..1).  Labels fall back to ``#index``
    when the detector label is not ASCII, because OpenCV's text renderer does
    not support CJK glyphs.
    """
    import cv2
    import numpy as np

    canvas = image.copy()
    height, width = canvas.shape[:2]
    overlay = canvas.copy()
    for polygon in regions or ():
        points = _polygon_points(polygon, width, height)
        if not points:
            continue
        cv2.fillPoly(overlay, [np.array(points, dtype="int32")], (0, 140, 255))
    if regions:
        canvas = cv2.addWeighted(overlay, 0.18, canvas, 0.82, 0)
    for polygon in regions or ():
        points = _polygon_points(polygon, width, height)
        if points:
            cv2.polylines(canvas, [np.array(points, dtype="int32")], True, (0, 110, 255), 2,
                          cv2.LINE_AA)
    for line in lines or ():
        if not isinstance(line, (list, tuple)) or len(line) != 2:
            continue
        start, end = _point(line[0], width, height), _point(line[1], width, height)
        if start and end:
            cv2.line(canvas, start, end, (0, 0, 255), 2, cv2.LINE_AA)
    for index, item in enumerate(list(objects or ())[:MAX_OBJECTS]):
        if not isinstance(item, dict):
            continue
        points = _box_points(item.get("box"), width, height)
        if not points:
            continue
        left, top, right, bottom = points
        color = _COLORS[index % len(_COLORS)]
        cv2.rectangle(canvas, (left, top), (right, bottom), color, 2, cv2.LINE_AA)
        label = str(item.get("label") or "")
        text = f"#{index + 1}" + (f" {label}" if label.isascii() else "")
        score = item.get("score")
        try:
            text += f" {float(score):.2f}"
        except (TypeError, ValueError):
            pass
        baseline = max(12, top - 5)
        cv2.putText(canvas, text, (left + 3, baseline), cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1,
                    cv2.LINE_AA)
    return canvas


def _draw_label(pixels, text, origin, color):
    import cv2

    if not text:
        return
    scale, thickness = 0.5, 1
    (width, height), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
    x = max(0, min(origin[0], pixels.shape[1] - width - 4))
    y = max(height + 4, origin[1])
    cv2.rectangle(pixels, (x, y - height - 4), (x + width + 4, y + baseline - 2), color, -1)
    cv2.putText(pixels, text, (x + 2, y - 2), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255),
                thickness, cv2.LINE_AA)


# Bump when the annotation style changes so old copies are not served after a
# deployment.  The asset itself never changes, so the version lives in the name.
EVIDENCE_VERSION = "v2"


def evidence_cache_path(asset_id):
    """Where the annotated copy of an alarm image is cached (immutable per asset)."""
    from app.workflows.resources import root

    key = UUID(str(asset_id)).hex
    return root() / "evidence" / key[:2] / (key + f".{EVIDENCE_VERSION}.jpg")


def _evidence_signature(data, geometry):
    import hashlib
    import json

    basis = json.dumps({"data": data, "geometry": geometry}, sort_keys=True,
                       ensure_ascii=False, default=str)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


def annotated_event_bytes(asset, event):
    """Draw the event's detection boxes and deployment geometry over its evidence image.

    Returns ``None`` when there is nothing to draw so callers can fall back to
    the original photo instead of sending a blank image.
    """
    if asset is None or event is None:
        return None
    from app.workflows.resources import atomic_file, image_path

    data = event.data if isinstance(event.data, dict) else {}
    binding = getattr(event, "binding", None)
    geometry = binding.geometry if binding and isinstance(binding.geometry, dict) else {}
    signature = _evidence_signature(data, geometry)
    cache = evidence_cache_path(asset.pk)
    signature_path = cache.with_name(cache.name + ".sig")
    try:
        cached = cache.read_bytes() if signature_path.read_text(encoding="ascii") == signature else None
    except OSError:
        cached = None
    if cached:
        return cached

    fact = data.get("fact") if isinstance(data.get("fact"), dict) else {}
    # Draw the slot the event fired on first, then every other deployment slot.
    # Evidence must always show the fence/line the operator configured, even
    # when the triggering fact is a detection without a region reference.
    slots = []
    for key in ("region", "line"):
        value = fact.get(key)
        if not isinstance(value, str) or not value:
            value = data.get(key)
        if isinstance(value, str) and value:
            slots.append(value)
    slots.extend(geometry.keys())
    shapes = []
    for name in dict.fromkeys(slots):
        shapes.extend(slot_shapes(geometry.get(name)))
    objects = data.get("objects")
    if not shapes and not (isinstance(objects, list) and objects):
        return None
    try:
        payload = image_path(asset.pk).read_bytes()
    except OSError:
        return None
    import cv2
    import numpy as np

    pixels = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
    if pixels is None or not pixels.size:
        return None
    height, width = pixels.shape[:2]
    drawn = False
    for shape in shapes:
        if not isinstance(shape, list) or len(shape) < 2:
            continue
        points = []
        for point in shape:
            if (not isinstance(point, (list, tuple)) or len(point) != 2
                    or any(type(value) not in (int, float) or not isfinite(value) for value in point)):
                points = []
                break
            points.append([int(round(point[0] * width)), int(round(point[1] * height))])
        if len(points) < 2:
            continue
        contour = np.array(points, dtype=np.int32).reshape((-1, 1, 2))
        if len(points) == 2:
            cv2.polylines(pixels, [contour], False, (0, 140, 255), 2, cv2.LINE_AA)
        else:
            overlay = pixels.copy()
            cv2.fillPoly(overlay, [contour], (0, 190, 0))
            cv2.addWeighted(overlay, 0.28, pixels, 0.72, 0, pixels)
            cv2.polylines(pixels, [contour], True, (0, 190, 0), 2, cv2.LINE_AA)
        drawn = True
    if isinstance(objects, list):
        for index, item in enumerate(objects[:MAX_OBJECTS]):
            if not isinstance(item, dict):
                continue
            box = item.get("box")
            if (not isinstance(box, (list, tuple)) or len(box) != 4
                    or any(type(value) not in (int, float) or not isfinite(value) for value in box)):
                continue
            left, top, right, bottom = (int(round(value)) for value in box)
            x1 = max(0, min(width - 1, min(left, right)))
            x2 = max(0, min(width - 1, max(left, right)))
            y1 = max(0, min(height - 1, min(top, bottom)))
            y2 = max(0, min(height - 1, max(top, bottom)))
            if x1 == x2 or y1 == y2:
                continue
            color = _DETECTION_COLORS[index % len(_DETECTION_COLORS)]
            cv2.rectangle(pixels, (x1, y1), (x2, y2), color, 2)
            label = str(item.get("label") or "")[:80]
            score = item.get("score")
            if type(score) in (int, float) and isfinite(score):
                label = f"{label} {float(score):.2f}".strip()
            _draw_label(pixels, label, (x1, y1), color)
            drawn = True
    if not drawn:
        return None
    ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        return None
    payload = encoded.tobytes()
    try:
        atomic_file(cache, lambda output: output.write(payload))
        atomic_file(signature_path, lambda output: output.write(signature.encode("ascii")))
    except OSError:
        pass
    return payload
