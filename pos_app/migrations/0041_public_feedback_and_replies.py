from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def copy_demo_language(apps, schema_editor):
    DemoFeedback = apps.get_model("pos_app", "DemoFeedback")
    for feedback in DemoFeedback.objects.exclude(demo_session__isnull=True).select_related("demo_session").iterator():
        feedback.language_code = feedback.demo_session.language_code
        feedback.save(update_fields=["language_code"])


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("pos_app", "0040_alter_demosession_business_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="demofeedback",
            name="display_name",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="business_name",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="language_code",
            field=models.CharField(default="sw", max_length=2),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="official_reply",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="official_reply_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="official_reply_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="tradecore_feedback_replies",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(copy_demo_language, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="demofeedback",
            name="demo_session",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="feedback",
                to="pos_app.demosession",
            ),
        ),
        migrations.AlterModelOptions(
            name="demofeedback",
            options={
                "ordering": ["-created_at"],
                "verbose_name": "Customer review",
                "verbose_name_plural": "Customer reviews",
            },
        ),
    ]
