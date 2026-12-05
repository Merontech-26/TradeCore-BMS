import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("pos_app", "0035_proformas_legacy_balances_and_payment_audit"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ProductImportReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("sha256", models.CharField(max_length=64)),
                ("original_filename", models.CharField(blank=True, default="", max_length=255)),
                ("products_created", models.PositiveIntegerField(default=0)),
                ("imported_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("duka", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="product_import_receipts", to="pos_app.duka")),
                ("imported_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "Product import receipt",
                "verbose_name_plural": "Product import receipts",
            },
        ),
        migrations.AddConstraint(
            model_name="productimportreceipt",
            constraint=models.UniqueConstraint(fields=("duka", "sha256"), name="uniq_product_import_file_per_duka"),
        ),
    ]
