"""Additive retail views using existing business and POS permissions."""
import json
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.template.loader import render_to_string
from django.views.decorators.http import require_http_methods, require_GET
from django.utils.translation import gettext as _
from .business_locations import locations
from .retail_features import FEATURES, SUGGESTED, selected_features
from .models import HeldCart, Duka


@require_GET
def address_options(request):
    data = locations()
    region = request.GET.get("region", "")
    district = request.GET.get("district", "")
    ward = request.GET.get("ward", "")
    districts = data.get(region, {})
    wards = districts.get(district, {})
    return JsonResponse({
        "regions": sorted(data, key=str.casefold),
        "districts": sorted(districts, key=str.casefold),
        "wards": sorted(wards, key=str.casefold),
        "streets": wards.get(ward, []),
    })


def parse_address(post):
    region = (post.get("address_region") or "").strip()
    district = (post.get("address_district") or "").strip()
    ward = (post.get("address_ward") or "").strip()
    street = (post.get("address_street") or "").strip()
    if not region and not district and not ward and not street:
        return {}, None
    from .business_locations import validate_location
    if not validate_location(region, district, ward, street):
        raise ValueError(_("Chagua mkoa, wilaya na kata zinazolingana."))
    return dict(region=region, district=district, ward=ward, street=street), True


def address_text(address, detail=""):
    return ", ".join(x for x in [address.get("region"), address.get("district"),
        address.get("ward"), address.get("street"), detail] if x)


@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def business_features_onboarding(request):
    """Finish the owner's setup before entering the workspace."""
    duka = Duka.objects.filter(mwenye_duka_id=request.user.pk).first()
    if not duka:
        return HttpResponseForbidden()
    if not duka.feature_setup_pending:
        return redirect("dashboard")
    if request.method == "POST":
        chosen = {} if "skip" in request.POST else selected_features(request.POST, duka.business_type)
        duka.business_features = chosen
        duka.feature_setup_pending = False
        duka.save(update_fields=["business_features", "feature_setup_pending"])
        return redirect("/?welcome=1")
    return render(request, "business_features_onboarding.html", {
        "features": FEATURES.items(),
        "selected": duka.business_features or {},
        "suggested": SUGGESTED.get(duka.business_type, []),
        "business": duka,
    })


@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def business_features_view(request):
    from .views import user_can, get_store_profile
    if not (user_can(request, "admin") or Duka.objects.filter(mwenye_duka=request.user).exists()):
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"error": _("Biashara haijapatikana.")}, status=404)
    is_modal = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if request.method == "POST":
        # Keep historical settings outside the current selection list intact.
        allowed = set(SUGGESTED.get(duka.business_type, ()))
        preserved = {key: value for key, value in (duka.business_features or {}).items()
                     if key in FEATURES and key not in allowed}
        duka.business_features = {**preserved, **selected_features(request.POST, duka.business_type)}
        duka.save(update_fields=["business_features"])
        if is_modal:
            return JsonResponse({"ok": True, "message": _("Uteuzi umehifadhiwa.")})
    context = {
        "features": FEATURES.items(), "selected": duka.business_features or {},
        "suggested": SUGGESTED.get(duka.business_type, []),
        "saved": request.method == "POST",
    }
    if is_modal:
        return JsonResponse({"html": render_to_string(
            "partials/business_feature_choices.html", context, request=request
        )})
    return render(request, "retail_features.html", context)


