from django.utils.translation import gettext as _
"""Optional lot and device tracking for existing location stock."""
from datetime import date
from django.db import transaction
from django.db.models import Sum, F
from django.utils import timezone
from .models import ProductProfile, ProductBatch, DeviceRecord, DeviceIdentifier, ProductStock, RetailAudit

def tracking_flags(product):
    profile = ProductProfile.objects.filter(product=product).first()
    return (bool(profile and profile.track_batches), bool(profile and profile.track_devices))

def require_untracked(product):
    if any(tracking_flags(product)):
        raise ValueError(_("Bidhaa hii ina ufuatiliaji wa batch au serial. Rekodi zake lazima zisawazishwe kabla ya operesheni hii."))

def register_batch(*, product, location, lot, expiry, quantity, actor):
    if not lot or quantity <= 0 or product.duka_id != location.duka_id:
        raise ValueError(_("Taarifa za batch si sahihi."))
    with transaction.atomic():
        stock = ProductStock.objects.select_for_update().filter(bidhaa=product, location=location).first()
        total = ProductBatch.objects.filter(product=product, location=location).aggregate(v=Sum("quantity"))["v"] or 0
        if not stock or total + quantity > stock.quantity:
            raise ValueError(_("Idadi ya batch imezidi stock ya eneo hili."))
        row, created = ProductBatch.objects.get_or_create(product=product, location=location, lot=lot,
            defaults={"expiry": expiry, "quantity": 0})
        row = ProductBatch.objects.select_for_update().get(pk=row.pk)
        if not created and row.expiry != expiry:
            raise ValueError(_("Tarehe ya batch hii inatofautiana na iliyohifadhiwa."))
        row.quantity += quantity
        row.save(update_fields=["quantity"])
        RetailAudit.objects.create(duka_id=product.duka_id, actor=actor, product=product,
            event="batch_registered", details={"lot": lot, "quantity": quantity, "location": location.pk})

def register_device(*, product, location, serial, imei1, imei2, actor, warranty_months):
    codes = [v for v in (serial, imei1, imei2) if v]
    if not codes or len(set(codes)) != len(codes) or product.duka_id != location.duka_id:
        raise ValueError(_("Weka serial au IMEI halali zisizojirudia."))
    if any(v and (len(v) != 15 or not v.isdecimal()) for v in (imei1, imei2)):
        raise ValueError(_("IMEI iwe na tarakimu 15."))
    with transaction.atomic():
        stock = ProductStock.objects.select_for_update().filter(bidhaa=product, location=location).first()
        count = DeviceRecord.objects.filter(product=product, location=location, sale__isnull=True).count()
        if not stock or count >= stock.quantity:
            raise ValueError(_("Hakuna stock ya ziada ya kusajili kifaa hiki."))
        device = DeviceRecord.objects.create(product=product, location=location, serial=serial,
            imei1=imei1, imei2=imei2, warranty_months=warranty_months)
        for code in codes:
            DeviceIdentifier.objects.create(duka_id=product.duka_id, device=device, value=code)
        RetailAudit.objects.create(duka_id=product.duka_id, actor=actor, product=product,
            event="device_registered", details={"device": device.pk})

def consume_tracking(*, product, location, quantity, codes, actor):
    """Called inside checkout's transaction while the product is locked."""
    batches, devices = tracking_flags(product)
    if not batches and not devices: return [], []
    if not location:
        raise ValueError(_("Bidhaa inayofuatiliwa inahitaji eneo la mauzo."))
    stock = ProductStock.objects.select_for_update().filter(bidhaa=product, location=location).first()
    if not stock: raise ValueError(_("Stock ya eneo hili haipo."))
    assigned, audit_ids = [], []
    if batches:
        rows = list(ProductBatch.objects.select_for_update().filter(product=product, location=location, quantity__gt=0)
                    .order_by(F("expiry").asc(nulls_last=True), "pk"))
        if sum(r.quantity for r in rows) != stock.quantity:
            raise ValueError(_("Sajili batch za stock yote ya bidhaa hii kabla ya kuuza."))
        valid = [r for r in rows if not r.expiry or r.expiry >= timezone.localdate()]
        if sum(r.quantity for r in valid) < quantity:
            raise ValueError(_("Stock halali haitoshi. Bidhaa zilizoisha muda haziuzwi."))
        left = quantity
        for row in valid:
            take = min(left, row.quantity)
            row.quantity -= take
            row.save(update_fields=["quantity"])
            audit = RetailAudit.objects.create(duka_id=product.duka_id, actor=actor, product=product,
                event="batch_sold", details={"batch": row.pk, "quantity": take})
            audit_ids.append(audit.pk)
            left -= take
            if not left: break
    if devices:
        available = DeviceRecord.objects.select_for_update().filter(product=product, location=location, sale__isnull=True)
        if available.count() != stock.quantity:
            raise ValueError(_("Sajili serial za stock yote ya bidhaa hii kabla ya kuuza."))
        if not isinstance(codes, list) or len(codes) != quantity or len(set(codes)) != quantity:
            raise ValueError(_("Weka serial au IMEI moja kwa kila kifaa kinachouzwa."))
        for code in codes:
            identifier = DeviceIdentifier.objects.filter(duka_id=product.duka_id, value=code).first()
            if not identifier or not available.filter(pk=identifier.device_id).exists() or identifier.device_id in [d.pk for d in assigned]:
                raise ValueError(_("Serial au IMEI haipo kwenye stock ya eneo hili."))
            assigned.append(identifier.device)
    return assigned, audit_ids


def restore_tracking(*, sale, quantity, already_returned, actor):
    """Restore a complete tracked sale using its recorded batch and device identities."""
    product = sale.bidhaa
    batches, devices = tracking_flags(product)
    if not batches and not devices:
        return
    if quantity != sale.idadi or already_returned or not sale.stock_location_id:
        raise ValueError(_("Rejesho la bidhaa inayofuatiliwa linahitaji kurejesha mauzo yote ya mstari huu."))
    if batches:
        allocations = list(RetailAudit.objects.filter(product=product, event="batch_sold",
            details__sale=sale.pk).values_list("details", flat=True))
        if sum(int(a["quantity"]) for a in allocations) != quantity:
            raise ValueError(_("Rekodi za batch za mauzo haya hazijakamilika."))
        for allocation in allocations:
            row = ProductBatch.objects.select_for_update().get(pk=allocation["batch"],
                product=product, location_id=sale.stock_location_id)
            row.quantity += int(allocation["quantity"])
            row.save(update_fields=["quantity"])
    if devices:
        records = DeviceRecord.objects.select_for_update().filter(sale=sale, product=product)
        if records.count() != quantity:
            raise ValueError(_("Rekodi za serial za mauzo haya hazijakamilika."))
        records.update(sale=None)
    RetailAudit.objects.create(duka_id=product.duka_id, actor=actor, product=product,
        event="tracked_sale_returned", details={"sale": sale.pk, "quantity": quantity})
