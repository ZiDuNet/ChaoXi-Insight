"""Materialize training samples on disk.

The detection stage already produces the boxes that matter for training, so a
sample node only needs to carry those boxes over.  Each sample is written as a
self-contained YOLO entry: the frame, a ``.txt`` label file and a metadata
sidecar.  A separate labelling/training system can consume the directory
directly, while the database row stays a small index for the console.
"""

import json
import math
import re
from datetime import datetime
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from app.workflows.resources import atomic_file, root

MAX_ITEMS = 512
_UNSAFE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


def _slug(value, fallback="dataset"):
    text = _UNSAFE.sub("-", str(value or "")).strip("-._")
    return (text or fallback)[:48]


def dataset_directory(dataset):
    base = (root() / "datasets").resolve()
    path = (base / f"{int(dataset.pk)}-{_slug(dataset.name)}").resolve()
    if not path.is_relative_to(base):
        raise ValueError("数据集目录不正确")
    return path


def dataset_dir(dataset):
    path = dataset_directory(dataset)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _number(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def annotations_from_objects(objects, width, height):
    """Normalize detector boxes to ``[left, top, right, bottom]`` in 0..1.

    Detector output is pixel based and already offset back to the full frame by
    the detect node.  Duplicate boxes (for example the same object found by two
    models) are collapsed by label + rounded geometry.
    """
    width, height = _number(width), _number(height)
    if not objects or not width or not height or width <= 0 or height <= 0:
        return []
    rows, seen = [], set()
    for item in list(objects)[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        left, top, right, bottom = (_number(value) for value in box)
        if None in (left, top, right, bottom):
            continue
        left = min(width, max(0.0, left)) / width
        top = min(height, max(0.0, top)) / height
        right = min(width, max(0.0, right)) / width
        bottom = min(height, max(0.0, bottom)) / height
        if right - left < 1e-6 or bottom - top < 1e-6:
            continue
        label = str(item.get("label") or "").strip()[:80]
        if not label:
            continue
        normalized = [round(left, 6), round(top, 6), round(right, 6), round(bottom, 6)]
        key = (label, tuple(round(value, 4) for value in normalized))
        if key in seen:
            continue
        seen.add(key)
        score = _number(item.get("score"))
        rows.append({
            "label": label,
            "box": normalized,
            "score": round(min(1.0, max(0.0, score)), 4) if score is not None else 0.0,
        })
    return rows


def yolo_lines(annotations, labels):
    """Render normalized boxes as YOLO ``class cx cy w h`` lines."""
    index = {label: position for position, label in enumerate(labels)}
    lines = []
    for annotation in annotations or []:
        label = annotation.get("label")
        box = annotation.get("box")
        if label not in index or not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        left, top, right, bottom = (_number(value) for value in box)
        if None in (left, top, right, bottom):
            continue
        left, right = max(0.0, min(1.0, left)), max(0.0, min(1.0, right))
        top, bottom = max(0.0, min(1.0, top)), max(0.0, min(1.0, bottom))
        if right - left < 1e-6 or bottom - top < 1e-6:
            continue
        lines.append(f"{index[label]} {(left + right) / 2:.6f} {(top + bottom) / 2:.6f} "
                     f"{right - left:.6f} {bottom - top:.6f}")
    return lines


def _write(path, payload):
    atomic_file(path, lambda output: output.write(payload))


def _write_data_yaml(directory, labels):
    names = "".join(f"  {index}: {json.dumps(label, ensure_ascii=False)}\n"
                    for index, label in enumerate(labels))
    _write(directory / "data.yaml",
           ("path: .\ntrain: images\nval: images\nnames:\n" + names).encode("utf-8"))


def materialize_sample(sample, image_bytes):
    """Write one frame + YOLO label + metadata and return relative paths."""
    dataset = sample.dataset
    directory = dataset_dir(dataset)
    key = sample.asset_id.hex
    image_rel = f"images/{key}.jpg"
    label_rel = f"labels/{key}.txt"
    metadata_rel = f"metadata/{key}.json"
    provenance = sample.provenance or {}
    stream = sample.asset.stream
    workflow = sample.version.workflow
    labels = list(dataset.labels or [])

    _write(directory / image_rel, image_bytes)
    lines = yolo_lines(sample.annotations or [], labels)
    _write(directory / label_rel, ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"))

    metadata = {
        "sample_id": sample.pk,
        "dataset": {"id": dataset.pk, "name": dataset.name, "labels": labels},
        "image": {
            "file": image_rel,
            "width": sample.asset.width,
            "height": sample.asset.height,
            "captured_at": sample.asset.captured_at.isoformat(sep=" "),
        },
        "camera": {
            "id": stream.pk,
            "name": stream.name,
            "nickname": stream.nickname,
            "code": stream.code,
        },
        "workflow": {
            "id": workflow.pk,
            "name": workflow.name,
            "version": sample.version.number,
            "binding_id": provenance.get("binding"),
        },
        "event_id": sample.event_id,
        "reason": provenance.get("reason", ""),
        "annotations": sample.annotations or [],
        "detections": (sample.predictions or [])[:MAX_ITEMS],
        "provenance": provenance,
        "created_at": (sample.created_at or datetime.now()).isoformat(sep=" "),
    }
    _write(directory / metadata_rel,
           json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"))
    _write_data_yaml(directory, labels)
    return {
        "directory": str(directory),
        "image": image_rel,
        "labels": label_rel,
        "metadata": metadata_rel,
        "label_lines": len(lines),
    }


def archive_dataset(dataset):
    """Zip the on-disk dataset directory for download."""
    directory = dataset_dir(dataset)
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.name.startswith("."):
                continue
            archive.write(path, str(path.relative_to(directory)))
    buffer.seek(0)
    return buffer
