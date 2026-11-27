"""Derive whether a camera still has any analysis rule to run."""


def sync_stream_analysis_enabled(stream_id):
    """Keep the persisted camera desired-state aligned with all rule sources.

    A camera can be driven by legacy zones, workflow bindings, or both.  The
    desired state must stay enabled while any source remains, and must be
    cleared once the last source is removed so watchdogs do not resurrect an
    idle pipeline.
    """
    from app.models import StreamModel, ZoneModel
    from app.workflows.models import WorkflowBinding

    try:
        stream_id = int(stream_id)
    except (TypeError, ValueError):
        return False
    if not StreamModel.objects.filter(pk=stream_id).exists():
        return False
    has_zone = ZoneModel.objects.filter(stream_id=stream_id, state=1).exists()
    has_workflow = WorkflowBinding.objects.filter(
        stream_id=stream_id, enabled=True, version__workflow__archived=False).exists()
    desired = 1 if (has_zone or has_workflow) else 0
    StreamModel.objects.filter(pk=stream_id).exclude(analysis_enabled=desired).update(analysis_enabled=desired)
    return True
