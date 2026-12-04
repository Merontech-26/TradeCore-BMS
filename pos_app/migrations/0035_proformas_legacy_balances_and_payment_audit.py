from decimal import Decimal

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Sum


def capture_existing_customer_balances(apps, schema_editor):
    """Preserve old aggregate debt without assigning it to an unknown invoice."""
    alias = schema_editor.connection.alias
    Customer = apps.get_model("pos_app", "Mteja")
    Sale = apps.get_model("pos_app", "Mauzo")
    Payment = apps.get_model("pos_app", "SalePayment")
    OpeningBalance = apps.get_model("pos_app", "CustomerOpeningBalance")

    invoice_totals = {}
    for row in (
        Sale.objects.using(alias)
        .exclude(namba_ya_invoice__isnull=True)
        .exclude(namba_ya_invoice="")
        .values("duka_id", "mteja_id", "namba_ya_invoice")
        .annotate(total=Sum("jumla_pesa_iliyopokelewa"))
        .iterator()
    ):
        invoice_totals[(row["duka_id"], row["mteja_id"], row["namba_ya_invoice"])] = Decimal(row["total"] or 0)

    payment_totals = {}
    for row in (
        Payment.objects.using(alias)
        .values("duka_id", "mteja_id", "invoice_number")
        .annotate(total=Sum("amount"))
        .iterator()
    ):
        payment_totals[(row["duka_id"], row["mteja_id"], row["invoice_number"])] = Decimal(row["total"] or 0)

    known_due_by_customer = {}
    for key, invoice_total in invoice_totals.items():
        if key not in payment_totals:
            continue
        customer_key = key[:2]
        known_due_by_customer[customer_key] = known_due_by_customer.get(customer_key, Decimal("0.00")) + max(
            invoice_total - payment_totals[key], Decimal("0.00")
        )

    for customer in Customer.objects.using(alias).all().iterator():
        balance = Decimal(customer.outstanding_balance or 0).quantize(Decimal("0.01"))
        if balance <= 0:
            continue

        known_invoice_due = known_due_by_customer.get((customer.duka_id, customer.pk), Decimal("0.00"))
        opening_amount = max(balance - known_invoice_due, Decimal("0.00"))
        if opening_amount > 0:
            OpeningBalance.objects.using(alias).get_or_create(
                mteja_id=customer.pk,
                defaults={
                    "duka_id": customer.duka_id,
                    "opening_amount": opening_amount,
                    "remaining_amount": opening_amount,
                    "note": "Legacy customer balance captured during migration.",
                },
            )


class Migration(migrations.Migration):
    dependencies = [
        ("pos_app", "0034_profile_lock_screensaver_accept_video"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="CustomerOpeningBalance",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("opening_amount", models.DecimalField(decimal_places=2, max_digits=12, validators=[django.core.validators.MinValueValidator(Decimal("0.00"))])),
                ("remaining_amount", models.DecimalField(decimal_places=2, max_digits=12, validators=[django.core.validators.MinValueValidator(Decimal("0.00"))])),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("note", models.CharField(blank=True, default="Legacy customer balance captured during migration.", max_length=255)),
                ("duka", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="customer_opening_balances", to="pos_app.duka")),
                ("mteja", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="opening_balance_record", to="pos_app.mteja")),
            ],
            options={"verbose_name": "Customer opening balance", "verbose_name_plural": "Customer opening balances"},
        ),
        migrations.CreateModel(
            name="CustomerOpeningPayment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=12, validators=[django.core.validators.MinValueValidator(Decimal("0.01"))])),
                ("payment_method", models.CharField(choices=[("CASH", "Cash (Pesa Mkononi)"), ("MPESA", "M-Pesa"), ("TIGOPESA", "Tigo Pesa"), ("AIRTELMONEY", "Airtel Money"), ("BANK", "Bank Transfer / Kadi"), ("CREDIT", "Mkopo (Credit)")], default="CASH", max_length=20)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("idempotency_key", models.CharField(blank=True, max_length=100, null=True, unique=True)),
                ("is_voided", models.BooleanField(db_index=True, default=False)),
                ("voided_at", models.DateTimeField(blank=True, null=True)),
                ("void_reason", models.CharField(blank=True, default="", max_length=255)),
                ("correction_of", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="corrections", to="pos_app.customeropeningpayment")),
                ("duka", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="customer_opening_payments", to="pos_app.duka")),
                ("mteja", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="opening_balance_payments", to="pos_app.mteja")),
                ("opening_balance", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="payments", to="pos_app.customeropeningbalance")),
                ("recorded_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="opening_payments_recorded", to=settings.AUTH_USER_MODEL)),
                ("voided_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="opening_payments_voided", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["created_at", "pk"]},
        ),
        migrations.AddIndex(
            model_name="customeropeningpayment",
            index=models.Index(fields=["duka", "mteja", "created_at"], name="cust_open_pay_time_idx"),
        ),
        migrations.AddField(
            model_name="salepayment",
            name="is_voided",
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name="salepayment",
            name="voided_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="salepayment",
            name="void_reason",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="salepayment",
            name="voided_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="sale_payments_voided", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="salepayment",
            name="correction_of",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="corrections", to="pos_app.salepayment"),
        ),
        migrations.CreateModel(
            name="Proforma",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.CharField(db_index=True, max_length=50, unique=True)),
                ("status", models.CharField(choices=[("OPEN", "Open"), ("CONVERTED", "Converted to invoice"), ("CANCELLED", "Cancelled")], db_index=True, default="OPEN", max_length=20)),
                ("currency", models.CharField(default="TZS", max_length=10)),
                ("subtotal", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("discount_type", models.CharField(choices=[("TZS", "TZS (Pesa)"), ("PERCENT", "Asilimia (%)")], default="TZS", max_length=10)),
                ("discount_input", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("discount_amount", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("markup_type", models.CharField(choices=[("TZS", "TZS (Pesa)"), ("PERCENT", "Asilimia (%)")], default="TZS", max_length=10)),
                ("markup_input", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("markup_amount", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("total", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("note", models.CharField(blank=True, default="", max_length=255)),
                ("valid_until", models.DateField(blank=True, null=True)),
                ("converted_invoice_number", models.CharField(blank=True, default="", max_length=50)),
                ("converted_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="proformas_created", to=settings.AUTH_USER_MODEL)),
                ("duka", models.ForeignKey(db_index=True, on_delete=django.db.models.deletion.CASCADE, related_name="proformas", to="pos_app.duka")),
                ("mteja", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="proformas", to="pos_app.mteja")),
            ],
            options={"ordering": ["-created_at", "-pk"]},
        ),
        migrations.AddIndex(
            model_name="proforma",
            index=models.Index(fields=["duka", "status", "created_at"], name="proforma_duka_status_idx"),
        ),
        migrations.CreateModel(
            name="ProformaItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("product_name", models.CharField(max_length=200)),
                ("quantity", models.PositiveIntegerField()),
                ("unit_price", models.DecimalField(decimal_places=2, max_digits=12)),
                ("line_total", models.DecimalField(decimal_places=2, max_digits=12)),
                ("bidhaa", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="proforma_items", to="pos_app.bidhaa")),
                ("proforma", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="items", to="pos_app.proforma")),
            ],
            options={"ordering": ["pk"]},
        ),
        migrations.RunPython(capture_existing_customer_balances, migrations.RunPython.noop),
    ]
