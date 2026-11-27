from django.db import migrations, models

from app.utils.biz_domain import infer_domain


def classify_existing(apps, schema_editor):
    BizAlgorithmModel = apps.get_model("app", "BizAlgorithmModel")
    for biz in BizAlgorithmModel.objects.all().only("id", "name", "post_process", "domain"):
        domain = infer_domain(biz.name, biz.post_process)
        if domain != biz.domain:
            BizAlgorithmModel.objects.filter(id=biz.id).update(domain=domain)


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0004_counting_and_runtime"),
    ]

    operations = [
        migrations.AddField(
            model_name="bizalgorithmmodel",
            name="domain",
            field=models.CharField(
                choices=[
                    ("perimeter", "周界防范"),
                    ("personnel", "人员管理"),
                    ("vehicle", "车辆通行"),
                    ("safety", "安全生产"),
                    ("general", "综合其他"),
                ],
                db_index=True,
                default="general",
                max_length=20,
                verbose_name="业务域",
            ),
        ),
        migrations.RunPython(classify_existing, migrations.RunPython.noop),
    ]
