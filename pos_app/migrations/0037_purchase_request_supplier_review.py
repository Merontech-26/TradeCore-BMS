from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("pos_app", "0036_product_import_receipt"),
    ]

    operations = [
        migrations.AlterField(
            model_name="purchaserequest",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"),
                    ("APPROVED", "Approved"),
                    ("CHANGES_REQUESTED", "Changes Requested"),
                    ("REJECTED", "Rejected"),
                    ("CANCELLED", "Cancelled"),
                ],
                db_index=True,
                default="PENDING",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="purchaserequest",
            name="supplier_name",
            field=models.CharField(blank=True, default="", max_length=160),
        ),
        migrations.AddField(
            model_name="purchaserequest",
            name="supplier_phone",
            field=models.CharField(blank=True, default="", max_length=30),
        ),
        migrations.AddField(
            model_name="purchaserequest",
            name="requested_delivery_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="purchaserequest",
            name="reviewer_note",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="purchaserequestitem",
            name="store_stock",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="purchaserequestitem",
            name="shop_stock",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="purchaserequestitem",
            name="received_last_30_days",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="purchaserequestitem",
            name="sold_last_30_days",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