@login_required(login_url="login")
@require_http_methods(["GET", "POST", "DELETE"])
def held_carts_api(request, cart_id=None):
    from .views import user_can, get_store_profile
    if not user_can(request, "admin", "cashier"):
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"error": _("Biashara haijapatikana.")}, status=404)
    scope = HeldCart.objects.filter(duka=duka, owner=request.user)
    if request.method == "GET":
        return JsonResponse({"carts": [{"id": h.pk, "payload": h.payload,
            "created_at": h.created_at.isoformat()} for h in scope[:100]]})
    if request.method == "DELETE":
        if not cart_id:
            return JsonResponse({"error": "Missing ID"}, status=400)
        count, _unused = scope.filter(pk=cart_id).delete()
        return JsonResponse({"ok": bool(count)}, status=200 if count else 404)
    if cart_id:
        return JsonResponse({"error": "Invalid request"}, status=400)
    try:
        if len(request.body) > 100000:
            raise ValueError
        payload = json.loads(request.body)
        cart = payload.get("cart")
        if not isinstance(cart, list) or not 0 < len(cart) <= 100:
            raise ValueError
        from .models import Bidhaa, Mteja
        ids = {int(row["id"]) for row in cart}
        if Bidhaa.all_objects.filter(duka=duka, pk__in=ids).count() != len(ids):
            raise ValueError
        from .retail_catalog import sale_quantity
        for row in cart:
            sale_quantity(row["qty"], row.get("pack_name") or "")
        customer = payload.get("mtejaId") or ""
        if customer and not Mteja.all_objects.filter(duka=duka, pk=customer).exists():
            raise ValueError
        # Prices are for display only. Checkout revalidates stock and prices.
        clean = {key: payload.get(key) for key in (
            "cart", "currentDiscount", "currentMarkup", "currentDiscountType",
            "currentMarkupType", "mtejaId", "customerLabel", "savedAt")}
        held = HeldCart.objects.create(duka=duka, owner=request.user, payload=clean)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return JsonResponse({"error": _("Kikapu si sahihi.")}, status=400)
    return JsonResponse({"id": held.pk}, status=201)

@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def product_profile_view(request, product_id):
    from .views import user_can, get_store_profile
    from .models import Bidhaa, ProductProfile, RetailAudit
    from .retail_catalog import ProductProfileForm
    from django.shortcuts import get_object_or_404, redirect
    if not user_can(request, "admin", "stoo"):
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    duka = get_store_profile(request)
    if not duka: return JsonResponse({"error": _("Biashara haijapatikana.")}, status=404)
    product = get_object_or_404(Bidhaa, pk=product_id, duka=duka)
    profile, _created = ProductProfile.objects.get_or_create(product=product)
    form = ProductProfileForm(request.POST if request.method == "POST" else None, instance=profile, duka=duka)
    from .retail_features import enabled
    if not enabled(duka, "batches") or product.retail_batches.exists():
        form.fields.pop("track_batches", None)
    if not enabled(duka, "devices") or product.retail_devices.exists():
        form.fields.pop("track_devices", None)
    original_flags = (profile.track_batches, profile.track_devices)
    if request.method == "POST" and form.is_valid():
        from .models import StockTransferItem
        enrolling = any(form.cleaned_data.get(k) and not old for k, old in zip(("track_batches", "track_devices"), original_flags))
        if enrolling and not duka.inventory_location_mode:
            form.add_error(None, _("Washa maeneo ya stoo kabla ya ufuatiliaji."))
        elif enrolling and StockTransferItem.objects.filter(bidhaa=product, transfer__completed_at__isnull=True).exists():
            form.add_error(None, _("Kamilisha uhamisho unaosubiri kwanza."))
        else:
            form.save()
            RetailAudit.objects.create(duka=duka, actor=request.user, product=product,
                                       event="product_profile_updated")
            return redirect("retail_product_profile", product_id=product.pk)
    return render(request, "retail_product_profile.html", {"product": product, "form": form})



@login_required(login_url="login")
@require_GET
def product_options(request, product_id):
    from .views import user_can, get_store_profile
    from .models import Bidhaa, ProductProfile
    from .retail_features import enabled
    from django.shortcuts import get_object_or_404
    if not user_can(request, "admin", "cashier", "stoo"):
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    duka = get_store_profile(request)
    if not duka: return JsonResponse({"error": "No business"}, status=404)
    product = get_object_or_404(Bidhaa, pk=product_id, duka=duka)
    profile = ProductProfile.objects.filter(product=product).first()
    return JsonResponse({"packs": profile.packs if profile and enabled(duka, "packs") else [],
        "tiers": profile.wholesale_tiers if profile and enabled(duka, "wholesale") else [],
        "tracked_devices": bool(profile and profile.track_devices and enabled(duka, "devices"))})

