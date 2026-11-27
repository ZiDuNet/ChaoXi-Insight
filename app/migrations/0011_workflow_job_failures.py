from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0010_workflowbinding_overrides"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowjob",
            name="failures",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddIndex(
            model_name="workflowjob",
            index=models.Index(fields=["status", "available_at"], name="wf_job_dispatch"),
        ),
    ]
