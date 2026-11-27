import hashlib
from pathlib import Path

EXECUTION_FIELDS = ("model_file", "model_file_size", "labels", "inference_engine", "algorithm_type", "task_type",
                    "device", "input_width", "input_height", "conf_threshold", "iou_threshold")


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def artifact_checksums(model_file):
    from app.analysis.worker_pool import resolve_model_path

    resolved = resolve_model_path(model_file)
    if not resolved:
        raise ValueError("模型文件不存在")
    path = Path(resolved)
    result = {"model": _digest(path)}
    if path.suffix.lower() == ".xml":
        sidecar = path.with_suffix(".bin")
        if not sidecar.is_file():
            raise ValueError("OpenVINO 模型缺少同名 .bin 文件")
        result["weights"] = _digest(sidecar)
    return result


def capture_revision(algorithm):
    from app.models import ModelRevision

    fields = {name: getattr(algorithm, name) for name in EXECUTION_FIELDS}
    checksums = artifact_checksums(algorithm.model_file)
    revision, _ = ModelRevision.objects.get_or_create(algorithm=algorithm, payload=fields, checksums=checksums)
    type(algorithm).objects.filter(pk=algorithm.pk).update(active_revision=revision.pk)
    algorithm.active_revision = revision.pk
    return revision


def rollback_revision(algorithm_id, revision_id):
    from django.db import transaction
    from app.models import AlgorithmModel, ModelRevision

    with transaction.atomic():
        revision = ModelRevision.objects.get(pk=revision_id, algorithm_id=algorithm_id)
        if artifact_checksums(revision.payload["model_file"]) != revision.checksums:
            raise ValueError("模型文件校验不通过，未切换版本")
        AlgorithmModel.objects.filter(pk=algorithm_id).update(**revision.payload, active_revision=revision.pk)
    return revision