@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def tracking_register(request, product_id):
    from .views import user_can, get_store_profile
    from .models import Bidhaa, ProductProfile, StockLocation
    from .retail_tracking import register_batch, register_device
    from django.shortcuts import get_object_or_404, redirect
    from django.db import IntegrityError
    from datetime import date
    if not user_can(request, "admin", "stoo"):
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    duka = get_store_profile(request)
    if not duka: return JsonResponse({"error": "No business"}, status=404)
    product = get_object_or_404(Bidhaa, pk=product_id, duka=duka)
    profile = ProductProfile.objects.filter(product=product).first()
    locations = StockLocation.objects.filter(duka=duka, is_active=True)
    error = ""
    if request.method == "POST":
        try:
            location = locations.get(pk=int(request.POST.get("location", "")))
            if request.POST.get("kind") == "batch" and profile and profile.track_batches:
                expiry = date.fromisoformat(request.POST["expiry"]) if request.POST.get("expiry") else None
                register_batch(product=product, location=location, lot=request.POST.get("lot", "").strip(),
                    expiry=expiry, quantity=int(request.POST.get("quantity", 0)), actor=request.user)
            elif request.POST.get("kind") == "device" and profile and profile.track_devices:
                register_device(product=product, location=location, serial=request.POST.get("serial", "").strip(),
                    imei1=request.POST.get("imei1", "").strip(), imei2=request.POST.get("imei2", "").strip(),
                    warranty_months=profile.warranty_months, actor=request.user)
            else:
                raise ValueError(_("Washa ufuatiliaji unaohusika kwanza."))
            return redirect("retail_tracking", product_id=product.pk)
        except (ValueError, KeyError, StockLocation.DoesNotExist, IntegrityError) as exc:
            error = "Serial tayari ipo." if isinstance(exc, IntegrityError) else str(exc)
    return render(request, "retail_tracking.html", {"product": product, "profile": profile,
        "locations": locations, "error": error})

def open_cash_shift(request):
    """Find this user's open shift in their own business."""
    from .models import CashShift
    profile = getattr(request.user, "profile", None)
    duka = getattr(request.user, "duka", None) or getattr(profile, "duka", None)
    if not duka:
        return None
    return CashShift.objects.filter(duka=duka, cashier=request.user, closed_at__isnull=True).first()


def cash_shift_notice(shift):
    """Format the saved reconciliation for the current viewer's language."""
    difference = shift.difference
    if difference is None:
        return ""
    if difference > 0:
        result = _("Fedha zimezidi")
    elif difference < 0:
        result = _("Fedha zimepungua")
    else:
        result = _("Hakuna tofauti ya fedha")
    return _("%(cashier)s · Zilizotarajiwa: TZS %(expected)s · Zilizohesabiwa: TZS %(counted)s · %(result)s: TZS %(difference)s") % {
        "cashier": shift.cashier.get_username(), "expected": f"{shift.expected_cash:,.2f}",
        "counted": f"{shift.counted_cash:,.2f}", "result": result,
        "difference": f"{abs(difference):,.2f}",
    }


def notify_cash_shift_closed(shift):
    from django.contrib.auth import get_user_model
    from django.db.models import Q
    from django.urls import reverse
    from .models import Notification
    # The owner and active business administrators receive the reconciliation.
    recipients = get_user_model().objects.filter(is_active=True).filter(
        Q(pk=shift.duka.mwenye_duka_id) | Q(profile__duka_id=shift.duka_id, profile__ni_admin=True)
    ).distinct()
    Notification.objects.bulk_create([
        Notification(recipient=user, title="Cash shift closed", message=cash_shift_notice(shift),
                     notification_type="SYSTEM", link_url=reverse("cash_shift_report", args=[shift.pk]))
        for user in recipients
    ])


@login_required(login_url="login")
@require_GET
def cash_shift_report(request, shift_id):
    from .views import get_profile_role, get_store_profile
    from .models import CashShift
    from django.shortcuts import get_object_or_404
    duka = get_store_profile(request)
    role = get_profile_role(request.user)
    if not duka or role not in {"admin", "cashier"}:
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    scope = CashShift.objects.filter(duka=duka, closed_at__isnull=False)
    if role != "admin":
        scope = scope.filter(cashier=request.user)
    shift = get_object_or_404(scope.select_related("cashier"), pk=shift_id)
    return render(request, "cash_shift_report.html", {"shift": shift,
        "difference_absolute": abs(shift.difference) if shift.difference is not None else None})


