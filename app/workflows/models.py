import uuid

from django.db import models


class Workflow(models.Model):
    name = models.CharField(max_length=120, unique=True)
    description = models.TextField(blank=True, default="")
    draft = models.JSONField(default=dict)
    draft_revision = models.PositiveIntegerField(default=1)
    active_version = models.ForeignKey("WorkflowVersion", null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")
    archived = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wf_definition"


class WorkflowVersion(models.Model):
    workflow = models.ForeignKey(Workflow, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    graph = models.JSONField()
    models_snapshot = models.JSONField(default=dict)
    publisher_id = models.PositiveBigIntegerField()
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_version"
        constraints = [models.UniqueConstraint(fields=("workflow", "number"), name="wf_version_number")]


class WorkflowBinding(models.Model):
    stream = models.ForeignKey("StreamModel", on_delete=models.CASCADE, related_name="workflow_bindings")
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    geometry = models.JSONField(default=dict)
    overrides = models.JSONField(default=dict, blank=True)
    fps = models.FloatField(default=2)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wf_binding"
        constraints = [models.UniqueConstraint(fields=("stream", "name"), name="wf_binding_name")]


class WorkflowConnector(models.Model):
    name = models.CharField(max_length=120, unique=True)
    url = models.URLField(max_length=400)
    token_env = models.CharField(max_length=80, blank=True, default="")
    enabled = models.BooleanField(default=True)

    class Meta:
        db_table = "wf_connector"


class WorkflowKnowledge(models.Model):
    collection = models.CharField(max_length=100, db_index=True)
    title = models.CharField(max_length=160)
    text = models.TextField()
    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wf_knowledge"


class WorkflowAsset(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.SET_NULL)
    path = models.CharField(max_length=250, unique=True)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    size = models.PositiveBigIntegerField()
    captured_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "wf_asset"


class WorkflowEvent(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.SET_NULL)
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    binding = models.ForeignKey(WorkflowBinding, null=True, on_delete=models.SET_NULL)
    asset = models.ForeignKey(WorkflowAsset, null=True, on_delete=models.PROTECT)
    alarm = models.OneToOneField("AlarmModel", null=True, on_delete=models.SET_NULL, related_name="workflow_event")
    kind = models.CharField(max_length=64)
    title = models.CharField(max_length=180)
    status = models.CharField(max_length=24, default="observed")
    severity = models.CharField(max_length=16, default="info")
    notify_policy = models.CharField(max_length=12, blank=True, default="")
    review_policy = models.CharField(max_length=12, blank=True, default="")
    reviewed_by_id = models.PositiveBigIntegerField(null=True)
    reviewed_at = models.DateTimeField(null=True)
    data = models.JSONField(default=dict)
    occurred_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wf_event"
        indexes = [models.Index(fields=("stream", "-occurred_at"), name="wf_event_camera_time"),
                   models.Index(fields=("kind", "-occurred_at"), name="wf_event_kind_time"),
                   models.Index(fields=("-occurred_at", "id"), name="wf_event_time")]


class WorkflowJob(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.SET_NULL)
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    binding = models.ForeignKey(WorkflowBinding, null=True, on_delete=models.SET_NULL)
    asset = models.ForeignKey(WorkflowAsset, null=True, on_delete=models.PROTECT)
    occurred_at = models.DateTimeField()
    payload = models.JSONField(default=dict)
    trace = models.JSONField(default=list)
    lane = models.CharField(max_length=8, default="local")
    status = models.CharField(max_length=12, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(db_index=True)
    claim = models.CharField(max_length=32, blank=True, default="")
    error = models.CharField(max_length=240, blank=True, default="")
    failures = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_job"
        indexes = [models.Index(fields=("lane", "status", "available_at"), name="wf_job_ready"),
                   models.Index(fields=("stream", "occurred_at"), name="wf_job_camera_time"),
                   models.Index(fields=("status", "available_at"), name="wf_job_dispatch")]


class WorkflowJoinReceipt(models.Model):
    batch_id = models.CharField(max_length=32, db_index=True)
    group_id = models.CharField(max_length=64)
    output = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_join_receipt"
        constraints = [models.UniqueConstraint(fields=("batch_id", "group_id"), name="wf_join_receipt_once")]


class WorkflowCoverage(models.Model):
    binding = models.ForeignKey(WorkflowBinding, on_delete=models.CASCADE)
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField()
    observed = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    observed_mask = models.PositiveBigIntegerField(default=0)
    failed_mask = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "wf_coverage"
        constraints = [models.UniqueConstraint(fields=("binding", "version", "started_at"), name="wf_cov_slot")]
        indexes = [models.Index(fields=("binding", "ended_at"), name="wf_cov_time")]


class WorkflowCount(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.SET_NULL)
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    binding = models.ForeignKey(WorkflowBinding, null=True, on_delete=models.SET_NULL)
    counter = models.CharField(max_length=64)
    metric = models.CharField(max_length=80)
    direction = models.CharField(max_length=12, blank=True, default="")
    label = models.CharField(max_length=80, blank=True, default="")
    occurred_at = models.DateTimeField()
    window = models.DateTimeField()
    total = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "wf_count"
        indexes = [models.Index(fields=("stream", "occurred_at"), name="wf_count_camera_time"),
                   models.Index(fields=("metric", "occurred_at"), name="wf_count_metric_time")]


class WorkflowCountSeen(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    binding_id = models.PositiveBigIntegerField()
    counter = models.CharField(max_length=64)
    track_key = models.CharField(max_length=80)
    direction = models.CharField(max_length=12, blank=True, default="")
    first_seen = models.DateTimeField()

    class Meta:
        db_table = "wf_count_seen"
        constraints = [models.UniqueConstraint(fields=("binding_id", "counter", "track_key", "direction"),
                                                name="wf_count_track_once")]


class WorkflowCountBucket(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    stream_id = models.PositiveBigIntegerField(db_index=True)
    binding_id = models.PositiveBigIntegerField()
    version_id = models.PositiveBigIntegerField()
    counter = models.CharField(max_length=64)
    metric = models.CharField(max_length=80)
    direction = models.CharField(max_length=12, blank=True, default="")
    label = models.CharField(max_length=80, blank=True, default="")
    start = models.DateTimeField(db_index=True)
    window_type = models.CharField(max_length=12)
    total = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "wf_count_bucket"
        indexes = [models.Index(fields=("window_type", "metric", "start"), name="wf_bucket_metric_time")]


class WorkflowDataset(models.Model):
    name = models.CharField(max_length=120, unique=True)
    labels = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_dataset"


class WorkflowSample(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    dataset = models.ForeignKey(WorkflowDataset, on_delete=models.PROTECT)
    version = models.ForeignKey(WorkflowVersion, on_delete=models.PROTECT)
    asset = models.ForeignKey(WorkflowAsset, on_delete=models.PROTECT)
    event = models.ForeignKey(WorkflowEvent, null=True, on_delete=models.SET_NULL)
    predictions = models.JSONField(default=list)
    annotations = models.JSONField(default=list)
    provenance = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=12, default="pending")
    reviewer_id = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_sample"
        indexes = [models.Index(fields=("dataset", "status", "-created_at"), name="wf_sample_review")]


class WorkflowDatasetVersion(models.Model):
    dataset = models.ForeignKey(WorkflowDataset, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    labels = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wf_dataset_version"
        constraints = [models.UniqueConstraint(fields=("dataset", "number"), name="wf_dataset_number")]


class WorkflowDatasetItem(models.Model):
    version = models.ForeignKey(WorkflowDatasetVersion, on_delete=models.CASCADE, related_name="items")
    asset = models.ForeignKey(WorkflowAsset, on_delete=models.PROTECT)
    annotations = models.JSONField()
    split = models.CharField(max_length=5)
    sample_id = models.CharField(max_length=32, blank=True, default="")
    sample_revision = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = "wf_dataset_item"
        constraints = [models.UniqueConstraint(fields=("version", "asset"), name="wf_dataset_asset")]


class WorkflowReportSchedule(models.Model):
    name = models.CharField(max_length=120, unique=True)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.CASCADE)
    model = models.ForeignKey("LLMModel", null=True, blank=True, on_delete=models.SET_NULL)
    period = models.CharField(max_length=8)
    hour = models.PositiveSmallIntegerField(default=8)
    enabled = models.BooleanField(default=True)
    last_run = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "wf_report_schedule"


class WorkflowReport(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    schedule = models.ForeignKey(WorkflowReportSchedule, null=True, on_delete=models.SET_NULL)
    stream = models.ForeignKey("StreamModel", null=True, on_delete=models.CASCADE)
    period = models.CharField(max_length=8)
    start = models.DateTimeField()
    end = models.DateTimeField()
    data = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "wf_report"


class WorkflowTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor_id = models.PositiveBigIntegerField(db_index=True)
    payload = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default="queued")
    claim = models.CharField(max_length=32, blank=True, default="")
    available_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    error = models.CharField(max_length=240, blank=True, default="")

    class Meta:
        db_table = "wf_trial"
