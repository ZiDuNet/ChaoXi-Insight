"""Private workflow files and immutable detector artifacts."""

import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings

from app.services.model_revisions import _digest, artifact_checksums
from app.workflows.graph import GraphError


def root():
    path = Path(os.environ.get("CHAOXI_WORKFLOW_DIR") or
                (Path(os.environ.get("CHAOXI_RUNTIME_DIR") or settings.BASE_DIR / ".runtime") / "workflows")).resolve()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise PermissionError("CHAOXI_WORKFLOW_DIR must have mode 0700")
    return path


def image_path(asset_id):
    key = UUID(str(asset_id)).hex
    return root() / "images" / key[:2] / (key + ".jpg")


def trial_path(trial_id):
    return root() / "trials" / (UUID(str(trial_id)).hex + ".video")


def atomic_file(path, write):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
            write(output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def pinned_artifact(algorithm):
    from app.analysis.worker_pool import resolve_model_path

    source_name = resolve_model_path(algorithm.model_file)
    if not source_name:
        raise GraphError(f"检测模型 {algorithm.name} 的权重文件不存在")
    source = Path(source_name)
    try:
        checksums = artifact_checksums(str(source))
        key = checksums["model"] + ("-" + checksums["weights"] if "weights" in checksums else "")
        target = root() / "weights" / key / ("model" + source.suffix.lower())
        files = [(source, target, checksums["model"])]
        if "weights" in checksums:
            files.append((source.with_suffix(".bin"), target.with_suffix(".bin"), checksums["weights"]))
        for origin, destination, digest in files:
            if not destination.exists():
                def copy(output, path=origin):
                    with path.open("rb") as handle:
                        shutil.copyfileobj(handle, output)

                atomic_file(destination, copy)
            if _digest(destination) != digest:
                destination.unlink(missing_ok=True)
                raise GraphError("模型权重在发布时发生变化，请重试")
        return str(target.relative_to(root())), key
    except (OSError, ValueError) as exc:
        raise GraphError(f"检测模型 {algorithm.name} 无法固定权重，请检查文件及数据目录") from exc


def runtime_models(snapshot):
    result = {}
    for key, value in snapshot.get("detectors", {}).items():
        path = (root() / value["model_file"]).resolve()
        if not path.is_relative_to(root() / "weights"):
            raise GraphError("模型文件不在工作流权重目录")
        if not path.is_file():
            name = value.get("name") or value.get("id") or "未知模型"
            raise GraphError(f"检测模型 {name} 的权重文件缺失，运行时将无法识别")
        result[key] = {**value, "model_file": str(path)}
    return result