@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def cash_shift_view(request):
    from .views import user_can, get_store_profile
    from .models import CashShift, Mauzo, SalePayment, CustomerOpeningPayment
    from .retail_features import enabled
    from django.db import IntegrityError
    from django.db.models import Sum
    from django.utils import timezone
    from decimal import Decimal, InvalidOperation
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"error": _("Biashara haijapatikana.")}, status=403)
    scope = CashShift.objects.filter(duka=duka, cashier=request.user)
    current_shift = scope.filter(closed_at__isnull=True).first()
    if not user_can(request, "admin", "cashier") and not current_shift:
        return JsonResponse({"error": _("Huna ruhusa.")}, status=403)
    if not enabled(duka, "shift") and not current_shift:
        return JsonResponse({"error": _("Zamu za fedha hazijawashwa.")}, status=403)
    error = ""
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            def money(name, signed=False):
                try:
                    value = Decimal(request.POST.get(name) or "0")
                except InvalidOperation:
                    raise ValueError(_("Kiasi si sahihi.")) from None
                if not value.is_finite() or abs(value) > Decimal("999999999999") or (not signed and value < 0):
                    raise ValueError(_("Kiasi si sahihi."))
                return value.quantize(Decimal(".01"))
            if action == "open":
                if not enabled(duka, "shift") or not user_can(request, "admin", "cashier"):
                    raise ValueError(_("Zamu za fedha hazijawashwa."))
                CashShift.objects.create(duka=duka, cashier=request.user, opening_cash=money("opening"))
            elif action == "close":
                with transaction.atomic():
                    shift = scope.select_for_update().filter(closed_at__isnull=True).first()
                    if not shift: raise ValueError(_("Hakuna zamu iliyo wazi."))
                    if not request.POST.get("counted", "").strip():
                        raise ValueError(_("Weka fedha ulizohesabu."))
                    end = timezone.now()
                    cash = Mauzo.objects.filter(duka=duka, muuzaji=request.user, mteja__isnull=True,
                        njia_ya_malipo="CASH", tarehe_ya_mauzo__gte=shift.opened_at,
                        tarehe_ya_mauzo__lte=end).aggregate(v=Sum("jumla_pesa_iliyopokelewa"))["v"] or Decimal(0)
                    for model in (SalePayment, CustomerOpeningPayment):
                        cash += model.objects.filter(duka=duka, recorded_by=request.user, payment_method="CASH",
                            is_voided=False, created_at__gte=shift.opened_at, created_at__lte=end).aggregate(v=Sum("amount"))["v"] or Decimal(0)
                    adjustment = money("adjustment", signed=True)
                    note = (request.POST.get("note") or "").strip()[:255]
                    if adjustment and not note: raise ValueError(_("Eleza sababu ya marekebisho ya fedha."))
                    shift.counted_cash = money("counted")
                    shift.cash_adjustment = adjustment
                    shift.adjustment_note = note
                    expected = shift.opening_cash + cash + adjustment
                    if abs(expected) > Decimal("999999999999.99"):
                        raise ValueError(_("Kiasi si sahihi."))
                    shift.expected_cash = expected
                    shift.closed_at = end
                    shift.save()
                    notify_cash_shift_closed(shift)
                if request.POST.get("signout") == "1":
                    from .views import complete_tradecore_logout
                    return complete_tradecore_logout(request)
            else: raise ValueError(_("Operesheni si sahihi."))
            from django.shortcuts import redirect
            if action == "close":
                return redirect("cash_shift_report", shift_id=shift.pk)
            return redirect("cash_shift")
        except (ValueError, InvalidOperation, IntegrityError) as exc:
            error = str(exc) if not isinstance(exc, IntegrityError) else "Zamu tayari iko wazi."
    return render(request, "cash_shift.html", {"open_shift": scope.filter(closed_at__isnull=True).first(),
        "closed_shifts": scope.filter(closed_at__isnull=False).order_by("-closed_at")[:20], "error": error,
        "signout": request.GET.get("signout") == "1" or request.POST.get("signout") == "1"})
