import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("pos_app", "0037_purchase_request_supplier_review"),
    ]

    operations = [
        migrations.CreateModel(
            name="DemoSession",
            fields=[
                ("token", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("username", models.CharField(max_length=30)),
                ("business_name", models.CharField(max_length=150)),
                ("business_type", models.CharField(choices=[("FASHION", "Fashion & Clothing"), ("COMPUTERS", "Computers & Electronics"), ("SUPERMARKET", "Supermarket / Grocery"), ("COSMETICS", "Cosmetics & Beauty"), ("PHARMACY", "Pharmacy & Health Shop"), ("HARDWARE", "Hardware & Building Materials"), ("RESTAURANT", "Restaurant & Food"), ("STATIONERY", "Stationery & Bookshop"), ("PHONES", "Mobile Phones & Accessories"), ("AUTOPARTS", "Auto Parts"), ("FURNITURE", "Furniture & Home"), ("GENERAL", "General Retail")], max_length=30)),
                ("language_code", models.CharField(default="sw", max_length=2)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("user", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="tradecore_demo_session", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "Demo session",
                "verbose_name_plural": "Demo sessions",
                "ordering": ["-created_at"],
            },
        ),
        migrations.CreateModel(
            name="DemoFeedback",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("rating", models.PositiveSmallIntegerField()),
                ("comment", models.TextField(blank=True, default="")),
                ("allow_public_display", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("demo_session", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="feedback", to="pos_app.demosession")),
            ],
            options={
                "verbose_name": "Demo feedback",
                "verbose_name_plural": "Demo feedback",
                "ordering": ["-created_at"],
            },
        ),
    ]
