import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app", "0006_workflow_foundation")]

    operations = [
        migrations.CreateModel(
            name="WorkflowCountSeen",
            fields=[
                ("id", models.CharField(max_length=32, primary_key=True, serialize=False)),
                ("binding_id", models.PositiveBigIntegerField()),
                ("counter", models.CharField(max_length=64)),
                ("track_key", models.CharField(max_length=80)),
                ("direction", models.CharField(blank=True, default="", max_length=12)),
                ("first_seen", models.DateTimeField()),
            ],
            options={"db_table": "wf_count_seen"},
        ),
        migrations.AddConstraint(
            model_name="workflowcountseen",
            constraint=models.UniqueConstraint(fields=("binding_id", "counter", "track_key", "direction"),
                                               name="wf_count_track_once"),
        ),
    ]
