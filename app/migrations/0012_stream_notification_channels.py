from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0011_workflow_job_failures"),
    ]

    operations = [
        migrations.AddField(
            model_name="streammodel",
            name="notification_channel_ids",
            field=models.JSONField(blank=True, default=list, verbose_name="告警渠道ID"),
        ),
    ]
