from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("pos_app", "0038_demo_session_feedback"),
    ]

    operations = [
        migrations.AddField(
            model_name="demofeedback",
            name="region",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.AddField(
            model_name="demofeedback",
            name="district",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]
