from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app', '0009_workflow_dataset_provenance'),
    ]

    operations = [
        migrations.AddField(
            model_name='workflowbinding',
            name='overrides',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
