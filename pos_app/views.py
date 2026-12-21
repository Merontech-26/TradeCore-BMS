import json
import ipaddress
import hmac
import hashlib
import logging
import csv
import io
import os
import re
import time
import math
from urllib.parse import urlencode
from threading import Lock
import uuid
import base64
import requests
from io import BytesIO
from zipfile import BadZipFile
from django.core.files.base import ContentFile
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.views.csrf import csrf_failure as django_csrf_failure
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timedelta
from reportlab.lib.units import mm
from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.graphics import renderSVG
from reportlab.pdfgen import canvas as pdf_canvas
from PIL import Image, ImageDraw, ImageFont
from xml.etree import ElementTree
from django.db.models.deletion import ProtectedError
from django.utils.html import escape
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
import qrcode
from django.conf import settings
from django.core import signing
from django.core.signing import BadSignature, SignatureExpired
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.contrib.messages import get_messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.db import IntegrityError, transaction
from django.db.models import (
    Avg,
    Count,
    DecimalField,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import (
    ActivityLog,
    Bidhaa,
    BUSINESS_TYPE_CHOICES,
    BusinessSubscription,
    Duka,
    Kategoria,
    LoginHistory,
    Mauzo,
    Matumizi,
    Mteja,
    MzigoUlioingia,
    Notification,
    Profile,
    PurchaseRequest,
    PurchaseRequestItem,
    SaleReturn,
    SalePayment,
    CustomerOpeningBalance,
    CustomerOpeningPayment,
    Proforma,
    ProformaItem,
    VochaYaDuka,
    CommunicationLog,
    DailyReportSettings,
    PaymentTransaction,
    DemoSession,
    DemoFeedback,
    ProductImportReceipt,
    ProductStock,
    StockLocation,
    StockMovement,
    StockTakeItem,
    StockTransfer,
    StockTransferItem,
)

from .inventory_services import (
    ensure_inventory_locations,
    current_quantity,
    add_stock,
    perform_transfer,
    perform_adjustments,
    perform_stock_take,
    get_last_verified,
)
from .demo_services import cleanup_expired_demo_sessions, create_guided_demo
from .tanzania_locations import TANZANIA_LOCATIONS
from .retail_views import parse_address, address_text
from .retail_features import enabled
from .retail_catalog import sale_units, sale_quantity

from .tenant import reset_current_duka, set_current_duka_id
from .control_room_security import (
    CONTROL_ROOM_COOKIE_NAME,
    CONTROL_ROOM_COOKIE_PATH,
    CONTROL_ROOM_SESSION_MAX_AGE,
    make_control_room_token,
)


logger = logging.getLogger(__name__)


class ProductImportValidationError(Exception):
    """A safe, expected reason to stop a workbook import before saving rows."""


def tradecore_csrf_failure(request, reason=""):
    """Give inventory imports a clear recovery path when their CSRF token expires."""
    if request.path_info.rstrip("/") == "/stoo/import":
        messages.error(
            request,
            _("Uingizaji umezuiwa kwa sababu uthibitisho wa usalama haujalingana. Sasisha ukurasa wa stoo na uchague faili tena; ikijirudia, wasiliana na msimamizi."),
        )
        return redirect("stoo_bidhaa")
    return django_csrf_failure(request, reason)


def _tradecore_app_url(path, *, query=None):
    """Build customer-facing links from the configured canonical app origin."""
    path = str(path or "/")
    if not path.startswith("/"):
        path = "/" + path
    url = f"{settings.TRADECORE_APP_BASE_URL.rstrip('/')}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    return url


def _signed_receipt_share_url(sale):
    token = signing.dumps(
        {"sale_id": sale.pk, "duka_id": sale.duka_id},
        salt="tradecore.receipt.share.v1",
    )
    return _tradecore_app_url(reverse("shared_receipt", args=[token]))


def _signed_proforma_share_url(proforma):
    token = signing.dumps(
        {"proforma_id": proforma.pk, "duka_id": proforma.duka_id},
        salt="tradecore.proforma.share.v1",
    )
    return _tradecore_app_url(reverse("shared_proforma", args=[token]))



def _communications_feature_disabled_response(*, json_response=False):
    """Return a not-found response while outbound communications are disabled."""
    if getattr(settings, "TRADECORE_COMMUNICATIONS_ENABLED", False):
        return None
    if json_response:
        return JsonResponse({"ok": False, "message": _("Mawasiliano hayajawashwa kwenye version hii.")}, status=404)
    return HttpResponse(_("Not Found"), status=404)

# AI image provider guard: keep automatic product-image generation gentle
# enough for normal API rate limits. This is process-local and additive; it
# does not affect sales, stock, checkout, or other POS requests.
_ai_image_rate_lock = Lock()
_ai_image_next_request_at = 0.0
_AI_IMAGE_MIN_INTERVAL = max(1.0, float(os.environ.get("TRADECORE_AI_IMAGE_MIN_INTERVAL", "8")))


# TENANT ISOLATION TOUCH 2026-10-03: view-layer defense-in-depth only.
# Models/managers remain the primary scope; request tenant is established by middleware.

# =========================================================
# HELPERS
# =========================================================

def parse_decimal(value, default=Decimal("0.00")):
    if value in (None, ""):
        return default

    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default


def parse_positive_int(value, default=0):
    try:
        number = int(value)
        return number if number > 0 else default
    except (TypeError, ValueError):
        return default


def parse_nonnegative_int(value, default=0):
    try:
        number = int(value)
        return number if number >= 0 else default
    except (TypeError, ValueError):
        return default


def create_activity(user, action, kind="kawaida"):
    profile = getattr(user, "profile", None) if getattr(user, "is_authenticated", False) else None
    duka = getattr(user, "duka", None) or (getattr(profile, "duka", None) if profile else None)
    ActivityLog.objects.create(
        duka=duka,
        mhusika=user
        if getattr(user, "is_authenticated", False)
        else None,
        kitendo=action,
        aina=kind,
    )
    

def get_profile_role(user):
    if user.is_superuser:
        return "admin"

    profile = getattr(user, "profile", None)
    if not profile:
        return None

    if getattr(profile, "ni_admin", False):
        return "admin"

    # SURGERY: Tunatumia Dynamic Permissions kuamua mfanyakazi aanzie page gani (Landing Page)
    if getattr(profile, "ruhusa_stoo", False) and not getattr(profile, "ruhusa_mauzo", False):
        return "stoo"
    if getattr(profile, "ruhusa_mauzo", False):
        return "cashier"

    # Legacy fallback kwa wale wa zamani
    if getattr(profile, "ni_stoo", False):
        return "stoo"
    if getattr(profile, "ni_cashier", False):
        return "cashier"

    role = (getattr(profile, "jukumu", None) or "").strip().lower()
    return role if role in {"admin", "cashier", "stoo"} else None


def is_storekeeper_for_orders(user):
    """Recognize stock permissions even when an employee also has sales access."""
    if get_profile_role(user) == "admin" or user.is_superuser:
        return False
    profile = getattr(user, "profile", None)
    return get_profile_role(user) == "stoo" or bool(getattr(profile, "ruhusa_stoo", False))


def get_client_ip(request):
    remote_addr = (request.META.get("REMOTE_ADDR") or "").strip()
    trusted_hops = int(getattr(settings, "TRADECORE_X_FORWARDED_FOR_HOPS", 0) or 0)
    if trusted_hops <= 0:
        return remote_addr or None

    forwarded = [
        value.strip()
        for value in (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")
        if value.strip()
    ]
    if len(forwarded) < trusted_hops:
        return remote_addr or None
    candidate = forwarded[-trusted_hops]
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return remote_addr or None
    return candidate


def redirect_by_role(user):
    if not user.is_superuser and Duka.objects.filter(mwenye_duka_id=user.pk, feature_setup_pending=True).exists():
        return redirect("business_features_onboarding")
    if user.is_superuser:
        return redirect("dashboard")

    role = get_profile_role(user)

    if role == "cashier":
        return redirect("mauzo")

    if role == "stoo":
        return redirect("stoo_bidhaa")

    if role == "admin":
        return redirect("dashboard")

    return redirect("dashboard")


def user_can(request, *roles):
    if request.user.is_superuser:
        return True
        
    profile = getattr(request.user, "profile", None)
    if not profile:
        return False

    if getattr(profile, "ni_admin", False):
        return True

    # SURGERY: Tunaruhusu access kwa kuangalia URL na Checkbox husika
    path = request.path
    if "/wateja" in path and getattr(profile, "ruhusa_wateja", False): return True
    if "/matumizi" in path and getattr(profile, "ruhusa_matumizi", False): return True
    if "/ripoti" in path and getattr(profile, "ruhusa_ripoti", False): return True
    if "/ujumbe" in path and getattr(profile, "ruhusa_mawasiliano", False): return True
    if "/stoo" in path and getattr(profile, "ruhusa_stoo", False): return True
    if "/mauzo" in path and getattr(profile, "ruhusa_mauzo", False): return True

    return get_profile_role(request.user) in roles


def require_roles(request, *roles):
    if user_can(request, *roles):
        return None
    messages.error(request, _("Huna ruhusa ya kufungua ukurasa huu."))
    return redirect_by_role(request.user)


def make_invoice_number():
    return f"TC-{timezone.now():%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"

def make_proforma_number():
    return f"PF-{timezone.now():%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"


# =========================================================
# 1. USIMAMIZI WA STOO NA INVENTORY
# =========================================================

def _ean13_checksum(body12):
    digits = [int(ch) for ch in str(body12)]
    total = sum((d if i % 2 == 0 else d * 3) for i, d in enumerate(digits))
    return (10 - (total % 10)) % 10


def generate_internal_barcode():
    used = set(Bidhaa.objects.exclude(barcode__isnull=True).exclude(barcode="").values_list("barcode", flat=True))
    next_id = (Bidhaa.objects.order_by("-id").values_list("id", flat=True).first() or 0) + 1
    body = f"200{next_id:09d}"[:12]
    code = body + str(_ean13_checksum(body))
    counter = next_id
    while code in used:
        counter += 1
        body = f"200{counter:09d}"[:12]
        code = body + str(_ean13_checksum(body))
    return code


BUSINESS_CATEGORY_PACKS = {
    "FASHION": ["Men", "Women", "Kids", "Shirts", "T-Shirts", "Trousers", "Jeans", "Dresses", "Skirts", "Jackets", "Sweaters", "Shoes", "Sandals", "Bags", "Belts", "Sportswear", "School Uniforms", "Kanga & Vitenge", "Fabrics", "Accessories", "Mitumba", "New Stock", "Clearance"],
    "COMPUTERS": ["Laptops", "Desktop Computers", "Monitors", "Keyboards", "Mouse", "Printers", "Scanners", "Hard Drives", "SSD", "RAM", "Flash Disks", "Routers", "Switches", "Network Devices", "Cables", "Chargers", "Batteries", "CCTV", "Software", "Computer Accessories", "Gaming"],
    "SUPERMARKET": ["Beverages", "Water", "Juices", "Soft Drinks", "Milk & Dairy", "Bread & Bakery", "Biscuits", "Rice", "Sugar", "Flour", "Cooking Oil", "Spices", "Canned Foods", "Snacks", "Personal Care", "Cleaning Products", "Baby Products", "Household", "Stationery", "Toiletries", "Fresh Foods"],
    "COSMETICS": ["Skincare", "Face Care", "Body Care", "Hair Care", "Shampoo", "Conditioner", "Lotions", "Perfumes", "Makeup", "Lip Products", "Foundation", "Powder", "Hair Extensions", "Wigs", "Nail Care", "Beauty Tools", "Men's Grooming", "Baby Care", "Accessories"],
    "PHARMACY": ["Pain Relief", "Cold & Flu", "Digestive Care", "First Aid", "Vitamins", "Personal Care", "Baby Care", "Medical Devices", "Bandages", "Antiseptics", "Oral Care", "Skin Care", "Women's Health", "Men's Health", "Supplements", "Other Health Products"],
    "PAINT": ["Emulsion Paint", "Gloss Paint", "Primer", "Undercoat", "Exterior Paint", "Wood Varnish", "Waterproofing", "Thinners", "Brushes", "Rollers", "Sandpaper", "Paint Accessories"],
    "HARDWARE": ["Cement", "Sand", "Aggregate", "Steel", "Iron Sheets", "Timber", "Paint", "Plumbing", "Electrical", "Tools", "Nails", "Screws", "Bolts & Nuts", "Locks", "Door Hardware", "Building Chemicals", "Tiles", "Pipes", "Fittings", "Safety Equipment", "Adhesives"],
    "RESTAURANT": ["Breakfast", "Lunch", "Dinner", "Main Dishes", "Snacks", "Fast Food", "Rice Dishes", "Ugali Dishes", "Meat", "Chicken", "Fish", "Vegetarian", "Salads", "Soups", "Desserts", "Juices", "Soft Drinks", "Hot Drinks", "Combos", "Takeaway"],
    "STATIONERY": ["Exercise Books", "Notebooks", "Pens", "Pencils", "Markers", "Erasers", "Rulers", "Files & Folders", "Paper", "Printing Paper", "Envelopes", "Staplers", "Staples", "Calculators", "School Supplies", "Office Supplies", "Art Supplies", "Books", "Textbooks", "Printing Accessories"],
    "PHONES": ["Smartphones", "Feature Phones", "Phone Cases", "Screen Protectors", "Chargers", "Power Banks", "USB Cables", "Earphones", "Headphones", "Memory Cards", "Phone Batteries", "Adapters", "Smart Watches", "Speakers", "Phone Accessories", "SIM Accessories", "Networking Accessories"],
    "AUTOPARTS": ["Engine Parts", "Brake System", "Suspension", "Steering", "Electrical", "Filters", "Belts", "Bearings", "Clutch", "Cooling System", "Fuel System", "Body Parts", "Lights", "Wipers", "Tyres", "Batteries", "Lubricants", "Auto Accessories", "Tools", "Motorcycle Parts"],
    "FURNITURE": ["Sofas", "Chairs", "Tables", "Beds", "Wardrobes", "Cabinets", "Desks", "Office Furniture", "Dining Sets", "TV Stands", "Shelves", "Mattresses", "Outdoor Furniture", "Home Decor", "Lighting", "Mirrors", "Curtains", "Carpets", "Kitchen Furniture"],
    "GENERAL": ["General Goods", "Household", "Personal Care", "Food", "Beverages", "Electronics", "Clothing", "Accessories", "Stationery", "Cleaning", "Hardware", "Other"],
}

SMART_CATEGORY_HINTS = {
    "COMPUTERS": {"elitebook":"Laptops","thinkpad":"Laptops","latitude":"Laptops","macbook":"Laptops","laptop":"Laptops","notebook":"Laptops","desktop":"Desktop Computers","monitor":"Monitors","printer":"Printers","laserjet":"Printers","keyboard":"Keyboards","mouse":"Mouse","ssd":"SSD","hdd":"Hard Drives","ram":"RAM","flash":"Flash Disks","router":"Routers","switch":"Switches","cctv":"CCTV","hdmi":"Cables","charger":"Chargers"},
    "FASHION": {"air max":"Shoes","sneaker":"Shoes","shoe":"Shoes","shirt":"Shirts","t-shirt":"T-Shirts","tshirt":"T-Shirts","jeans":"Jeans","trouser":"Trousers","dress":"Dresses","skirt":"Skirts","jacket":"Jackets","sweater":"Sweaters","sandal":"Sandals","bag":"Bags","belt":"Belts","uniform":"School Uniforms","kanga":"Kanga & Vitenge","vitenge":"Kanga & Vitenge","mitumba":"Mitumba"},
    "SUPERMARKET": {"coca cola":"Soft Drinks","fanta":"Soft Drinks","sprite":"Soft Drinks","soda":"Soft Drinks","water":"Water","juice":"Juices","milk":"Milk & Dairy","bread":"Bread & Bakery","biscuit":"Biscuits","rice":"Rice","sugar":"Sugar","flour":"Flour","oil":"Cooking Oil","spice":"Spices","snack":"Snacks","detergent":"Cleaning Products"},
    "COSMETICS": {"shampoo":"Shampoo","conditioner":"Conditioner","lotion":"Lotions","perfume":"Perfumes","foundation":"Foundation","lipstick":"Lip Products","wig":"Wigs","extension":"Hair Extensions","nail":"Nail Care","serum":"Face Care"},
    "PHONES": {"iphone":"Smartphones","samsung":"Smartphones","tecno":"Smartphones","infinix":"Smartphones","xiaomi":"Smartphones","nokia":"Feature Phones","screen protector":"Screen Protectors","case":"Phone Cases","cover":"Phone Cases","charger":"Chargers","power bank":"Power Banks","earphone":"Earphones","headphone":"Headphones","memory card":"Memory Cards"},
    "STATIONERY": {"exercise":"Exercise Books","notebook":"Notebooks","pen":"Pens","pencil":"Pencils","marker":"Markers","eraser":"Erasers","ruler":"Rulers","paper":"Paper","calculator":"Calculators","textbook":"Textbooks","book":"Books"},
    "HARDWARE": {"cement":"Cement","paint":"Paint","nail":"Nails","screw":"Screws","bolt":"Bolts & Nuts","nut":"Bolts & Nuts","pipe":"Pipes","plumbing":"Plumbing","electrical":"Electrical","tile":"Tiles","lock":"Locks","hammer":"Tools","drill":"Tools","adhesive":"Adhesives"},
    "AUTOPARTS": {"brake":"Brake System","clutch":"Clutch","filter":"Filters","bearing":"Bearings","belt":"Belts","shock":"Suspension","battery":"Batteries","tyre":"Tyres","tire":"Tyres","wiper":"Wipers","headlight":"Lights","engine":"Engine Parts","oil":"Lubricants"},
    "FURNITURE": {"sofa":"Sofas","chair":"Chairs","table":"Tables","bed":"Beds","wardrobe":"Wardrobes","cabinet":"Cabinets","desk":"Desks","mattress":"Mattresses","shelf":"Shelves","carpet":"Carpets","curtain":"Curtains","mirror":"Mirrors"},
    "RESTAURANT": {"pizza":"Fast Food","burger":"Fast Food","chips":"Fast Food","fries":"Fast Food","chicken":"Chicken","fish":"Fish","beef":"Meat","nyama":"Meat","juice":"Juices","soda":"Soft Drinks","coffee":"Hot Drinks","tea":"Hot Drinks","salad":"Salads","soup":"Soups","dessert":"Desserts"},
    "PHARMACY": {"paracetamol":"Pain Relief","ibuprofen":"Pain Relief","pain":"Pain Relief","cold":"Cold & Flu","flu":"Cold & Flu","vitamin":"Vitamins","bandage":"Bandages","antiseptic":"Antiseptics","thermometer":"Medical Devices","gloves":"First Aid","sanitizer":"Antiseptics","toothpaste":"Oral Care"},
}

def get_store_profile(request, create=False):
    if not getattr(request.user, "is_authenticated", False):
        return None

    # Admin/store-owner: keep using the existing direct Duka relation.
    own_duka = getattr(request.user, "duka", None)
    if own_duka:
        set_current_duka_id(own_duka.pk)
        return own_duka

    # Staff: use a Duka linked on Profile when the model provides that field.
    profile = getattr(request.user, "profile", None)
    staff_duka = getattr(profile, "duka", None) if profile else None
    if staff_duka:
        set_current_duka_id(staff_duka.pk)
        return staff_duka

    # Single-store installations can safely auto-link legacy staff to the
    # only existing Duka. With multiple stores we do not guess.
    if profile is not None and hasattr(profile, "duka_id"):
        existing_duka_count = Duka.objects.count()
        if existing_duka_count == 1:
            staff_duka = Duka.objects.first()
            profile.duka = staff_duka
            profile.save(update_fields=["duka"])
            set_current_duka_id(staff_duka.pk)
            return staff_duka

    # Do not create a separate store for Cashier/Storekeeper accounts.
    role = get_profile_role(request.user)
    if role in {"cashier", "stoo"}:
        return None

    if create:
        duka, _ = Duka.objects.get_or_create(
            mwenye_duka=request.user,
            defaults={"business_type": "GENERAL"},
        )
        set_current_duka_id(duka.pk)
        return duka

    return None

def ensure_business_categories(business_type):
    business_type = business_type if business_type in BUSINESS_CATEGORY_PACKS else "GENERAL"
    for name in BUSINESS_CATEGORY_PACKS[business_type]:
        Kategoria.objects.get_or_create(jina=name, business_type=business_type, defaults={"is_custom":False})

def categories_for_store(duka=None):
    business_type = getattr(duka, "business_type", "GENERAL") if duka else "GENERAL"
    ensure_business_categories(business_type)
    return Kategoria.objects.filter(business_type__in=[business_type,"GENERAL"]).order_by("jina")

def smart_category_suggestion(name, business_type="GENERAL"):
    lowered=(name or "").strip().lower()
    hints=SMART_CATEGORY_HINTS.get(business_type,{})
    for keyword in sorted(hints,key=len,reverse=True):
        if keyword in lowered:
            category=Kategoria.objects.filter(business_type=business_type,jina=hints[keyword]).first()
            if category:
                return {"id":category.id,"name":category.jina,"confidence":"high"}
    return None


@require_POST
def quick_demo_start(request):
    """Create a temporary, isolated demo store from the short landing form."""
    values = {
        "username": re.sub(r"\s+", "_", (request.POST.get("username") or "").strip()).lower(),
        "business_name": (request.POST.get("business_name") or "").strip(),
        "business_type": (request.POST.get("business_type") or "").strip().upper(),
    }
    errors = []
    if not re.fullmatch(r"[a-z0-9_.-]{3,30}", values["username"]):
        errors.append(_("Jina la mtumiaji liwe na herufi ndogo, namba, nukta, alama ya chini au kistari; herufi 3 hadi 30."))
    if not values["business_name"] or len(values["business_name"]) > 150:
        errors.append(_("Weka jina la biashara lenye herufi zisizozidi 150."))
    if values["business_type"] not in dict(BUSINESS_TYPE_CHOICES):
        errors.append(_("Chagua aina sahihi ya biashara."))

    if errors:
        request.session["quick_demo_form_values"] = values
        request.session["quick_demo_form_open"] = True
        for error in errors:
            messages.error(request, error)
        return redirect("tradecore_public_alias")

    cleanup_expired_demo_sessions()
    # Keep only the feedback a visitor intentionally deferred until after the
    # demo. The demo must never inherit another account's session identity or
    # business-specific session state, including when opened from an installed
    # PWA that still has a live authenticated session.
    pending_feedback = request.session.get("pending_demo_feedback_values")
    language_preference = request.session.get("_language")
    try:
        user, demo = create_guided_demo(
            username=values["username"],
            business_name=values["business_name"],
            business_type=values["business_type"],
            language=getattr(request, "LANGUAGE_CODE", "sw"),
        )
        request.session.flush()
        if language_preference:
            request.session["_language"] = language_preference
        login(request, user)
        request.session["demo_username"] = demo.username
        request.session["demo_business_name"] = demo.business_name
        request.session["demo_business_type"] = demo.business_type
        request.session["tradecore_demo_token"] = str(demo.token)
        request.session.set_expiry(demo.expires_at)
        if pending_feedback:
            request.session["feedback_form_values"] = pending_feedback
            request.session["feedback_form_open"] = True
        return redirect("dashboard")
    except Exception:
        logger.exception("Guided 24-hour TradeCore demo could not be created")
        request.session["quick_demo_form_values"] = values
        request.session["quick_demo_form_open"] = True
        messages.error(request, _("Jaribio halikuweza kufunguliwa sasa hivi. Jaribu tena baada ya muda mfupi."))
        return redirect("tradecore_public_alias")


@require_POST
def submit_demo_feedback(request):
    """Save a public-page review with or without an active demo session."""
    try:
        rating = int(request.POST.get("rating", ""))
    except (TypeError, ValueError):
        rating = 0
    # Demo users get a convenient name prefill, but public visitors may leave
    # the name blank and submit feedback without creating a demo account.
    display_name = (
        request.POST.get("display_name") or request.session.get("demo_username") or ""
    ).strip()[:80]
    business_name = (request.POST.get("business_name") or "").strip()[:150]
    comment = (request.POST.get("comment") or "").strip()
    region = (request.POST.get("region") or "").strip()[:80]
    district = (request.POST.get("district") or "").strip()[:100]
    values = {
        "display_name": display_name,
        "business_name": business_name,
        "rating": request.POST.get("rating", ""),
        "region": region,
        "district": district,
        "comment": comment[:2000],
        "allow_public_display": request.POST.get("allow_public_display") == "on",
    }

    def return_to_feedback(error_message):
        request.session["feedback_form_open"] = True
        request.session["feedback_form_values"] = values
        messages.error(request, error_message)
        return redirect("tradecore_public_alias")

    if len((request.POST.get("display_name") or "").strip()) > 80:
        return return_to_feedback(_("Jina lisizidi herufi 80."))
    if len((request.POST.get("business_name") or "").strip()) > 150:
        return return_to_feedback(_("Jina la biashara lisizidi herufi 150."))
    if (region and region not in TANZANIA_LOCATIONS) or (district and district not in TANZANIA_LOCATIONS.get(region, ())):
        return return_to_feedback(_("Chagua mkoa na wilaya sahihi."))
    if rating not in range(1, 6):
        return return_to_feedback(_("Chagua alama kuanzia nyota 1 hadi 5."))
    if not comment:
        return return_to_feedback(_("Andika maoni yako kabla ya kutuma."))
    if len(comment) > 2000:
        return return_to_feedback(_("Maoni yasizidi herufi 2,000."))

    token = request.session.get("tradecore_demo_token")
    demo = DemoSession.objects.filter(
        token=token,
        user=request.user,
        expires_at__gt=timezone.now(),
    ).first() if token and request.user.is_authenticated else None
    feedback_defaults = {
        "display_name": display_name,
        "business_name": business_name,
        "language_code": "en" if str(getattr(request, "LANGUAGE_CODE", "sw")).lower().startswith("en") else "sw",
        "rating": rating,
        "region": region,
        "district": district,
        "comment": comment,
        "allow_public_display": request.POST.get("allow_public_display") == "on",
    }
    if demo:
        DemoFeedback.objects.update_or_create(demo_session=demo, defaults=feedback_defaults)
    else:
        DemoFeedback.objects.create(**feedback_defaults)

    request.session.pop("pending_demo_feedback_values", None)
    request.session.pop("feedback_form_values", None)
    request.session.pop("feedback_form_open", None)
    messages.success(request, _("Asante kwa tathmini yako. Imehifadhiwa kwa mafanikio."))
    return redirect("tradecore_public_alias")

def _is_ajax(request):
    return request.headers.get("X-Requested-With")=="XMLHttpRequest" or "application/json" in request.headers.get("Accept","")


# =========================================================
# MACHINE-READABLE BARCODE ENGINE
# Real EAN-13 for valid 13-digit internal/factory codes; Code128 for all
# other supported values. No fake-bar fallback and no stretching/distortion.
# =========================================================

def _is_valid_ean13(value):
    value = str(value or '').strip()
    if len(value) != 13 or not value.isdigit():
        return False
    digits = [int(ch) for ch in value]
    total = sum(digits[i] if i % 2 == 0 else digits[i] * 3 for i in range(12))
    check = (10 - (total % 10)) % 10
    return check == digits[12]


# The POS-5820 class of 58 mm thermal printers uses an 8-dot/mm print grid.
# Three dots per narrow bar prevent the near-2-dot lines from being lost when
# a print app resizes a 300-DPI bitmap to the printer's native resolution.
THERMAL_DPI = 203.2
THERMAL_DOTS_PER_MM = 8
BARCODE_X_DIMENSION_MM = 3 / THERMAL_DOTS_PER_MM
BARCODE_MIN_X_DIMENSION_MM = 0.264


def _barcode_scale_is_readable(scale, barcode_value):
    if _is_valid_ean13(barcode_value):
        return BARCODE_X_DIMENSION_MM * scale >= BARCODE_MIN_X_DIMENSION_MM
    return scale >= 0.5


def _barcode_size_error():
    return ValueError(
        "Barcode imebanwa kwenye sticker hii. Tumia label pana au ndefu zaidi; "
        "chapisha kwa 100% / Actual size bila Fit to page."
    )


def _barcode_svg(value, max_width_mm=46, height_mm=15):
    """Return a real, proportion-preserving SVG barcode."""
    value = str(value or '').strip()
    if not value:
        raise ValueError('Barcode value ni tupu.')

    target_h = float(height_mm) * mm

    if _is_valid_ean13(value):
        drawing = createBarcodeDrawing(
            'EAN13',
            value=value,
            barHeight=target_h,
            barWidth=BARCODE_X_DIMENSION_MM * mm,
            humanReadable=False,
        )
    else:
        # Code128-B supports the printable ASCII product codes we use.
        if any(ord(ch) < 32 or ord(ch) > 127 for ch in value):
            raise ValueError('Barcode ina characters zisizoungwa mkono na Code 128.')

        probe = createBarcodeDrawing(
            'Code128',
            value=value,
            barHeight=target_h,
            barWidth=BARCODE_X_DIMENSION_MM * mm,
            humanReadable=False,
        )
        width_mm = float(probe.width) / mm
        if width_mm > max_width_mm:
            adaptive_bar_width = (BARCODE_X_DIMENSION_MM * mm) * (45.5 / width_mm)
            adaptive_bar_width = max(BARCODE_MIN_X_DIMENSION_MM * mm, adaptive_bar_width)
        else:
            adaptive_bar_width = BARCODE_X_DIMENSION_MM * mm
        drawing = createBarcodeDrawing(
            'Code128',
            value=value,
            barHeight=target_h,
            barWidth=adaptive_bar_width,
            humanReadable=False,
        )

    raw = renderSVG.drawToString(drawing)
    # Remove XML/doctype wrappers; the SVG fragment is embedded directly in HTML.
    raw = re.sub(r'^<\?xml[^>]*>\s*', '', raw, flags=re.I)
    raw = re.sub(r'^<!DOCTYPE[^>]*>\s*', '', raw, flags=re.I)
    # Give the SVG an opaque white canvas before the barcode group is drawn.
    raw = re.sub(r'(<svg\b[^>]*>)', r'\1<rect width="100%" height="100%" fill="white"/>', raw, count=1, flags=re.I)
    # Never use preserveAspectRatio="none": that stretches bars and can break scanning.
    raw = raw.replace('preserveAspectRatio="xMinYMin meet"', 'preserveAspectRatio="xMidYMid meet"')
    raw = raw.replace('preserveAspectRatio="xMinYMin meet"', 'preserveAspectRatio="xMidYMid meet"')
    return raw


def barcode_svg_data_uri(barcode_value):
    try:
        raw = _barcode_svg(str(barcode_value or '')).encode('utf-8')
        return 'data:image/svg+xml;base64,' + base64.b64encode(raw).decode('ascii')
    except Exception:
        logger.exception('Machine-readable barcode rendering failed')
        return ''

def _get_import_queue(request):
    return request.session.get("tradecore_import_completion_queue",[]) or []

def _save_import_queue(request,queue):
    request.session["tradecore_import_completion_queue"]=queue; request.session.modified=True

def _remove_import_queue_item(request,product_id):
    queue=[x for x in _get_import_queue(request) if int(x.get("id"))!=int(product_id)]
    _save_import_queue(request,queue); return queue

def _category_allowed_for_store(category_id,duka):
    if not category_id: return None
    business_type=getattr(duka,"business_type","GENERAL") if duka else "GENERAL"
    return Kategoria.objects.filter(pk=category_id,business_type__in=[business_type,"GENERAL"]).first()


@login_required(login_url="login")
def inventory_view(request):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied

    duka = get_store_profile(request)
    store_location, shop_location = ensure_inventory_locations(duka)

    if request.method == "GET" and request.GET.get("inventory_alerts") == "1":
        products_qs = Bidhaa.objects.select_related("kategoria").filter(duka=duka).order_by("jina_la_bidhaa")
        low = []
        out = []
        if duka and getattr(duka, "inventory_location_mode", True) and store_location:
            products = list(products_qs)
            product_ids = [product.id for product in products]
            store_map = dict(
                ProductStock.objects.filter(
                    location=store_location, bidhaa__duka=duka, bidhaa_id__in=product_ids
                ).values_list("bidhaa_id", "quantity")
            )
            shop_map = dict(
                ProductStock.objects.filter(
                    location=shop_location, bidhaa__duka=duka, bidhaa_id__in=product_ids
                ).values_list("bidhaa_id", "quantity")
            )
            transit_rows = (
                StockTransferItem.objects.filter(
                    transfer__duka=duka,
                    transfer__completed_at__isnull=True,
                    bidhaa_id__in=product_ids,
                )
                .values("bidhaa_id")
                .annotate(total=Sum("quantity"))
            )
            transit_map = {row["bidhaa_id"]: int(row["total"] or 0) for row in transit_rows}
            for product in products:
                store_qty = int(store_map.get(product.id, 0) or 0)
                shop_qty = int(shop_map.get(product.id, 0) or 0)
                transit_qty = int(transit_map.get(product.id, 0) or 0)
                total_qty = store_qty + shop_qty + transit_qty
                item = {
                    "id": product.id,
                    "name": product.jina_la_bidhaa,
                    "stock": total_qty,
                    "store_stock": store_qty,
                    "shop_stock": shop_qty,
                    "transit_stock": transit_qty,
                    "category": product.kategoria.jina if product.kategoria else "Kawaida",
                }
                if total_qty == 0:
                    out.append(item)
                elif 0 < total_qty <= 5:
                    low.append(item)
        else:
            for product in products_qs:
                stock = int(product.idadi_stoo or 0)
                item = {
                    "id": product.id,
                    "name": product.jina_la_bidhaa,
                    "stock": stock,
                    "store_stock": stock,
                    "shop_stock": 0,
                    "transit_stock": 0,
                    "category": product.kategoria.jina if product.kategoria else "Kawaida",
                }
                if stock == 0:
                    out.append(item)
                elif 0 < stock <= 5:
                    low.append(item)
        return JsonResponse(
            {"ok": True, "low_stock": low, "out_of_stock": out, "generated_at": timezone.now().isoformat()},
            json_dumps_params={"ensure_ascii": False},
        )

    action = (request.POST.get("action") or "").strip()

    if request.method == "POST" and action == "set_business_type":
        value = (request.POST.get("business_type") or "GENERAL").strip().upper()
        valid = {key for key, _unused in BUSINESS_TYPE_CHOICES}
        if value not in valid:
            value = "GENERAL"
        duka = get_store_profile(request, create=True)
        duka.business_type = value
        duka.save(update_fields=["business_type"])
        ensure_business_categories(value)
        return JsonResponse({"ok": True, "business_type": value}) if _is_ajax(request) else redirect("stoo_bidhaa")

    if request.method == "POST" and action == "add_category":
        name = (request.POST.get("name") or "").strip()
        business_type = getattr(duka, "business_type", "GENERAL") if duka else "GENERAL"
        if not name:
            return JsonResponse({"ok": False, "message": _("Andika jina la category.")}, status=400)
        category, created = Kategoria.objects.get_or_create(jina=name, business_type=business_type, defaults={"is_custom": True})
        return JsonResponse({"ok": True, "id": category.id, "name": category.jina, "created": created}) if _is_ajax(request) else redirect("stoo_bidhaa")

    if request.method == "GET" and request.GET.get("smart_category"):
        business_type = getattr(duka, "business_type", "GENERAL") if duka else "GENERAL"
        ensure_business_categories(business_type)
        return JsonResponse({"ok": True, "suggestion": smart_category_suggestion(request.GET.get("smart_category"), business_type)})

    bidhaa_zote = Bidhaa.objects.select_related("kategoria").filter(duka=duka).order_by("jina_la_bidhaa")
    if duka and getattr(duka, "inventory_location_mode", True) and store_location:
        product_ids = [p.id for p in bidhaa_zote]
        store_map = dict(ProductStock.objects.filter(location=store_location, bidhaa_id__in=product_ids).values_list("bidhaa_id", "quantity"))
        shop_map = dict(ProductStock.objects.filter(location=shop_location, bidhaa_id__in=product_ids).values_list("bidhaa_id", "quantity"))
        transit_rows = (
            StockTransferItem.objects
            .filter(
                transfer__duka=duka,
                transfer__completed_at__isnull=True,
                bidhaa_id__in=product_ids,
            )
            .values("bidhaa_id")
            .annotate(total=Sum("quantity"))
        )
        transit_map = {row["bidhaa_id"]: int(row["total"] or 0) for row in transit_rows}
        for p in bidhaa_zote:
            p.inventory_store_stock = int(store_map.get(p.id, 0) or 0)
            p.inventory_shop_stock = int(shop_map.get(p.id, 0) or 0)
            p.inventory_transit_stock = int(transit_map.get(p.id, 0) or 0)
            p.inventory_total_stock = p.inventory_store_stock + p.inventory_shop_stock + p.inventory_transit_stock
            p.inventory_stock_state = "out" if p.inventory_total_stock == 0 else ("low" if p.inventory_total_stock <= 5 else "in")
    else:
        for p in bidhaa_zote:
            p.inventory_store_stock = int(p.idadi_stoo or 0)
            p.inventory_stock_state = "out" if p.inventory_store_stock == 0 else ("low" if p.inventory_store_stock <= 5 else "in")

    # Supplier orders from a storekeeper are only printable from an approved, saved request.
    if request.method == "POST" and action == "supplier_order_pdf":
        try:
            from reportlab.lib import colors
            from reportlab.lib.enums import TA_LEFT, TA_CENTER
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, LongTable
            from reportlab.lib.units import mm
            from xml.sax.saxutils import escape as xml_escape

            approved_request = None
            approved_snapshot_by_id = {}
            purchase_request_id = (request.POST.get("purchase_request_id") or "").strip()
            if purchase_request_id:
                if not is_storekeeper_for_orders(request.user):
                    return JsonResponse({"ok": False, "message": _("Ombi hili la PDF ni la msimamizi wa stoo.")}, status=403)
                approved_request = get_object_or_404(
                    PurchaseRequest.objects.prefetch_related("items__bidhaa", "items__bidhaa__kategoria"),
                    pk=purchase_request_id,
                    duka=duka,
                    requested_by=request.user,
                    status="APPROVED",
                )
                if not approved_request.supplier_name:
                    return JsonResponse({"ok": False, "message": _("Ombi hili halina taarifa za supplier.")}, status=400)
                supplier_name = approved_request.supplier_name
                supplier_phone = approved_request.supplier_phone
                delivery_date = approved_request.requested_delivery_date.isoformat() if approved_request.requested_delivery_date else ""
                notes = approved_request.notes or ""
                requested_items = [
                    {"id": item.bidhaa_id, "quantity": item.quantity}
                    for item in approved_request.items.all()
                ]
                approved_snapshot_by_id = {item.bidhaa_id: item for item in approved_request.items.all()}
            else:
                if is_storekeeper_for_orders(request.user):
                    return JsonResponse({"ok": False, "message": _("PDF itapatikana baada ya boss/admin kuidhinisha ombi.")}, status=403)
                supplier_name = (request.POST.get("supplier") or "").strip()
                supplier_phone = (request.POST.get("supplier_phone") or "").strip()[:30]
                delivery_date = (request.POST.get("delivery_date") or "").strip()[:10]
                notes = (request.POST.get("notes") or "").strip()[:1200]
                if not supplier_name:
                    raise ValueError(_("Weka jina la supplier."))
                if len(supplier_name) > 160:
                    raise ValueError("Jina la supplier limezidi herufi 160.")
                if delivery_date:
                    try:
                        datetime.strptime(delivery_date, "%Y-%m-%d")
                    except ValueError:
                        raise ValueError(_("Tarehe ya kuhitaji mzigo si sahihi."))
                requested_items = json.loads(request.POST.get("items") or "[]")
            if not isinstance(requested_items, list) or not requested_items:
                raise ValueError(_("Chagua angalau bidhaa moja."))
            if len(requested_items) > 1000:
                raise ValueError(_("Orodha imezidi bidhaa 1,000 kwa PDF moja."))

            products_by_id = {p.id: p for p in bidhaa_zote}
            pending_items = []
            seen_ids = set()
            for raw_item in requested_items:
                if not isinstance(raw_item, dict):
                    raise ValueError(_("Muundo wa bidhaa kwenye order si sahihi."))
                product_id = int(raw_item.get("id") or 0)
                quantity = int(raw_item.get("quantity") or 0)
                if product_id <= 0 or product_id in seen_ids:
                    raise ValueError(_("Bidhaa haijatambulika au imejirudia."))
                if quantity <= 0 or quantity > 1000000:
                    raise ValueError(_("Weka quantity kati ya 1 na 1,000,000."))
                product = products_by_id.get(product_id)
                if not product:
                    raise ValueError(_("Bidhaa haipo kwenye biashara hii. Refresh Inventory ujaribu tena."))
                current_stock = int(
                    getattr(product, "inventory_total_stock", getattr(product, "inventory_store_stock", 0)) or 0
                )
                if not approved_request and current_stock > 5:
                    raise ValueError(
                        f"Stock ya {product.jina_la_bidhaa} sasa ni {current_stock}; bidhaa zenye stock zaidi ya 5 haziingii kwenye reorder hii. Refresh Inventory."
                    )
                pending_items.append({"product": product, "stock": current_stock, "quantity": quantity})
                seen_ids.add(product_id)

            if not pending_items:
                raise ValueError(_("Hakuna bidhaa halali zilizochaguliwa."))

            live_snapshots = _purchase_request_stock_snapshot(duka, [entry["product"] for entry in pending_items]) if not approved_request else {}
            normalized_items = []
            for entry in pending_items:
                product = entry["product"]
                approved_item = approved_snapshot_by_id.get(product.pk)
                if approved_item:
                    store_stock = int(approved_item.store_stock or 0)
                    shop_stock = int(approved_item.shop_stock or 0)
                    received_last_30_days = int(approved_item.received_last_30_days or 0)
                    sold_last_30_days = int(approved_item.sold_last_30_days or 0)
                else:
                    snapshot = live_snapshots.get(product.pk, {})
                    store_stock = int(snapshot.get("store_stock", entry["stock"]) or 0)
                    shop_stock = int(snapshot.get("shop_stock", 0) or 0)
                    received_last_30_days = int(snapshot.get("received_last_30_days", 0) or 0)
                    sold_last_30_days = int(snapshot.get("sold_last_30_days", 0) or 0)
                normalized_items.append({
                    "product": product,
                    "stock": (store_stock + shop_stock) if approved_item else entry["stock"],
                    "store_stock": store_stock,
                    "shop_stock": shop_stock,
                    "received_last_30_days": received_last_30_days,
                    "sold_last_30_days": sold_last_30_days,
                    "quantity": entry["quantity"],
                })

            generated_at = timezone.localtime(timezone.now())
            reference = approved_request.display_number if approved_request else f"SO-{generated_at:%Y%m%d}-{uuid.uuid4().hex[:6].upper()}"
            business_name = (getattr(duka, "jina_la_duka", None) or "TradeCore Business").strip()
            business_address = (getattr(duka, "anwani_au_mahali", None) or "").strip()
            business_phone = (getattr(duka, "simu", None) or "").strip()
            requested_by = (request.user.get_full_name() or request.user.get_username()).strip()

            buffer = BytesIO()
            page_width, page_height = landscape(A4)
            left_margin = 14 * mm
            right_margin = 14 * mm
            doc = SimpleDocTemplate(
                buffer,
                pagesize=landscape(A4),
                rightMargin=right_margin,
                leftMargin=left_margin,
                topMargin=15 * mm,
                bottomMargin=18 * mm,
                title=f"Supplier Order {reference}",
                author=business_name,
                subject="Inventory supplier reorder",
            )
            base_styles = getSampleStyleSheet()
            title_style = ParagraphStyle(
                "SupplierOrderTitle", parent=base_styles["Title"], fontName="Helvetica-Bold",
                fontSize=19, leading=22, alignment=TA_LEFT, textColor=colors.HexColor("#4c1d95"),
                spaceAfter=3,
            )
            business_style = ParagraphStyle(
                "SupplierOrderBusiness", parent=base_styles["Normal"], fontName="Helvetica-Bold",
                fontSize=10, leading=13, textColor=colors.HexColor("#30243a"),
            )
            small_style = ParagraphStyle(
                "SupplierOrderSmall", parent=base_styles["Normal"], fontName="Helvetica",
                fontSize=8, leading=11, textColor=colors.HexColor("#6f6578"),
            )
            label_style = ParagraphStyle(
                "SupplierOrderLabel", parent=small_style, fontName="Helvetica-Bold",
                textColor=colors.HexColor("#8b8192"), fontSize=7, leading=9,
            )
            cell_style = ParagraphStyle(
                "SupplierOrderCell", parent=small_style, fontSize=8, leading=10,
                textColor=colors.HexColor("#30243a"), splitLongWords=1,
            )
            cell_muted_style = ParagraphStyle(
                "SupplierOrderCellMuted", parent=cell_style, fontSize=7, leading=9,
                textColor=colors.HexColor("#8a8190"),
            )
            story = [
                Paragraph("SUPPLIER ORDER", title_style),
                Paragraph(xml_escape(business_name), business_style),
            ]
            business_lines = [x for x in (business_address, business_phone) if x]
            if business_lines:
                story.append(Paragraph(xml_escape(" | ".join(business_lines)), small_style))
            story.append(Spacer(1, 7 * mm))

            meta_rows = [
                [Paragraph("SUPPLIER", label_style), Paragraph(xml_escape(supplier_name), business_style), Paragraph("ORDER REF", label_style), Paragraph(xml_escape(reference), small_style)],
                [Paragraph("WHATSAPP / PHONE", label_style), Paragraph(xml_escape(supplier_phone or "-"), small_style), Paragraph("DATE", label_style), Paragraph(generated_at.strftime("%d %b %Y %H:%M"), small_style)],
                [Paragraph("DELIVERY NEEDED", label_style), Paragraph(xml_escape(delivery_date or "Not specified"), small_style), Paragraph("PREPARED BY", label_style), Paragraph(xml_escape(requested_by), small_style)],
            ]
            meta_table = Table(meta_rows, colWidths=[31*mm, 104*mm, 30*mm, 104*mm])
            meta_table.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#faf8fc")),
                ("BOX", (0,0), (-1,-1), 0.6, colors.HexColor("#e8e1ee")),
                ("INNERGRID", (0,0), (-1,-1), 0.35, colors.HexColor("#eee8f3")),
                ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
                ("LEFTPADDING", (0,0), (-1,-1), 7), ("RIGHTPADDING", (0,0), (-1,-1), 7),
                ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7),
            ]))
            story.extend([meta_table, Spacer(1, 7*mm), Paragraph("ITEMS TO SUPPLY", business_style), Spacer(1, 2*mm)])
            if approved_request:
                approver = approved_request.reviewed_by
                approved_by = (approver.get_full_name() or approver.get_username()) if approver else "TradeCore Admin"
                approved_at = timezone.localtime(approved_request.reviewed_at).strftime("%d %b %Y %H:%M") if approved_request.reviewed_at else ""
                story.extend([
                    Paragraph(xml_escape(f"Approved by {approved_by}" + (f" · {approved_at}" if approved_at else "")), small_style),
                    Spacer(1, 2*mm),
                ])

            table_data = [["#", "PRODUCT", "BARCODE", "RECEIVED (30D)", "SOLD (30D)", "STORE", "SHOP", "ORDER QTY"]]
            for index, entry in enumerate(normalized_items, start=1):
                product = entry["product"]
                category_name = product.kategoria.jina if getattr(product, "kategoria", None) else ""
                product_label = f"<b>{xml_escape(product.jina_la_bidhaa)}</b>"
                if category_name:
                    product_label += f"<br/><font size='7' color='#8a8190'>{xml_escape(category_name)}</font>"
                table_data.append([
                    str(index),
                    Paragraph(product_label, cell_style),
                    Paragraph(xml_escape(str(getattr(product, "barcode", None) or "-")), cell_muted_style),
                    str(entry["received_last_30_days"]),
                    str(entry["sold_last_30_days"]),
                    str(entry["store_stock"]),
                    str(entry["shop_stock"]),
                    str(entry["quantity"]),
                ])
            available_width = page_width - left_margin - right_margin
            widths = [8*mm, 70*mm, 35*mm, 27*mm, 24*mm, 23*mm, 23*mm, available_width-(8+70+35+27+24+23+23)*mm]
            item_table = LongTable(table_data, colWidths=widths, repeatRows=1, hAlign="LEFT")
            item_table.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#5b21b6")),
                ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
                ("FONTSIZE", (0,0), (-1,0), 7),
                ("ALIGN", (0,0), (0,-1), "CENTER"),
                ("ALIGN", (3,1), (-1,-1), "CENTER"),
                ("FONTNAME", (0,1), (-1,-1), "Helvetica"),
                ("FONTSIZE", (0,1), (-1,-1), 8),
                ("TEXTCOLOR", (0,1), (-1,-1), colors.HexColor("#30243a")),
                ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#faf8fc")]),
                ("GRID", (0,0), (-1,-1), 0.35, colors.HexColor("#e8e1ee")),
                ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
                ("LEFTPADDING", (0,0), (-1,-1), 6), ("RIGHTPADDING", (0,0), (-1,-1), 6),
                ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7),
            ]))
            story.extend([item_table, Spacer(1, 5*mm)])

            total_units = sum(item["quantity"] for item in normalized_items)
            summary_table = Table([
                [Paragraph("TOTAL DIFFERENT PRODUCTS", label_style), Paragraph(str(len(normalized_items)), business_style), Paragraph("TOTAL ORDER UNITS", label_style), Paragraph(str(total_units), business_style)]
            ], colWidths=[42*mm, 25*mm, 42*mm, available_width-109*mm])
            summary_table.setStyle(TableStyle([
                ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#f2ecfa")),
                ("BOX", (0,0), (-1,-1), 0.6, colors.HexColor("#e2d4f0")),
                ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
                ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8),
                ("TOPPADDING", (0,0), (-1,-1), 8), ("BOTTOMPADDING", (0,0), (-1,-1), 8),
            ]))
            story.append(summary_table)
            if notes:
                story.extend([Spacer(1, 5*mm), Paragraph("NOTES", label_style), Paragraph(xml_escape(notes).replace("\n", "<br/>"), small_style)])
            story.extend([Spacer(1, 10*mm), Paragraph("Prepared by: ________________________________ &nbsp;&nbsp;&nbsp; Supplier confirmation: ________________________________", small_style)])

            def draw_footer(canvas, document):
                canvas.saveState()
                canvas.setStrokeColor(colors.HexColor("#e8e1ee"))
                canvas.setLineWidth(0.5)
                canvas.line(left_margin, 13*mm, page_width-right_margin, 13*mm)
                canvas.setFont("Helvetica", 7)
                canvas.setFillColor(colors.HexColor("#8a8190"))
                canvas.drawString(left_margin, 8*mm, f"Generated by TradeCore · {reference}")
                canvas.drawRightString(page_width-right_margin, 8*mm, f"Page {document.page}")
                canvas.restoreState()

            doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
            pdf_bytes = buffer.getvalue()
            buffer.close()
            response = HttpResponse(pdf_bytes, content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="Supplier-Order-{reference}.pdf"'
            response["Cache-Control"] = "no-store, max-age=0"
            response["X-Content-Type-Options"] = "nosniff"
            response["X-Order-Reference"] = reference
            return response

        except (ValueError, TypeError) as exc:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        except Exception:
            logger.exception("Supplier order PDF generation failed for user=%s", request.user.username)
            return JsonResponse({"ok": False, "message": _("PDF haikuweza kutengenezwa. Jaribu tena.")}, status=500)

    # Existing import/completion actions remain available.
    if request.method == "POST" and action == "complete_imported_product":
        product_id = request.POST.get("product_id")
        bidhaa = get_object_or_404(Bidhaa, pk=product_id)
        queue_item = next((x for x in _get_import_queue(request) if int(x.get("id")) == int(product_id)), None)
        missing = queue_item.get("fields", []) if queue_item else []
        errors, updated = [], []
        if "category" in missing:
            category = _category_allowed_for_store(request.POST.get("kategoria_id"), duka)
            if not category: errors.append("Chagua category.")
            else: bidhaa.kategoria = category; updated.append("kategoria")
        if "buying" in missing:
            value = parse_decimal((request.POST.get("bei_ya_kununulia") or "").strip(), None)
            if value is None or value < 0: errors.append("Weka bei ya kununulia.")
            else: bidhaa.bei_ya_kununulia = value; updated.append("bei_ya_kununulia")
        if "selling" in missing:
            value = parse_decimal((request.POST.get("bei_ya_kuuzia") or "").strip(), None)
            if value is None or value < 0: errors.append("Weka bei ya kuuzia.")
            else: bidhaa.bei_ya_kuuzia = value; updated.append("bei_ya_kuuzia")
        if "stock" in missing:
            try:
                value = int(request.POST.get("idadi"))
            except (ValueError, TypeError):
                value = -1
            if value < 0:
                errors.append("Weka stock sahihi.")
            elif duka and getattr(duka, "inventory_location_mode", False):
                store_location, _unused = ensure_inventory_locations(duka)
                current = current_quantity(bidhaa, store_location) if store_location else int(bidhaa.idadi_stoo or 0)
                if value != current and store_location:
                    direction = "ADD" if value > current else "REMOVE"
                    perform_adjustments(
                        duka=duka,
                        location=store_location,
                        items=[{"id": bidhaa.id, "qty": abs(value - current), "direction": direction, "reason": "Excel import / completion"}],
                        actor=request.user,
                        notes="Stock imekamilishwa kupitia Import Excel",
                    )
            else:
                bidhaa.idadi_stoo = value
                updated.append("idadi_stoo")
        if errors: return JsonResponse({"ok": False, "errors": errors}, status=400)
        if updated: bidhaa.save(update_fields=sorted(set(updated)))
        queue = _remove_import_queue_item(request, bidhaa.id)
        return JsonResponse({"ok": True, "remaining": len(queue), "product_name": bidhaa.jina_la_bidhaa})

    if request.method == "POST" and action == "clear_import_completion":
        _save_import_queue(request, [])
        return JsonResponse({"ok": True}) if _is_ajax(request) else redirect("stoo_bidhaa")

    jumla_bidhaa = bidhaa_zote.count()
    if duka and getattr(duka, "inventory_location_mode", True) and store_location:
        store_total_units = sum(int(quantity or 0) for quantity in store_map.values())
        low_stock = sum(
            1 for p in bidhaa_zote
            if 0 < int(getattr(p, "inventory_total_stock", 0) or 0) <= 5
        )
        out_of_stock = sum(
            1 for p in bidhaa_zote
            if int(getattr(p, "inventory_total_stock", 0) or 0) == 0
        )
        # Let the database calculate Store valuation instead of looping over every product in Python.
        thamani_stoo = (
            ProductStock.objects
            .filter(location=store_location, bidhaa__duka=duka)
            .aggregate(
                total=Sum(
                    ExpressionWrapper(
                        F("bidhaa__bei_ya_kuuzia") * F("quantity"),
                        output_field=DecimalField(max_digits=24, decimal_places=2),
                    )
                )
            )["total"]
            or Decimal("0.00")
        )
    else:
        store_total_units = bidhaa_zote.aggregate(v=Sum("idadi_stoo"))["v"] or 0
        thamani_stoo = (bidhaa_zote.aggregate(total=Sum(ExpressionWrapper(F("bei_ya_kuuzia")*F("idadi_stoo"), output_field=DecimalField(max_digits=14, decimal_places=2))))['total'] or Decimal("0.00"))
        low_stock = bidhaa_zote.filter(idadi_stoo__lte=5, idadi_stoo__gt=0).count()
        out_of_stock = bidhaa_zote.filter(idadi_stoo=0).count()

    current_business_type = getattr(duka, "business_type", "GENERAL") if duka else "GENERAL"
    ensure_business_categories(current_business_type)
    import_queue = _get_import_queue(request)
    context = {
        "title": "Stoo na Bidhaa",
        "bidhaa_zote": bidhaa_zote,
        "makategoria": categories_for_store(duka),
        "jumla_bidhaa": jumla_bidhaa,
        "thamani_stoo": thamani_stoo,
        "store_total_units": int(store_total_units or 0),
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "business_type_choices": BUSINESS_TYPE_CHOICES,
        "current_business_type": current_business_type,
        "current_business_type_label": dict(BUSINESS_TYPE_CHOICES).get(current_business_type, "General Retail"),
        "import_completion_json": json.dumps(import_queue),
        "inventory_location_mode": bool(duka and getattr(duka, "inventory_location_mode", False)),
        "inventory_damage_enabled": enabled(duka, "damage"),
        "supplier_order_requires_approval": is_storekeeper_for_orders(request.user),
        "store_location_id": store_location.id if store_location else "",
        "shop_location_id": shop_location.id if shop_location else "",
    }
    return render(request, "inventory.html", context)


@login_required(login_url="login")
def inventory_scan_api(request):
    denied = require_roles(request, 'admin', 'stoo')
    if denied: return denied
    duka = get_store_profile(request)
    store, shop = ensure_inventory_locations(duka)
    q = (request.GET.get("q") or "").strip()
    if not q: return JsonResponse({"ok": False, "message": _("Barcode haijawekwa.")}, status=400)
    qs = Bidhaa.objects.select_related("kategoria").filter(duka=duka)
    # Barcode/QR/name must win over numeric product-ID matches. A short
    # numeric barcode can otherwise collide with another product's integer ID.
    bidhaa = (
        qs.filter(
            Q(barcode__iexact=q)
            | Q(qr_code__iexact=q)
            | Q(jina_la_bidhaa__iexact=q)
        )
        .order_by("id")
        .first()
    )
    if bidhaa is None and q.isdigit():
        bidhaa = qs.filter(id=int(q)).first()
    if not bidhaa:
        return JsonResponse({"ok": False, "message": _("Bidhaa haijapatikana."), "barcode": q}, status=404)
    store_stock = current_quantity(bidhaa, store) if store else int(bidhaa.idadi_stoo or 0)
    shop_stock = current_quantity(bidhaa, shop) if shop else 0
    location_id = request.GET.get("location_id")
    location = store
    if location_id not in (None, ""):
        try:
            location = StockLocation.objects.get(pk=int(location_id), duka=duka, is_active=True)
        except (TypeError, ValueError, StockLocation.DoesNotExist):
            return JsonResponse({"ok": False, "message": _("Eneo la hesabu si sahihi.")}, status=400)
    system_stock = current_quantity(bidhaa, location) if location else 0
    sale_units = StockMovement.objects.filter(
        duka=duka, bidhaa=bidhaa, location=location, movement_type="SALE"
    ).aggregate(total=Sum("quantity"))["total"] or 0
    return_units = StockMovement.objects.filter(
        duka=duka, bidhaa=bidhaa, location=location, movement_type="RETURN"
    ).aggregate(total=Sum("quantity"))["total"] or 0
    last_stock_in = MzigoUlioingia.objects.filter(
        duka=duka, bidhaa=bidhaa, location=location
    ).order_by("-tarehe").first()
    last_transfer_in = StockMovement.objects.filter(
        duka=duka, bidhaa=bidhaa, movement_type="TRANSFER",
        to_location=location, transfer__completed_at__isnull=False,
    ).select_related("transfer").order_by("-created_at").first()
    latest_receipt = None
    if last_stock_in:
        latest_receipt = {
            "at": timezone.localtime(last_stock_in.tarehe).strftime("%d %b %Y · %H:%M"),
            "quantity": int(last_stock_in.quantity or 0),
            "reference": last_stock_in.reference or "",
        }
    if last_transfer_in and (not last_stock_in or last_transfer_in.created_at > last_stock_in.tarehe):
        latest_receipt = {
            "at": timezone.localtime(last_transfer_in.created_at).strftime("%d %b %Y · %H:%M"),
            "quantity": int(last_transfer_in.quantity or 0),
            "reference": last_transfer_in.reference or "",
        }
    return JsonResponse({"ok": True, "product": {
        "id": bidhaa.id, "name": bidhaa.jina_la_bidhaa, "barcode": bidhaa.barcode or "",
        "category": bidhaa.kategoria.jina if bidhaa.kategoria else "Kawaida",
        "buying": str(bidhaa.bei_ya_kununulia), "selling": str(bidhaa.bei_ya_kuuzia),
        "store_stock": store_stock, "shop_stock": shop_stock, "total": store_stock+shop_stock,
        "system_stock": system_stock, "location_id": location.id if location else None,
        "location_name": location.jina if location else "", "last_received": latest_receipt,
        "sold_quantity": int(sale_units), "returned_quantity": int(return_units),
    }})


@login_required(login_url="login")
@require_GET
def inventory_snapshot_api(request):
    """Return fresh stock counts for a bounded set of products after a stock action."""
    denied = require_roles(request, "admin", "stoo")
    if denied:
        return denied

    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara haijapatikana.")}, status=400)

    raw_ids = (request.GET.get("ids") or "").strip()
    if len(raw_ids) > 3000:
        return JsonResponse({"ok": False, "message": _("Orodha ya bidhaa ni kubwa kuliko inavyoruhusiwa.")}, status=400)
    try:
        product_ids = list(dict.fromkeys(int(value) for value in raw_ids.split(",") if value.strip()))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "message": _("Orodha ya bidhaa si sahihi.")}, status=400)
    if not product_ids or len(product_ids) > 200 or any(value <= 0 for value in product_ids):
        return JsonResponse({"ok": False, "message": _("Chagua bidhaa 1 hadi 200 kwa refresh.")}, status=400)

    products = list(
        Bidhaa.objects.filter(duka=duka, id__in=product_ids)
        .only("id", "idadi_stoo")
    )
    found_ids = [product.id for product in products]
    store_map = {}
    shop_map = {}
    transit_map = {}

    store_location = shop_location = None
    if getattr(duka, "inventory_location_mode", True):
        store_location, shop_location = ensure_inventory_locations(duka)

    if store_location:
        store_map = dict(
            ProductStock.objects.filter(
                location=store_location, bidhaa__duka=duka, bidhaa_id__in=found_ids
            ).values_list("bidhaa_id", "quantity")
        )
        if shop_location:
            shop_map = dict(
                ProductStock.objects.filter(
                    location=shop_location, bidhaa__duka=duka, bidhaa_id__in=found_ids
                ).values_list("bidhaa_id", "quantity")
            )
        transit_rows = (
            StockTransferItem.objects.filter(
                transfer__duka=duka,
                transfer__completed_at__isnull=True,
                bidhaa_id__in=found_ids,
            )
            .values("bidhaa_id")
            .annotate(total=Sum("quantity"))
        )
        transit_map = {row["bidhaa_id"]: int(row["total"] or 0) for row in transit_rows}
    else:
        # Preserve legacy stock values if location mode is disabled or not configured.
        store_map = {product.id: int(product.idadi_stoo or 0) for product in products}

    rows = []
    for product in products:
        store_qty = int(store_map.get(product.id, 0) or 0)
        shop_qty = int(shop_map.get(product.id, 0) or 0)
        transit_qty = int(transit_map.get(product.id, 0) or 0)
        rows.append({
            "id": product.id,
            "store_stock": store_qty,
            "shop_stock": shop_qty,
            "transit_stock": transit_qty,
            "total_stock": store_qty + shop_qty + transit_qty,
        })

    return JsonResponse({"ok": True, "products": rows})


@login_required(login_url="login")
def inventory_product_detail(request, product_id):
    denied = require_roles(request, 'admin', 'stoo')
    if denied: return denied
    duka = get_store_profile(request)
    store, shop = ensure_inventory_locations(duka)
    bidhaa = get_object_or_404(Bidhaa.objects.select_related("kategoria"), pk=product_id, duka=duka)
    locations = []
    if store: locations.append(store)
    if shop: locations.append(shop)
    for loc in StockLocation.objects.filter(duka=duka, is_active=True).exclude(id__in=[x.id for x in locations]).order_by("jina") if duka else []: locations.append(loc)
    stock = [{"id": l.id, "name": l.jina, "quantity": current_quantity(bidhaa, l)} for l in locations]
    verified = []
    for l in locations:
        lv = get_last_verified(bidhaa, l)
        verified.append({"location": l.jina, "quantity": lv["quantity"] if lv else None, "date": lv["date"].isoformat() if lv else None, "reference": lv["reference"] if lv else None, "verified_by": lv["verified_by"] if lv else None})
    movements = []
    qs = StockMovement.objects.filter(duka=duka, bidhaa=bidhaa).select_related("actor", "from_location", "to_location", "location").order_by("-created_at")[:80]
    for m in qs:
        local = timezone.localtime(m.created_at)
        if m.movement_type == "TRANSFER":
            label = f"Transfer {m.from_location.jina if m.from_location else '-'} → {m.to_location.jina if m.to_location else '-'}"
            detail = f"{m.quantity} · {m.reason or ''}"
        else:
            label = dict(StockMovement.TYPE_CHOICES).get(m.movement_type, m.movement_type)
            detail = f"{m.quantity} · {m.location.jina if m.location else ''}"
        movements.append({"type": m.movement_type, "label": label, "detail": detail, "reference": m.reference, "actor": m.actor.username if m.actor else "Mfumo", "time": local.strftime("%d %b %Y · %H:%M"), "reason": m.reason or ""})
    return JsonResponse({"ok": True, "product": {"id": bidhaa.id, "name": bidhaa.jina_la_bidhaa, "barcode": bidhaa.barcode or "", "category": bidhaa.kategoria.jina if bidhaa.kategoria else "Kawaida", "buying": str(bidhaa.bei_ya_kununulia), "selling": str(bidhaa.bei_ya_kuuzia), "stock": stock, "verified": verified, "movements": movements}})


@login_required(login_url="login")
def inventory_stock_in(request):
    denied = require_roles(request, 'admin', 'stoo')
    if denied: return denied
    if request.method != "POST": return JsonResponse({"ok": False, "message": _("POST only.")}, status=405)
    duka = get_store_profile(request)
    store, _unused = ensure_inventory_locations(duka)
    if not duka or not store: return JsonResponse({"ok": False, "message": _("Inventory locations hazijapatikana.")}, status=400)
    try:
        items = json.loads(request.POST.get("items") or "[]")
        supplier = (request.POST.get("supplier") or "").strip()
        notes = (request.POST.get("notes") or "").strip()
        ref = (request.POST.get("reference") or "").strip() or f"GRN-{timezone.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6].upper()}"
        if not supplier: raise ValueError(_("Weka supplier."))
        if not isinstance(items, list) or not items: raise ValueError(_("Hakuna bidhaa za Stock In."))
        with transaction.atomic():
            results=[]
            for item in items:
                bidhaa=get_object_or_404(Bidhaa,pk=int(item.get("id")), duka=duka)
                qty=int(item.get("qty") or 0)
                movement, after, _unused=add_stock(duka=duka,bidhaa=bidhaa,location=store,quantity=qty,actor=request.user,reference=ref,reason="Stock In",notes=notes,movement_type="STOCK_IN",supplier=supplier,source_ref=ref)
                results.append({"id":bidhaa.id,"name":bidhaa.jina_la_bidhaa,"quantity":after})
        try:
            create_activity(request.user, f"Stock In {ref} — {len(items)} products", "stoo")
        except Exception:
            logger.exception("Stock In activity log failed for reference=%s", ref)
        return JsonResponse({"ok":True,"reference":ref,"items":results})
    except Exception as exc:
        logger.exception("Stock In failed for user=%s",request.user.username)
        return JsonResponse({"ok":False,"message":str(exc) or "Stock In imeshindikana."},status=400)


@login_required(login_url="login")
def inventory_transfer(request):
    denied = require_roles(request, 'admin', 'stoo', 'cashier')
    if denied: return denied
    duka=get_store_profile(request); store,shop=ensure_inventory_locations(duka)

    # 1. VUTA MIZIGO INAYOSUBIRI KUPOKELEWA NA BARCODE ZAKE KWA AJILI YA POS
    if request.method == "GET" and request.GET.get("pending") == "1":
        pending_destination = (request.GET.get("destination") or "shop").strip().lower()
        if pending_destination == "store":
            store_denied = require_roles(request, "admin", "stoo")
            if store_denied:
                return store_denied
            destination_filter = {"destination_location": store}
        elif pending_destination == "shop":
            destination_filter = {"destination_location__is_sales_location": True}
        else:
            return JsonResponse({"ok": False, "message": _("Eneo la kupokea si sahihi.")}, status=400)
        pending = (
            StockTransfer.objects
            .filter(
                duka=duka,
                completed_at__isnull=True,
                **destination_filter,
            )
            .select_related("performed_by", "source_location", "destination_location")
            .prefetch_related("items__bidhaa")
            .order_by("-created_at")
        )
        data = []
        for t in pending:
            items = [{"id": i.bidhaa.id, "name": i.bidhaa.jina_la_bidhaa, "qty": i.quantity, "barcode": i.bidhaa.barcode or ""} for i in t.items.all()]
            sender = t.performed_by.get_full_name() or t.performed_by.username if t.performed_by else "Admin"
            data.append({"id": t.id, "reference": t.reference, "from": t.source_location.jina if t.source_location else "", "to": t.destination_location.jina if t.destination_location else "", "sender": sender, "date": timezone.localtime(t.created_at).strftime("%d %b %Y %H:%M"), "items": items})
        return JsonResponse({"ok": True, "transfers": data})

    if request.method != "POST": return JsonResponse({"ok": False, "message": _("POST only.")}, status=405)

    action = request.POST.get("action")
    
    # 2. KUPOKEA MZIGO KUTOKA POS
    if action == "receive":
        try:
            transfer_id = request.POST.get("transfer_id")
            transfer_guard = StockTransfer.objects.filter(
                pk=transfer_id, duka=duka, completed_at__isnull=True
            ).first()
            if not transfer_guard:
                raise ValueError(_("Mzigo huu si wa biashara hii au tayari umeshashughulikiwa."))
            if transfer_guard.destination_location_id == getattr(store, "id", None):
                store_denied = require_roles(request, "admin", "stoo")
                if store_denied:
                    return store_denied
            from .inventory_services import receive_transfer
            transfer = receive_transfer(transfer_id, request.user)
            received_items = []
            received_units = 0
            stock_verified = True
            for item in transfer.items.select_related("bidhaa").all():
                qty = int(item.quantity or 0)
                before = int(item.destination_before or 0)
                after = int(item.destination_after or 0)
                received_units += qty
                stock_verified = stock_verified and (after == before + qty)
                received_items.append({
                    "id": item.bidhaa_id,
                    "name": item.bidhaa.jina_la_bidhaa,
                    "quantity": qty,
                    # Keep the existing POS response keys while adding
                    # location-neutral fields for Store receipts.
                    "shop_before": before,
                    "shop_after": after,
                    "destination_before": before,
                    "destination_after": after,
                })
            create_activity(request.user, f"Amepokea mzigo kwenye {transfer.destination_location.jina}: {transfer.reference}", "stoo")
            return JsonResponse({
                "ok": True,
                "message": _("Mzigo umepokelewa kikamilifu!"),
                "reference": transfer.reference,
                "received_units": received_units,
                "items": received_items,
                "stock_verified": stock_verified,
                "destination": transfer.destination_location.jina,
            })
        except Exception as e:
            return JsonResponse({"ok": False, "message": str(e)}, status=400)

    if action == "reject":
        try:
            transfer_id = request.POST.get("transfer_id")
            reason = (request.POST.get("reason") or "").strip()
            transfer_guard = StockTransfer.objects.filter(
                pk=transfer_id, duka=duka, completed_at__isnull=True
            ).first()
            if not transfer_guard:
                raise ValueError(_("Mzigo huu si wa biashara hii au tayari umeshashughulikiwa."))
            if transfer_guard.destination_location_id == getattr(store, "id", None):
                store_denied = require_roles(request, "admin", "stoo")
                if store_denied:
                    return store_denied
            from .inventory_services import reject_transfer
            transfer, restored = reject_transfer(transfer_id, request.user, reason)
            create_activity(request.user, f"Amekataa mzigo: {transfer.reference} — {reason}", "stoo")
            return JsonResponse({"ok": True, "message": _("Mzigo umekataliwa na stock imerudishwa Store."), "reference": transfer.reference, "restored": restored})
        except Exception as e:
            return JsonResponse({"ok": False, "message": str(e)}, status=400)

    # 3. KUTUMA MZIGO (TRANSFER YA KAWAIDA)
    try:
        to_id=int(request.POST.get("to_location_id")); from_id=int(request.POST.get("from_location_id") or store.id)
        source=StockLocation.objects.get(pk=from_id,duka=duka,is_active=True); destination=StockLocation.objects.get(pk=to_id,duka=duka,is_active=True)
        items=json.loads(request.POST.get("items") or "[]")
        reason_code=(request.POST.get("reason_code") or "OTHER").strip()
        if reason_code in {"RETURN_TO_STORE", "DAMAGED", "EXPIRED", "CUSTOMER_RETURN"} and source.aina == "STORE" and destination.aina == "SHOP":
            source, destination = destination, source
        reason_text=(request.POST.get("reason_text") or "").strip()
        notes=(request.POST.get("notes") or "").strip()
        from .inventory_services import perform_transfer
        transfer=perform_transfer(duka=duka,source=source,destination=destination,items=items,actor=request.user,reason_code=reason_code,reason_text=reason_text,notes=notes)
        total=sum(int(i.get("qty") or 0) for i in items)
        try:
            create_activity(request.user, f"Transfer {transfer.reference}: {source.jina} → {destination.jina} (Inasubiri Kupokelewa)", "stoo")
        except Exception:
            logger.exception("Transfer activity log failed for reference=%s", transfer.reference)
        return JsonResponse({"ok":True,"reference":transfer.reference,"from":source.jina,"to":destination.jina,"items":len(items),"units":total})
    except Exception as exc:
        logger.exception("Inventory transfer failed")
        return JsonResponse({"ok":False,"message":str(exc) or "Transfer imeshindikana."},status=400)


@login_required(login_url="login")
def inventory_adjustment(request):
    denied=require_roles(request,'admin','stoo')
    if denied:return denied
    if request.method!="POST":return JsonResponse({"ok":False,"message":_("POST only.")},status=405)
    duka=get_store_profile(request); store,shop=ensure_inventory_locations(duka)
    try:
        location_id = int(request.POST.get("location_id") or (store.id if store else 0))
        location = StockLocation.objects.get(pk=location_id, duka=duka, is_active=True)
        items=json.loads(request.POST.get("items") or "[]")
        ref,changed=perform_adjustments(duka=duka,location=location,items=items,actor=request.user,notes=(request.POST.get("notes") or "").strip())
        try:
            create_activity(request.user, f"Stock Adjustment {ref} — {len(items)} products", "stoo")
        except Exception:
            logger.exception("Stock Adjustment activity log failed for reference=%s", ref)
        return JsonResponse({"ok":True,"reference":ref,"items":len(changed)})
    except Exception as exc:
        logger.exception("Inventory adjustment failed")
        return JsonResponse({"ok":False,"message":str(exc) or "Adjustment imeshindikana."},status=400)


@login_required(login_url="login")
def inventory_stock_take(request):
    denied=require_roles(request,'admin','stoo')
    if denied:return denied
    if request.method!="POST":return JsonResponse({"ok":False,"message":_("POST only.")},status=405)
    duka=get_store_profile(request); store,shop=ensure_inventory_locations(duka)
    try:
        location_id = int(request.POST.get("location_id") or (store.id if store else 0))
        location = StockLocation.objects.get(pk=location_id, duka=duka, is_active=True)
        items=json.loads(request.POST.get("items") or "[]")
        notes=(request.POST.get("notes") or "").strip()
        take=perform_stock_take(duka=duka,location=location,items=items,actor=request.user,notes=notes)
        try:
            create_activity(request.user, f"Stock Take {take.reference} imekamilika — {len(items)} products", "stoo")
        except Exception:
            logger.exception("Stock Take activity log failed for reference=%s", take.reference)
        return JsonResponse({"ok":True,"reference":take.reference,"items":len(items),"location":location.jina,"location_id":location.id})
    except Exception as exc:
        logger.exception("Stock take failed")
        return JsonResponse({"ok":False,"message":str(exc) or "Stock Take imeshindikana."},status=400)


@login_required(login_url="login")
@require_GET
def inventory_full_report_pdf(request):
    denied = require_roles(request, "admin", "stoo")
    if denied:
        return denied
    duka = get_store_profile(request)
    store, shop = ensure_inventory_locations(duka)
    if not duka or not store or not shop:
        return JsonResponse({"ok": False, "message": _("Inventory locations hazijapatikana.")}, status=400)
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, LongTable, TableStyle

        products = list(Bidhaa.objects.filter(duka=duka).order_by("jina_la_bidhaa"))
        ids = [product.pk for product in products]
        stocks = {
            (product_id, location_id): int(quantity or 0)
            for product_id, location_id, quantity in ProductStock.objects.filter(
                bidhaa__duka=duka, bidhaa_id__in=ids, location_id__in=[store.pk, shop.pk]
            ).values_list("bidhaa_id", "location_id", "quantity")
        }
        transit = {
            row["bidhaa_id"]: int(row["total"] or 0)
            for row in StockTransferItem.objects.filter(
                transfer__duka=duka, transfer__completed_at__isnull=True, bidhaa_id__in=ids
            ).values("bidhaa_id").annotate(total=Sum("quantity"))
        }
        verified = {}
        for item in StockTakeItem.objects.filter(
            stock_take__duka=duka, stock_take__status="COMPLETED", bidhaa_id__in=ids
        ).select_related("stock_take").order_by("bidhaa_id", "stock_take__location_id", "-stock_take__completed_at", "-pk"):
            key = (item.bidhaa_id, item.stock_take.location_id)
            if key not in verified:
                stamp = item.stock_take.completed_at or item.stock_take.created_at
                verified[key] = timezone.localtime(stamp).strftime("%d %b %Y %H:%M")

        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=10*mm, leftMargin=10*mm, topMargin=12*mm, bottomMargin=12*mm)
        styles = getSampleStyleSheet()
        title = ParagraphStyle("TCInventoryTitle", parent=styles["Title"], alignment=TA_CENTER, textColor=colors.HexColor("#4c1d95"), fontSize=16)
        cell = ParagraphStyle("TCInventoryCell", parent=styles["BodyText"], fontSize=7, leading=9)
        rows = [["Product", "Barcode", f"{store.jina} stock", "Last counted", f"{shop.jina} stock", "Last counted", "In transit", "Total"]]
        store_total = shop_total = transit_total = 0
        for product in products:
            store_qty = stocks.get((product.pk, store.pk), 0)
            shop_qty = stocks.get((product.pk, shop.pk), 0)
            transit_qty = transit.get(product.pk, 0)
            store_total += store_qty
            shop_total += shop_qty
            transit_total += transit_qty
            rows.append([
                Paragraph(escape(product.jina_la_bidhaa or ""), cell),
                Paragraph(escape(product.barcode or "—"), cell),
                str(store_qty), verified.get((product.pk, store.pk), "—"),
                str(shop_qty), verified.get((product.pk, shop.pk), "—"),
                str(transit_qty), str(store_qty + shop_qty + transit_qty),
            ])
        table = LongTable(rows, colWidths=[55*mm, 32*mm, 21*mm, 34*mm, 21*mm, 34*mm, 21*mm, 20*mm], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#4c1d95")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.white),
            ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
            ("FONTSIZE", (0,0), (-1,0), 7), ("FONTSIZE", (0,1), (-1,-1), 7),
            ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#e2e8f0")),
            ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("ALIGN", (2,1), (-1,-1), "RIGHT"),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f8fafc")]),
            ("LEFTPADDING", (0,0), (-1,-1), 4), ("RIGHTPADDING", (0,0), (-1,-1), 4),
            ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ]))
        story = [
            Paragraph("TRADECORE · INVENTORY REPORT", title),
            Paragraph(f"{escape(duka.jina_la_duka or 'TradeCore')} · {timezone.localtime(timezone.now()).strftime('%d %b %Y %H:%M')}", ParagraphStyle("TCInventoryMeta", parent=styles["Normal"], alignment=TA_CENTER, textColor=colors.HexColor("#64748b"))),
            Spacer(1, 5*mm), table, Spacer(1, 4*mm),
            Paragraph(f"Products: {len(products)} · {store.jina}: {store_total} · {shop.jina}: {shop_total} · In transit: {transit_total} · Total units: {store_total + shop_total + transit_total}", styles["Heading3"]),
        ]
        doc.build(story)
        buffer.seek(0)
        response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="TradeCore-Inventory-{timezone.localtime(timezone.now()):%Y%m%d-%H%M}.pdf"'
        return response
    except Exception:
        logger.exception("Inventory full report PDF failed for duka=%s", getattr(duka, "pk", None))
        return JsonResponse({"ok": False, "message": _("Ripoti ya inventory imeshindikana kutengenezwa.")}, status=500)


@login_required(login_url="login")
def product_search_api(request):
    denied = require_roles(request, 'admin', 'stoo', 'cashier')
    if denied:
        return denied
    q = (request.GET.get("q") or "").strip()
    category = (request.GET.get("category") or "").strip()
    stock = (request.GET.get("stock") or "ALL").upper()
    location_key = (request.GET.get("location") or "").strip().lower()
    min_price_raw = request.GET.get("min_price")
    max_price_raw = request.GET.get("max_price")
    min_price = parse_decimal(min_price_raw, None) if min_price_raw not in (None, "") else None
    max_price = parse_decimal(max_price_raw, None) if max_price_raw not in (None, "") else None

    qs = Bidhaa.objects.select_related("kategoria", "retail_profile").all()
    if q:
        query_filter = Q(jina_la_bidhaa__icontains=q) | Q(barcode__icontains=q) | Q(qr_code__icontains=q)
        search_duka = get_store_profile(request)
        if enabled(search_duka, "parts"):
            query_filter |= Q(retail_profile__part_number__icontains=q) | Q(retail_profile__shelf__icontains=q)
        if q.isdigit():
            query_filter |= Q(id=int(q))
        qs = qs.filter(query_filter)
    if category and category != "ALL":
        qs = qs.filter(kategoria_id=int(category)) if category.isdigit() else qs.filter(kategoria__jina=category)
    if min_price is not None:
        qs = qs.filter(bei_ya_kuuzia__gte=min_price)
    if max_price is not None:
        qs = qs.filter(bei_ya_kuuzia__lte=max_price)

    duka = get_store_profile(request)
    requested_location = None
    if duka and getattr(duka, "inventory_location_mode", False) and location_key in {"store", "shop", "duka", "pos"}:
        store_location, shop_location = ensure_inventory_locations(duka)
        requested_location = shop_location if location_key in {"shop", "duka", "pos"} else store_location

    if requested_location:
        stock_subquery = ProductStock.objects.filter(
            bidhaa_id=OuterRef("pk"),
            location=requested_location,
        ).values("quantity")[:1]
        qs = qs.annotate(_location_stock=Coalesce(Subquery(stock_subquery), Value(0)))
        if stock == "IN":
            qs = qs.filter(_location_stock__gt=5)
        elif stock == "LOW":
            qs = qs.filter(_location_stock__gt=0, _location_stock__lte=5)
        elif stock == "OUT":
            qs = qs.filter(_location_stock=0)
    else:
        if stock == "IN":
            qs = qs.filter(idadi_stoo__gt=5)
        elif stock == "LOW":
            qs = qs.filter(idadi_stoo__gt=0, idadi_stoo__lte=5)
        elif stock == "OUT":
            qs = qs.filter(idadi_stoo=0)

    values_fields = [
        "id", "jina_la_bidhaa", "barcode", "kategoria__jina",
        "idadi_stoo", "bei_ya_kununulia", "bei_ya_kuuzia", "retail_profile__part_number", "retail_profile__shelf",
    ]
    if requested_location:
        values_fields.append("_location_stock")
    results = []
    for item in qs.values(*values_fields).order_by("jina_la_bidhaa")[:100]:
        item_stock = item.get("_location_stock", item["idadi_stoo"])
        results.append({
            "id": item["id"],
            "name": item["jina_la_bidhaa"],
            "barcode": item["barcode"] or "",
            "barcode_type": item["barcode"],
            "category": item["kategoria__jina"] if item["kategoria__jina"] else "Kawaida",
            "part_number": item["retail_profile__part_number"] or "",
            "shelf": item["retail_profile__shelf"] or "",
            "stock": int(item_stock or 0),
            "buying_price": str(item["bei_ya_kununulia"]),
            "selling_price": str(item["bei_ya_kuuzia"]),
        })
    return JsonResponse({"results": results, "count": len(results)})


@login_required(login_url="login")
def sajili_bidhaa(request):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied
    if request.method != "POST":
        return redirect("stoo_bidhaa")
    jina = (request.POST.get("jina_la_bidhaa") or "").strip()
    factory_barcode = (request.POST.get("barcode") or "").strip()
    barcode = factory_barcode or generate_internal_barcode()
    bei_k = parse_decimal(request.POST.get("bei_ya_kununulia"))
    bei_u = parse_decimal(request.POST.get("bei_ya_kuuzia"))
    idadi = parse_positive_int(request.POST.get("idadi"), 0)
    kategoria_id = request.POST.get("kategoria_id") or ""
    maelezo = (request.POST.get("maelekezo_maalum") or "").strip()

    if not jina or bei_k < 0 or bei_u < 0:
        messages.error(request, _("Jaza taarifa sahihi za bidhaa."))
        return redirect("stoo_bidhaa")
    if Bidhaa.objects.filter(barcode=barcode).exists():
        messages.error(request, _('Barcode %(barcode)s tayari imesajiliwa kwenye bidhaa nyingine.') % {'barcode': str(barcode)})
        return redirect("stoo_bidhaa")

    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("stoo_bidhaa")
    kategoria = _category_allowed_for_store(kategoria_id, duka) if kategoria_id else None
    bidhaa = Bidhaa.objects.create(
        duka=duka,
        jina_la_bidhaa=jina,
        kategoria=kategoria,
        barcode=barcode,
        bei_ya_kununulia=bei_k,
        bei_ya_kuuzia=bei_u,
        idadi_stoo=0 if duka and getattr(duka, "inventory_location_mode", True) else idadi,
        maelekezo_maalum=maelezo or None,
    )
    if duka and getattr(duka, "inventory_location_mode", True):
        store_location, _unused = ensure_inventory_locations(duka)
        if idadi > 0 and store_location:
            add_stock(duka=duka, bidhaa=bidhaa, location=store_location, quantity=idadi, actor=request.user, reference=f"OPEN-{bidhaa.id}", reason="Opening stock ya bidhaa mpya", movement_type="OPENING")
    create_activity(request.user, f"Bidhaa mpya imesajiliwa: {bidhaa.jina_la_bidhaa} [{bidhaa.barcode}]", "stoo")
    messages.success(request, _("Bidhaa '%(jina_la_bidhaa)s' imesajiliwa. Barcode: %(barcode)s") % {'jina_la_bidhaa': str(bidhaa.jina_la_bidhaa), 'barcode': str(bidhaa.barcode)})
    return redirect("stoo_bidhaa")


@login_required(login_url="login")
def edit_product(request, product_id):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied
    bidhaa = get_object_or_404(Bidhaa, pk=product_id)
    previous_name = bidhaa.jina_la_bidhaa
    if request.method != "POST":
        return redirect("stoo_bidhaa")
    jina = (request.POST.get("jina_la_bidhaa") or "").strip()
    barcode = (request.POST.get("barcode") or bidhaa.barcode or "").strip()
    if not jina or not barcode:
        messages.error(request, _("Jina na barcode ni lazima."))
        return redirect("stoo_bidhaa")
    if Bidhaa.objects.filter(barcode=barcode).exclude(pk=bidhaa.pk).exists():
        messages.error(request, _('Barcode %(barcode)s tayari ipo kwenye bidhaa nyingine.') % {'barcode': str(barcode)})
        return redirect("stoo_bidhaa")
    duka = get_store_profile(request)
    category_id = request.POST.get("kategoria_id")
    selected_category = _category_allowed_for_store(category_id, duka) if category_id else None
    if category_id and not selected_category:
        messages.error(request, _("Category uliyochagua si ya biashara hii."))
        return redirect("stoo_bidhaa")
    old_ai_photo_name = None
    if (
        previous_name != jina
        and bidhaa.picha
        and os.path.basename(bidhaa.picha.name).startswith(f"ai_product_{bidhaa.pk}_")
    ):
        old_ai_photo_name = bidhaa.picha.name
        bidhaa.picha = None

    bidhaa.jina_la_bidhaa = jina
    bidhaa.barcode = barcode
    bidhaa.bei_ya_kununulia = parse_decimal(request.POST.get("bei_ya_kununulia"), bidhaa.bei_ya_kununulia)
    bidhaa.bei_ya_kuuzia = parse_decimal(request.POST.get("bei_ya_kuuzia"), bidhaa.bei_ya_kuuzia)
    requested_stock = parse_nonnegative_int(request.POST.get("idadi"), int(bidhaa.idadi_stoo or 0))
    if category_id:
        bidhaa.kategoria = selected_category
    bidhaa.maelekezo_maalum = (request.POST.get("maelekezo_maalum") or "").strip() or None
    if duka and getattr(duka, "inventory_location_mode", True):
        store_location, _unused = ensure_inventory_locations(duka)
        current = current_quantity(bidhaa, store_location) if store_location else int(bidhaa.idadi_stoo or 0)
        if requested_stock != current and store_location:
            direction = "ADD" if requested_stock > current else "REMOVE"
            qty = abs(requested_stock-current)
            try:
                perform_adjustments(duka=duka, location=store_location, items=[{"id": bidhaa.id, "qty": qty, "direction": direction, "reason": "Edit ya stock"}], actor=request.user, notes="Stock imebadilishwa kupitia Edit Product")
            except ValueError as exc:
                messages.error(request, str(exc))
                return redirect("stoo_bidhaa")
    else:
        bidhaa.idadi_stoo = requested_stock
    bidhaa.save()
    if old_ai_photo_name:
        try:
            Bidhaa._meta.get_field("picha").storage.delete(old_ai_photo_name)
        except Exception:
            logger.exception("Could not remove stale AI product image for product=%s", bidhaa.pk)
    create_activity(request.user, f"Bidhaa imehaririwa: {bidhaa.jina_la_bidhaa}", "stoo")
    messages.success(request, _("Taarifa za bidhaa zimesasishwa."))
    return redirect("stoo_bidhaa")


@login_required(login_url="login")
def delete_product(request, product_id):
    denied = require_roles(request, 'admin')
    ajax = _is_ajax(request)
    if denied:
        if ajax:
            return JsonResponse({
                "ok": False,
                "code": "forbidden",
                "message": _("Huna ruhusa ya kufanya operation hii."),
            }, status=403)
        return denied

    if request.method != "POST":
        if ajax:
            return JsonResponse({
                "ok": False,
                "code": "method_not_allowed",
                "message": _("Tumia POST kufanya operation hii."),
            }, status=405)
        return redirect("stoo_bidhaa")

    bidhaa = get_object_or_404(Bidhaa, pk=product_id)
    jina = bidhaa.jina_la_bidhaa
    mode = (request.POST.get("mode") or "delete").strip().lower()

    if mode in {"deplete_stock", "stock_zero", "zero_stock"}:
        duka = get_store_profile(request)
        location_mode = bool(duka and getattr(duka, "inventory_location_mode", False))
        old_stock = 0
        try:
            if location_mode:
                with transaction.atomic():
                    store_location, shop_location = ensure_inventory_locations(duka)
                    active_locations = [x for x in (store_location, shop_location) if x and x.is_active]
                    stock_rows = ProductStock.objects.filter(
                        bidhaa=bidhaa,
                        location__in=active_locations,
                    ).select_related("location")
                    old_by_location = {
                        row.location_id: int(row.quantity or 0)
                        for row in stock_rows
                    }
                    old_stock = sum(old_by_location.values())
                    if old_stock > 0:
                        for location in active_locations:
                            current = old_by_location.get(location.id, 0)
                            if current > 0:
                                perform_adjustments(
                                    duka=duka,
                                    location=location,
                                    items=[{
                                        "id": bidhaa.id,
                                        "qty": current,
                                        "direction": "REMOVE",
                                        "reason": "Stock zero / bidhaa imeondolewa",
                                    }],
                                    actor=request.user,
                                    notes="Stock imewekwa 0 kupitia Product Management",
                                )
                try:
                    create_activity(
                        request.user,
                        f"Stock ya bidhaa imeondolewa: {jina} ({old_stock} -> 0)",
                        "stoo",
                    )
                except Exception:
                    logger.exception("Stock-zero activity log failed for product %s", product_id)
                message = (
                    f"Stock ya {jina} imewekwa 0."
                    if old_stock > 0
                    else f"{jina} tayari ilikuwa na stock 0."
                )
            else:
                old_stock = int(bidhaa.idadi_stoo or 0)
                if old_stock > 0:
                    bidhaa.idadi_stoo = 0
                    bidhaa.save(update_fields=["idadi_stoo"])
                    try:
                        create_activity(
                            request.user,
                            f"Stock ya bidhaa imeondolewa: {jina} ({old_stock} -> 0)",
                            "stoo",
                        )
                    except Exception:
                        logger.exception("Legacy stock-zero activity log failed for product %s", product_id)
                    message = f"Stock ya {jina} imewekwa 0."
                else:
                    message = f"{jina} tayari ilikuwa na stock 0."
        except Exception:
            logger.exception("Failed to zero stock for product %s", product_id)
            message = "Imeshindikana kubadilisha stock ya bidhaa."
            if ajax:
                return JsonResponse({
                    "ok": False,
                    "code": "stock_update_failed",
                    "id": bidhaa.id,
                    "product_name": jina,
                    "message": message,
                }, status=500)
            messages.error(request, message)
            return redirect("stoo_bidhaa")

    if mode != "delete":
        payload = {
            "ok": False,
            "code": "invalid_mode",
            "message": "Operation ya inventory haijatambuliwa.",
        }
        if ajax:
            return JsonResponse(payload, status=400)
        messages.error(request, payload["message"])
        return redirect("stoo_bidhaa")

    try:
        bidhaa.delete()
    except ProtectedError:
        reasons = []
        try:
            if Mauzo.objects.filter(bidhaa=bidhaa).exists():
                reasons.append("historia ya mauzo")
        except Exception:
            pass
        try:
            if PurchaseRequestItem.objects.filter(bidhaa=bidhaa).exists():
                reasons.append("historia ya purchase request")
        except Exception:
            pass
        reason_text = " na ".join(reasons) if reasons else "historia iliyolindwa kwenye database"
        payload = {
            "ok": False,
            "code": "protected",
            "id": bidhaa.id,
            "product_name": jina,
            "message": (
                f"{jina} haijafutwa kabisa kwa sababu ina {reason_text}. "
                "Tumia 'Weka Stock 0' ili kuiondoa kwenye stock bila kuharibu historia."
            ),
        }
        if ajax:
            return JsonResponse(payload, status=409)
        messages.error(request, payload["message"])
        return redirect("stoo_bidhaa")
    except Exception:
        logger.exception("Product deletion failed for product %s", product_id)
        payload = {
            "ok": False,
            "code": "delete_failed",
            "id": bidhaa.id,
            "product_name": jina,
            "message": "Bidhaa haijafutwa kutokana na kosa la mfumo.",
        }
        if ajax:
            return JsonResponse(payload, status=500)
        messages.error(request, payload["message"])
        return redirect("stoo_bidhaa")

    create_activity(request.user, f"Bidhaa imefutwa: {jina}", "stoo")
    payload = {
        "ok": True,
        "action": "deleted",
        "id": product_id,
        "product_name": jina,
        "message": f"Bidhaa '{jina}' imefutwa kabisa.",
    }
    if ajax:
        return JsonResponse(payload)
    messages.success(request, payload["message"])
    return redirect("stoo_bidhaa")


@login_required(login_url="login")
def regenerate_product_barcode(request, product_id):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied
    if request.method != "POST":
        return redirect("stoo_bidhaa")
    bidhaa = get_object_or_404(Bidhaa, pk=product_id)
    bidhaa.barcode = generate_internal_barcode()
    bidhaa.save(update_fields=["barcode"])
    if _is_ajax(request):
        return JsonResponse({
            "ok": True,
            "product_id": bidhaa.id,
            "product_name": bidhaa.jina_la_bidhaa,
            "barcode": bidhaa.barcode,
            "barcode_image": barcode_svg_data_uri(bidhaa.barcode),
        })
    messages.success(request, _("Barcode mpya imetengenezwa."))
    return redirect("stoo_bidhaa")


def _barcode_export_dimensions(request):
    """Read physical label dimensions shared by PDF, PNG, JPG and SVG exports."""
    try:
        width = float(request.GET.get("width", "50"))
        height = float(request.GET.get("height", "30"))
        if not (10 <= width <= 100 and 10 <= height <= 100):
            raise ValueError("Sticker dimensions out of bounds")
        return width, height
    except (TypeError, ValueError, OverflowError):
        raise ValueError(_("Vipimo vya sticker si sahihi (10–100 mm)."))


def _barcode_label_svg(barcode_svg, product_name, barcode_value, width_mm, height_mm):
    """Wrap the existing barcode drawing in a one-label, physical-size SVG."""
    source = ElementTree.fromstring(barcode_svg)
    source_width = float(source.attrib.get("width") or 200)
    source_height = float(source.attrib.get("height") or 60)
    width_px = width_mm * 96 / 25.4
    height_px = height_mm * 96 / 25.4
    # ReportLab's SVG user units are points; size them as CSS pixels in the label.
    source_scale = 96 / 72
    scaled_width = source_width * source_scale
    scaled_height = source_height * source_scale
    scale = min((width_px - 18) / scaled_width, (height_px - 42) / scaled_height, 1)
    if scale < 0.5 or not _barcode_scale_is_readable(scale, barcode_value):
        raise _barcode_size_error()
    name = escape(str(product_name or ""))
    barcode = re.sub(r"^<\?xml[^>]*>\s*", "", barcode_svg, flags=re.I)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_mm:g}mm" '
        f'height="{height_mm:g}mm" viewBox="0 0 {width_px:.4f} {height_px:.4f}">'
        '<rect width="100%" height="100%" fill="white"/>'
        f'<text x="50%" y="18" font-family="Arial,sans-serif" font-weight="bold" '
        f'font-size="11" text-anchor="middle">{name}</text>'
        f'<g transform="translate({(width_px-scaled_width*scale)/2:.4f},'
        f'{height_px-18-scaled_height*scale:.4f}) scale({source_scale*scale:.6f})">{barcode}</g>'
        f'<text x="50%" y="{height_px-5}" font-family="Arial,sans-serif" '
        f'font-size="8" text-anchor="middle">{escape(str(barcode_value or ""))}</text></svg>'
    )


def _barcode_label_png(barcode_svg, product_name, barcode_value, width_mm, height_mm):
    """Render one label on an 8-dot/mm thermal printer grid."""
    dpi = THERMAL_DPI
    px_per_mm = THERMAL_DOTS_PER_MM
    width_px = max(1, round(width_mm * px_per_mm))
    height_px = max(1, round(height_mm * px_per_mm))
    image = Image.new("RGB", (width_px, height_px), "white")
    draw = ImageDraw.Draw(image)
    font_size = max(10, round(7 * dpi / 72))
    font = None
    for font_path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ):
        try:
            font = ImageFont.truetype(font_path, font_size)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()

    label = str(product_name or "")
    max_text_width = width_px - round(5 * px_per_mm)
    while label and draw.textbbox((0, 0), label, font=font)[2] > max_text_width:
        label = label[:-1]
    if label != str(product_name or "") and label:
        label = label.rstrip() + "…"
    title_top = round(2 * px_per_mm)
    draw.text((width_px / 2, title_top), label, fill="black", font=font, anchor="mt")

    source = ElementTree.fromstring(barcode_svg)
    barcode_group = next(
        (
            element for element in source.iter()
            if element.tag.rsplit("}", 1)[-1] == "g" and element.attrib.get("id") == "group"
        ),
        source,
    )
    source_width = float(source.attrib.get("width") or 200)
    source_height = float(source.attrib.get("height") or 60)
    code_font_size = max(8, round(5 * dpi / 72))
    code_font = None
    for font_path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        try:
            code_font = ImageFont.truetype(font_path, code_font_size)
            break
        except OSError:
            continue
    if code_font is None:
        code_font = ImageFont.load_default()
    code_text = str(barcode_value or "")
    code_max_width = width_px - round(5 * px_per_mm)
    while code_text and draw.textbbox((0, 0), code_text, font=code_font)[2] > code_max_width:
        code_font_size = max(8, code_font_size - 1)
        if code_font_size <= 8:
            code_text = code_text[:-1]
        else:
            try:
                code_font = ImageFont.truetype(font_path, code_font_size)
            except OSError:
                code_font = ImageFont.load_default()
    code_box = draw.textbbox((0, 0), code_text, font=code_font)
    code_height = max(1, code_box[3] - code_box[1])
    code_top = height_px - round(1.5 * px_per_mm) - code_height
    draw.text((width_px / 2, code_top), code_text, fill="black", font=code_font, anchor="mt")

    title_box = draw.textbbox((0, 0), label, font=font)
    title_height = max(1, title_box[3] - title_box[1])
    bars_top = title_top + title_height + round(0.8 * px_per_mm)
    bars_bottom = code_top - round(0.8 * px_per_mm)
    available_width = width_px - round(5 * px_per_mm)
    available_height = max(1, bars_bottom - bars_top)
    # ReportLab SVG coordinates are points. Convert them to the printer's native
    # pixels per point before fitting so each module lands on the 8-dot/mm grid.
    pixels_per_point = dpi / 72
    scale = min(
        available_width / (source_width * pixels_per_point),
        available_height / (source_height * pixels_per_point),
        1,
    )
    if scale < 0.5 or not _barcode_scale_is_readable(scale, barcode_value):
        raise _barcode_size_error()
    unit_scale = pixels_per_point * scale
    # Snap the left origin to an integer printer dot. Centering at a half-dot
    # makes Python's tie rounding alternate 2/4-dot bars for a true 3-dot module.
    x_offset = round((width_px - source_width * unit_scale) / 2)
    y_offset = bars_top
    # Only draw visible barcode geometry. The SVG clipPath also has a large
    # rectangle that must never be treated as a black bar.
    for rect in barcode_group.iter():
        if rect.tag.rsplit("}", 1)[-1] != "rect":
            continue
        style = rect.attrib.get("style", "")
        fill = re.search(r"(?:^|;)\s*fill\s*:\s*([^;]+)", style, flags=re.I)
        color = (fill.group(1).strip().lower() if fill else rect.attrib.get("fill", "black").lower())
        if color in {"none", "white", "#fff", "#ffffff", "rgb(100%,100%,100%)"}:
            continue
        try:
            x = float(rect.attrib.get("x", "0"))
            y = float(rect.attrib.get("y", "0"))
            bar_width = float(rect.attrib.get("width", "0"))
            bar_height = float(rect.attrib.get("height", "0"))
        except ValueError:
            continue
        if bar_width <= 0 or bar_height <= 0:
            continue
        # Round both edges to the device's dot grid. The narrow EAN-13 module
        # is exactly 3 printer dots at 203.2 DPI, with no antialiasing pass.
        left = round(x_offset + x * unit_scale)
        top = round(y_offset + (source_height - y - bar_height) * unit_scale)
        right = max(left, round(x_offset + (x + bar_width) * unit_scale) - 1)
        bottom = max(top, round(y_offset + (source_height - y) * unit_scale) - 1)
        draw.rectangle((left, top, right, bottom), fill="black")

    output = BytesIO()
    image.save(output, format="PNG", dpi=(dpi, dpi), optimize=True)
    return output.getvalue()


def _barcode_label_jpg(barcode_svg, product_name, barcode_value, width_mm, height_mm):
    """Create a genuine RGB JPEG from the same high-resolution label renderer."""
    png_bytes = _barcode_label_png(barcode_svg, product_name, barcode_value, width_mm, height_mm)
    with Image.open(BytesIO(png_bytes)) as source:
        output = BytesIO()
        source.convert("RGB").save(
            output, format="JPEG", quality=95, subsampling=0,
            dpi=(THERMAL_DPI, THERMAL_DPI), optimize=True,
        )
        return output.getvalue()

@login_required(login_url="login")
def print_product_barcode(request, product_id):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied

    bidhaa = get_object_or_404(Bidhaa, pk=product_id)
    barcode_value = str(bidhaa.barcode or '').strip()

    if not barcode_value:
        return HttpResponse(_("Barcode haijapatikana kwa bidhaa hii."), status=400)

    try:
        barcode_svg = _barcode_svg(
            barcode_value,
            max_width_mm=72,
            height_mm=18.5,
        )
    except Exception:
        logger.exception(
            "Machine-readable barcode rendering failed for product %s",
            product_id,
        )
        return HttpResponse(
            _("Barcode halisi imeshindikana kutengenezwa. Hakuna fake barcode itakayochapishwa."),
            status=500,
        )

    export_format = request.GET.get("format")
    if export_format in {"pdf", "png", "jpg", "label-svg"}:
        try:
            width, height = _barcode_export_dimensions(request)
        except ValueError as error:
            return HttpResponse(str(error), status=400)

        if export_format == "label-svg":
            try:
                label = _barcode_label_svg(barcode_svg, bidhaa.jina_la_bidhaa, barcode_value, width, height)
            except (ValueError, ElementTree.ParseError) as error:
                return HttpResponse(str(error), status=400)
            response = HttpResponse(label, content_type="image/svg+xml; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="tradecore-label-%s.svg"' % product_id
            response["Cache-Control"] = "private, no-store, max-age=0"
            response["X-Content-Type-Options"] = "nosniff"
            return response

        if export_format in {"png", "jpg"}:
            try:
                is_png = export_format == "png"
                renderer = _barcode_label_png if is_png else _barcode_label_jpg
                label = renderer(barcode_svg, bidhaa.jina_la_bidhaa, barcode_value, width, height)
            except (ValueError, ElementTree.ParseError) as error:
                return HttpResponse(str(error), status=400)
            extension = "png" if is_png else "jpg"
            response = HttpResponse(label, content_type="image/png" if is_png else "image/jpeg")
            response["Content-Disposition"] = 'attachment; filename="tradecore-label-%s.%s"' % (product_id, extension)
            response["Cache-Control"] = "private, no-store, max-age=0"
            response["X-Content-Type-Options"] = "nosniff"
            response["X-Image-DPI"] = str(THERMAL_DPI)
            return response

    # One physical sticker per PDF; copies are selected in the Print Label app.
    if export_format == "pdf":
        output = BytesIO()
        pdf = pdf_canvas.Canvas(output, pagesize=(width * mm, height * mm), pageCompression=1)
        # Fit real machine-readable barcode inside the selected media dimensions.
        name = str(bidhaa.jina_la_bidhaa or "")
        pdf.setFont("Helvetica-Bold", 7)
        available = width * mm - 5 * mm
        while name and pdf.stringWidth(name, "Helvetica-Bold", 7) > available:
            name = name[:-1]
        pdf.drawCentredString(width * mm / 2, height * mm - 5.5 * mm, name)
        try:
            kind = "EAN13" if _is_valid_ean13(barcode_value) else "Code128"
            if kind == "Code128" and any(ord(c) < 32 or ord(c) > 127 for c in barcode_value):
                raise ValueError("Unsupported barcode characters")
            drawing = createBarcodeDrawing(kind, value=barcode_value, barHeight=18.5 * mm,
                                           barWidth=BARCODE_X_DIMENSION_MM * mm,
                                           humanReadable=False)
            scale = min(1.0, available / drawing.width, (height * mm - 11 * mm) / drawing.height)
            if scale < 0.50 or not _barcode_scale_is_readable(scale, barcode_value):
                return HttpResponse(str(_barcode_size_error()), status=400)
            pdf.saveState()
            pdf.translate((width * mm - drawing.width * scale) / 2, 2.5 * mm)
            pdf.scale(scale, scale)
            drawing.drawOn(pdf, 0, 0)
            pdf.restoreState()
        except ValueError as error:
            return HttpResponse(str(error), status=400)
        except Exception:
            logger.exception("PDF barcode drawing failed for product %s", product_id)
            return HttpResponse(_("Barcode PDF imeshindikana kutengenezwa."), status=400)
        pdf.showPage()
        pdf.save()
        response = HttpResponse(output.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="tradecore-label-%s.pdf"' % product_id
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    # Read-only image response used by Inventory > Barcode > View.
    # The same authenticated route is reused; no barcode mutation or print is triggered.
    if request.GET.get("format") == "svg":
        response = HttpResponse(barcode_svg, content_type="image/svg+xml; charset=utf-8")
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    safe_name = escape(bidhaa.jina_la_bidhaa)
    category_name = escape(
        bidhaa.kategoria.jina if getattr(bidhaa, "kategoria", None) else ""
    )

    # Thermal-only Print Studio. Each sticker is a separate print page. This avoids
    # Chrome's long-page pagination (e.g. 100 labels becoming 2 A4-like pages).
    html = r'''<!doctype html>
<html lang="sw">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Barcode Print Studio — __PRODUCT_NAME_TITLE__</title>
<style>
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;background:#eef0f4;color:#111827}
button,select,input{font:inherit}
button{border:0;border-radius:12px;padding:10px 15px;font-weight:800;cursor:pointer}
.topbar{position:sticky;top:0;z-index:50;background:rgba(255,255,255,.96);backdrop-filter:blur(14px);border-bottom:1px solid #e5e7eb;padding:14px 18px}
.topbar-inner{max-width:1220px;margin:auto;display:flex;align-items:center;justify-content:space-between;gap:14px}
.title{font-size:18px;font-weight:900}.subtitle{margin-top:3px;color:#6b7280;font-size:11px}
.actions{display:flex;gap:8px;flex-wrap:wrap}.btn-print{background:#4c1d95;color:#fbbf24}.btn-back{background:#f3f4f6;color:#374151}
.layout{max-width:1220px;margin:auto;padding:18px;display:grid;grid-template-columns:335px 1fr;gap:18px;align-items:start}
.panel{background:#fff;border:1px solid #e5e7eb;border-radius:22px;padding:18px;box-shadow:0 10px 30px rgba(15,23,42,.08)}
.section-title{font-size:10px;text-transform:uppercase;letter-spacing:.12em;font-weight:900;color:#6b7280;margin-bottom:8px}
.field{margin-bottom:14px}.field label{display:block;font-size:12px;font-weight:800;margin-bottom:6px}
.field select,.field input{width:100%;padding:11px 12px;border:1px solid #d1d5db;border-radius:12px;background:#fff;outline:none}
.field select:focus,.field input:focus{border-color:#7c3aed;box-shadow:0 0 0 3px rgba(124,58,237,.10)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}.custom-box{display:none;margin-top:8px;margin-bottom:14px;padding:12px;border-radius:16px;background:#faf5ff;border:1px solid #e9d5ff}
.summary{margin-top:10px;padding:12px;border-radius:16px;background:#f9fafb;border:1px solid #e5e7eb}.summary-row{display:flex;justify-content:space-between;gap:12px;padding:4px 0;font-size:11px}.summary-row strong{font-weight:900}
.fit-ok{color:#047857}.fit-warning{color:#b45309}.live-note{margin-top:12px;padding:11px 12px;border-radius:14px;background:#f5f3ff;border:1px solid #ddd6fe;color:#5b21b6;font-size:10px;line-height:1.5}
.help{color:#6b7280;font-size:10px;line-height:1.5;margin-top:12px}
.stage{min-height:calc(100vh - 100px);display:flex;justify-content:center;align-items:flex-start;padding:8px;overflow:auto}
.preview-roll{background:#d1d5db;padding:14px;border-radius:18px;box-shadow:inset 0 0 0 1px rgba(17,24,39,.08)}
.paper{position:relative;background:#fff;box-shadow:0 18px 50px rgba(15,23,42,.22);overflow:hidden}
.preview-label{position:absolute;left:7px;top:7px;z-index:5;padding:4px 8px;border-radius:999px;background:rgba(17,24,39,.86);color:#fff;font-size:8px;font-weight:900}
.label-stack{width:100%;display:flex;flex-direction:column;align-items:center}.print-page{width:100%;display:flex;justify-content:center;align-items:flex-start;flex:0 0 auto}.screen-gap{flex:0 0 auto}
.label{flex:0 0 auto;background:#fff;border:.25mm solid #111827;padding:2mm;display:flex;flex-direction:column;justify-content:space-between;overflow:hidden}
.product-name{font-size:9pt;font-weight:900;line-height:1.06;text-align:center;word-break:break-word;min-height:6mm;display:flex;align-items:center;justify-content:center}
.barcode-wrap{width:100%;display:flex;justify-content:center;align-items:center;min-height:10mm;overflow:hidden}.barcode-wrap svg{display:block;width:auto!important;height:auto!important;max-width:100%;max-height:18.5mm;shape-rendering:crispEdges}
.barcode-number,.price{display:none!important}.roll-note{margin-top:10px;font-size:10px;color:#6b7280;text-align:center}
@media(max-width:900px){.layout{grid-template-columns:1fr}}
@media print{
 html,body{margin:0!important;padding:0!important;background:#fff!important;width:__ROLL_WIDTH_DEFAULT_MM__mm!important;height:auto!important}
 .no-print{display:none!important}
 .layout{display:block!important;width:__ROLL_WIDTH_DEFAULT_MM__mm!important;max-width:none!important;margin:0!important;padding:0!important}
 .stage{display:block!important;width:__ROLL_WIDTH_DEFAULT_MM__mm!important;min-height:0!important;margin:0!important;padding:0!important;overflow:visible!important}
 .stage>div{width:__ROLL_WIDTH_DEFAULT_MM__mm!important;margin:0!important;padding:0!important}
 .preview-roll{width:__ROLL_WIDTH_DEFAULT_MM__mm!important;margin:0!important;padding:0!important;border-radius:0!important;background:#fff!important;box-shadow:none!important}
 .paper{width:__ROLL_WIDTH_DEFAULT_MM__mm!important;height:auto!important;margin:0!important;padding:0!important;background:#fff!important;box-shadow:none!important;overflow:visible!important}
 .preview-label{display:none!important}
 .label-stack{width:__ROLL_WIDTH_DEFAULT_MM__mm!important;display:block!important;margin:0!important;padding:0!important}
 .print-page{width:__ROLL_WIDTH_DEFAULT_MM__mm!important;height:__LABEL_HEIGHT_DEFAULT_MM__mm!important;min-height:__LABEL_HEIGHT_DEFAULT_MM__mm!important;display:flex!important;justify-content:center!important;align-items:flex-start!important;margin:0!important;padding:0!important;break-after:page;page-break-after:always;overflow:hidden!important}
 .print-page:last-child{break-after:auto!important;page-break-after:auto!important}
 .screen-gap{display:none!important}
 .label{width:__LABEL_WIDTH_DEFAULT_MM__mm!important;height:__LABEL_HEIGHT_DEFAULT_MM__mm!important;min-width:__LABEL_WIDTH_DEFAULT_MM__mm!important;min-height:__LABEL_HEIGHT_DEFAULT_MM__mm!important;margin:0!important;padding:2mm!important;box-shadow:none!important}
 .barcode-wrap svg{max-width:100%!important;max-height:18.5mm!important;height:auto!important;shape-rendering:crispEdges!important}
 @page{size:__ROLL_WIDTH_DEFAULT_MM__mm __LABEL_HEIGHT_DEFAULT_MM__mm;margin:0!important}
}
</style>
</head>
<body data-tradecore-user="__TRADECORE_USER_ID__">
<div class="topbar no-print"><div class="topbar-inner"><div><div class="title">Barcode Print Studio</div><div class="subtitle">Thermal label roll only — kila export ina label moja. Weka copies kwenye Print Label app.</div></div><div class="actions"><button class="btn-back" type="button" onclick="history.back()">← Rudi</button><button class="btn-print" type="button" onclick="downloadPdf()">⬇ PDF</button><button class="btn-print" type="button" onclick="downloadImage('png')">⬇ PNG</button><button class="btn-print" type="button" onclick="downloadImage('jpg')">⬇ JPG</button><button class="btn-print" type="button" onclick="downloadImage('svg')">⬇ SVG</button><button class="btn-print" type="button" onclick="printDirectTspl()">Direct Print · TSPL Bridge</button><button class="btn-back" type="button" onclick="showDirectPrintHelp()">Printer Help</button><button class="btn-back" type="button" onclick="openPrintOptions()">Browser Print</button></div></div></div>
<div class="layout">
<aside class="panel no-print">
<div class="section-title">Printer / Roll</div><div class="field"><label for="printerProfile">Upana wa Roll / Printer</label><select id="printerProfile"></select></div>
<div class="section-title">Label / Sticker</div><div class="field"><label for="labelProfile">Chagua Design / Size</label><select id="labelProfile"></select></div>
<div id="customBox" class="custom-box"><div class="section-title" style="color:#6d28d9">Custom Size</div><div class="grid2"><div class="field"><label for="customWidth">Label Width (mm)</label><input id="customWidth" type="number" min="10" step="0.1" value="50"></div><div class="field"><label for="customHeight">Label Height (mm)</label><input id="customHeight" type="number" min="10" step="0.1" value="30"></div></div><div class="field"><label for="customGap">Gap / Preview spacing (mm)</label><input id="customGap" type="number" min="0" step="0.1" value="2"></div><div class="field"><label for="customRollWidth">Roll / Media Width (mm)</label><input id="customRollWidth" type="number" min="20" step="0.1" value="58"></div></div>
<div class="summary"><div class="summary-row"><span>Roll width</span><strong id="summaryPrinter">58 mm</strong></div><div class="summary-row"><span>Label size</span><strong id="summaryLabel">50 × 30 mm</strong></div><div class="summary-row"><span>Preview gap</span><strong id="summaryGap">2 mm</strong></div><div class="summary-row"><span>File</span><strong>1 label</strong></div><div class="summary-row"><span>Print page</span><strong id="summaryPage">58 × 30 mm</strong></div><div class="summary-row"><span>Fit</span><strong id="summaryFit" class="fit-ok">OK</strong></div></div>
<div id="fitMessage" class="live-note">__PRINT_QUALITY_NOTE__</div>
<div class="help"><strong>__PRODUCT_NAME_HELP__</strong>__CATEGORY_HELP__<br>Barcode value imehifadhiwa database; hapa tunabadilisha presentation na print geometry tu.</div>
</aside>
<main class="stage"> <div><div class="preview-roll"><div id="paper" class="paper"><div class="preview-label">ONE LABEL · LIVE PREVIEW</div><div id="labelStack" class="label-stack"></div></div></div><div class="roll-note no-print">Studio inatengeneza label moja kwa file au browser print. Chagua copies kwenye Print Label app.</div></div></main>
</div>
<div id="studioPrintOptions" class="studio-print-options no-print" aria-hidden="true"><div class="studio-print-card" role="dialog" aria-modal="true" aria-labelledby="studioPrintOptionsTitle"><div class="studio-print-head"><div><strong id="studioPrintOptionsTitle">__TC_STUDIO_PRINT_TITLE__</strong><p>__TC_STUDIO_PRINT_DESCRIPTION__</p></div><button type="button" onclick="closePrintOptions()" aria-label="__TC_STUDIO_CLOSE__">×</button></div><div class="studio-print-actions"><button type="button" onclick="runStudioPrintAction('print')">__TC_STUDIO_BROWSER_PRINT__</button><button type="button" onclick="runStudioPrintAction('pdf')">__TC_STUDIO_DOWNLOAD_PDF__</button><button type="button" onclick="runStudioPrintAction('png')">__TC_STUDIO_DOWNLOAD_PNG__</button><button type="button" onclick="runStudioPrintAction('jpg')">__TC_STUDIO_DOWNLOAD_JPG__</button><button type="button" onclick="runStudioPrintAction('svg')">__TC_STUDIO_DOWNLOAD_SVG__</button><button type="button" onclick="runStudioPrintAction('tspl')">__TC_STUDIO_DIRECT_TSPL__</button></div><button class="studio-print-cancel" type="button" onclick="closePrintOptions()">__TC_STUDIO_CANCEL__</button></div></div>
<style>.studio-print-options{display:none;position:fixed;inset:0;z-index:9999;background:rgba(15,23,42,.58);align-items:center;justify-content:center;padding:16px;font-family:system-ui,sans-serif}.studio-print-options.is-open{display:flex}.studio-print-card{width:min(440px,100%);border-radius:22px;background:#fff;padding:20px;box-shadow:0 24px 70px rgba(15,23,42,.25)}.studio-print-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}.studio-print-head strong{font-size:18px}.studio-print-head p{margin:5px 0 0;color:#64748b;font-size:12px}.studio-print-head button{border:0;border-radius:50%;width:32px;height:32px;font-size:20px;background:#f1f5f9;cursor:pointer}.studio-print-actions{display:grid;gap:8px;margin-top:18px}.studio-print-actions button,.studio-print-cancel{border:0;border-radius:12px;padding:12px;text-align:left;font-weight:800;cursor:pointer}.studio-print-actions button{background:#6d28d9;color:#fff}.studio-print-cancel{width:100%;margin-top:10px;background:#f1f5f9;color:#475569;text-align:center}</style>
<style id="dynamicPrintStyle"></style>
<script>
function openPrintOptions(){document.getElementById('studioPrintOptions')?.classList.add('is-open')}
function closePrintOptions(){document.getElementById('studioPrintOptions')?.classList.remove('is-open')}
function runStudioPrintAction(action){closePrintOptions();if(action==='print')window.print();else if(action==='pdf')downloadPdf();else if(action==='png'||action==='jpg'||action==='svg')downloadImage(action);else if(action==='tspl')printDirectTspl()}
const PRINTERS=[{id:'thermal58',name:'Thermal Roll — 58 mm',width:58},{id:'thermal80',name:'Thermal Roll — 80 mm',width:80}];
const LABEL_PRESETS=[{id:'40x20',name:'Small Barcode — 40 × 20 mm',width:40,height:20,gap:2,recommendedRoll:58},{id:'40x30',name:'Small Barcode — 40 × 30 mm',width:40,height:30,gap:2,recommendedRoll:58},{id:'50x25',name:'Barcode — 50 × 25 mm',width:50,height:25,gap:2,recommendedRoll:58},{id:'50x30',name:'Barcode — 50 × 30 mm',width:50,height:30,gap:2,recommendedRoll:58},{id:'60x30',name:'Barcode — 60 × 30 mm',width:60,height:30,gap:2,recommendedRoll:80},{id:'70x40',name:'Large Barcode — 70 × 40 mm',width:70,height:40,gap:2,recommendedRoll:80},{id:'80x50',name:'Large Label — 80 × 50 mm',width:80,height:50,gap:3,recommendedRoll:80},{id:'custom',name:'Custom — Weka vipimo',custom:true}];
const PRODUCT_NAME=__PRODUCT_NAME_JSON__;
const BARCODE_VALUE=__BARCODE_VALUE_JSON__;
const BARCODE_SVG=__BARCODE_SVG_JSON__;
const PRINT_QUALITY_NOTE=__PRINT_QUALITY_NOTE_JSON__;
const printerSelect=document.getElementById('printerProfile'),labelSelect=document.getElementById('labelProfile'),customBox=document.getElementById('customBox'),customWidth=document.getElementById('customWidth'),customHeight=document.getElementById('customHeight'),customGap=document.getElementById('customGap'),customRollWidth=document.getElementById('customRollWidth'),paper=document.getElementById('paper'),stack=document.getElementById('labelStack');
PRINTERS.forEach(p=>{const o=document.createElement('option');o.value=p.id;o.textContent=p.name;printerSelect.appendChild(o)});
LABEL_PRESETS.forEach(p=>{const o=document.createElement('option');o.value=p.id;o.textContent=p.name;labelSelect.appendChild(o)});
printerSelect.value='thermal58';labelSelect.value='50x30';
function getLabel(){const p=LABEL_PRESETS.find(x=>x.id===labelSelect.value);if(p&&!p.custom)return p;return {id:'custom',custom:true,width:Math.max(10,Number(customWidth.value)||50),height:Math.max(10,Number(customHeight.value)||30),gap:Math.max(0,Number(customGap.value)||0),recommendedRoll:Math.max(20,Number(customRollWidth.value)||58)}}
function getRollWidth(){return labelSelect.value==='custom'?Math.max(20,Number(customRollWidth.value)||58):(PRINTERS.find(p=>p.id===printerSelect.value)||PRINTERS[0]).width}
function updateDynamicPrintStyle(roll,label){document.getElementById('dynamicPrintStyle').textContent=`@media print{.paper,.label-stack{width:${roll}mm!important}.print-page{width:${roll}mm!important;height:${label.height}mm!important;min-height:${label.height}mm!important}.label{width:${label.width}mm!important;height:${label.height}mm!important}}@page{size:${roll}mm ${label.height}mm;margin:0}`}
function updateFit(roll,label){const fit=document.getElementById('summaryFit'),msg=document.getElementById('fitMessage');if(label.width<=roll){fit.textContent='OK';fit.className='fit-ok';msg.textContent=PRINT_QUALITY_NOTE}else{fit.textContent='Too Wide';fit.className='fit-warning';msg.textContent='Label ni pana kuliko roll. Chagua roll pana zaidi au punguza Label Width.'}}
function renderPreview(){customBox.style.display=labelSelect.value==='custom'?'block':'none';const label=getLabel(),roll=getRollWidth();paper.style.width=roll+'mm';paper.style.height=label.height+'mm';stack.replaceChildren();const page=document.createElement('div');page.className='print-page';page.style.width=roll+'mm';page.style.height=label.height+'mm';const el=document.createElement('div');el.className='label';el.style.width=label.width+'mm';el.style.height=label.height+'mm';const name=document.createElement('div');name.className='product-name';name.textContent=PRODUCT_NAME;const bw=document.createElement('div');bw.className='barcode-wrap';bw.innerHTML=BARCODE_SVG;el.appendChild(name);el.appendChild(bw);page.appendChild(el);stack.appendChild(page);document.getElementById('summaryPrinter').textContent=roll.toFixed(1)+' mm';document.getElementById('summaryLabel').textContent=label.width.toFixed(1)+' × '+label.height.toFixed(1)+' mm';document.getElementById('summaryGap').textContent=label.gap.toFixed(1)+' mm';document.getElementById('summaryPage').textContent=roll.toFixed(1)+' × '+label.height.toFixed(1)+' mm';updateFit(roll,label);updateDynamicPrintStyle(roll,label)}
function syncPresetRoll(){const p=LABEL_PRESETS.find(x=>x.id===labelSelect.value);if(p&&p.recommendedRoll)printerSelect.value=p.recommendedRoll===80?'thermal80':'thermal58';renderPreview()}
function downloadPdf(){const l=getLabel();if(l.width>getRollWidth()){alert('Label ni pana kuliko roll.');return}const url=new URL(window.location.href);url.search='';url.searchParams.set('format','pdf');url.searchParams.set('width',l.width);url.searchParams.set('height',l.height);window.location.href=url.toString()}
function saveBlob(blob,filename){const u=URL.createObjectURL(blob);const a=document.createElement('a');a.href=u;a.download=filename;document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),10000)}
async function downloadImage(type){try{const l=getLabel();if(l.width>getRollWidth())throw Error('Label ni pana kuliko roll');const url=new URL(window.location.href);url.search='';url.searchParams.set('format',type==='svg'?'label-svg':type);url.searchParams.set('width',l.width);url.searchParams.set('height',l.height);const response=await fetch(url.toString(),{credentials:'same-origin',cache:'no-store'});if(!response.ok)throw Error((await response.text())||'Image imeshindikana');const blob=await response.blob();const filename=`tradecore-label-${l.width}x${l.height}.${type}`;saveBlob(blob,filename)}catch(e){alert(e.message||'Image imeshindikana')}}
const printerUserScope=String(document.body.dataset.tradecoreUser||'session').replace(/[^a-zA-Z0-9_-]/g,'');
const printerQueueKey=`tradecore_default_printer_${printerUserScope}_v2`;
const printerTokenKey=`tradecore_pos5820_bridge_token_${printerUserScope}`;
function readPrinterPreference(key,legacyKey,storage){try{let value=storage.getItem(key);if(!value){value=storage.getItem(legacyKey);if(value){storage.setItem(key,value);storage.removeItem(legacyKey)}}return value||''}catch(e){return ''}}
async function printDirectTspl(){try{const l=getLabel();if(l.width>50||l.width>getRollWidth())throw Error('POS-5820 TSPL bridge inaunga mkono label hadi 50 mm pekee.');let token=readPrinterPreference(printerTokenKey,'tradecore_pos5820_bridge_token',sessionStorage);if(!token){token=window.prompt('Weka token iliyoonyeshwa na local print bridge.');if(!token)return}const response=await fetch('http://127.0.0.1:8765/print',{method:'POST',mode:'cors',credentials:'omit',headers:{'Authorization':`Bearer ${token}`,'Content-Type':'application/json'},body:JSON.stringify({printer:readPrinterPreference(printerQueueKey,'tradecore_default_printer_v1',localStorage)||undefined,width_mm:l.width,height_mm:l.height,product_name:PRODUCT_NAME,barcode:BARCODE_VALUE})});const data=await response.json().catch(()=>({}));if(!response.ok){if(response.status===401)sessionStorage.removeItem(printerTokenKey);throw Error(data.error||'Local print bridge haikupatikana.')}sessionStorage.setItem(printerTokenKey,token);alert(data.message||'Label moja imetumwa kwa POS-5820.')}catch(e){alert(e.message||'Direct print imeshindikana. Hakuna print iliyotumwa.')}}
function showDirectPrintHelp(){alert('POS-5820 clones zinaweza kutumia TSPL au ESC/POS. Direct Print hufanya kazi kwa printer yenye TSPL pekee na local print bridge inayoendesha kwenye kompyuta iliyounganishwa na printer. USB/Bluetooth hupitia print queue ya mfumo; browser haiunganishi Bluetooth Classic moja kwa moja. Hakikisha lebo/manual ya kifaa inasema TSPL kabla ya kutuma.')} 
printerSelect.addEventListener('change',renderPreview);labelSelect.addEventListener('change',syncPresetRoll);[customWidth,customHeight,customGap,customRollWidth].forEach(el=>el.addEventListener('input',renderPreview));renderPreview();
</script>
</body>
</html>'''

    language_code = str(getattr(request, "LANGUAGE_CODE", "en")).lower()
    print_quality_note = (
        "Chapisha kwa 100% / Actual size; zima Fit to page. Kwenye Print Label, weka sticker size iliyoonyeshwa hapo juu."
        if language_code.startswith("sw")
        else "Print at 100% / Actual size; turn off Fit to page. In Print Label, set the sticker to the exact size shown above."
    )

    studio_i18n = {
        'Barcode Print Studio': _('Barcode Print Studio'),
        'Thermal label roll only — kila export ina label moja. Weka copies kwenye Print Label app.': _('Thermal label roll only — kila export ina label moja. Weka copies kwenye Print Label app.'),
        '← Rudi': _('← Rudi'),
        'Direct Print · TSPL Bridge': _('Direct Print · TSPL Bridge'),
        'Printer Help': _('Printer Help'),
        'Browser Print': _('Browser Print'),
        'Printer / Roll': _('Printer / Roll'),
        'Upana wa Roll / Printer': _('Upana wa Roll / Printer'),
        'Label / Sticker': _('Label / Sticker'),
        'Chagua Design / Size': _('Chagua Design / Size'),
        'Custom Size': _('Custom Size'),
        'Label Width (mm)': _('Label Width (mm)'),
        'Label Height (mm)': _('Label Height (mm)'),
        'Gap / Preview spacing (mm)': _('Gap / Preview spacing (mm)'),
        'Roll / Media Width (mm)': _('Roll / Media Width (mm)'),
        'Roll width': _('Roll width'),
        'Label size': _('Label size'),
        'Preview gap': _('Preview gap'),
        'File': _('File'),
        '1 label': _('1 label'),
        'Print page': _('Print page'),
        'Fit': _('Fit'),
        'OK': _('OK'),
        'Too Wide': _('Too Wide'),
        'Kila file au browser print ina label moja. Weka copies kwenye Print Label app.': _('Kila file au browser print ina label moja. Weka copies kwenye Print Label app.'),
        'Label ni pana kuliko roll. Chagua roll pana zaidi au punguza Label Width.': _('Label ni pana kuliko roll. Chagua roll pana zaidi au punguza Label Width.'),
        'Barcode value imehifadhiwa database; hapa tunabadilisha presentation na print geometry tu.': _('Barcode value imehifadhiwa database; hapa tunabadilisha presentation na print geometry tu.'),
        'ONE LABEL · LIVE PREVIEW': _('ONE LABEL · LIVE PREVIEW'),
        'Studio inatengeneza label moja kwa file au browser print. Chagua copies kwenye Print Label app.': _('Studio inatengeneza label moja kwa file au browser print. Chagua copies kwenye Print Label app.'),
        'Thermal Roll — 58 mm': _('Thermal Roll — 58 mm'),
        'Thermal Roll — 80 mm': _('Thermal Roll — 80 mm'),
        'Small Barcode — 40 × 20 mm': _('Small Barcode — 40 × 20 mm'),
        'Small Barcode — 40 × 30 mm': _('Small Barcode — 40 × 30 mm'),
        'Barcode — 50 × 25 mm': _('Barcode — 50 × 25 mm'),
        'Barcode — 50 × 30 mm': _('Barcode — 50 × 30 mm'),
        'Barcode — 60 × 30 mm': _('Barcode — 60 × 30 mm'),
        'Large Barcode — 70 × 40 mm': _('Large Barcode — 70 × 40 mm'),
        'Large Label — 80 × 50 mm': _('Large Label — 80 × 50 mm'),
        'Custom — Weka vipimo': _('Custom — Weka vipimo'),
        'Label ni pana kuliko roll.': _('Label ni pana kuliko roll.'),
        'Label ni pana kuliko roll': _('Label ni pana kuliko roll'),
        'Image imeshindikana': _('Image imeshindikana'),
        'POS-5820 TSPL bridge inaunga mkono label hadi 50 mm pekee.': _('POS-5820 TSPL bridge inaunga mkono label hadi 50 mm pekee.'),
        'Weka token iliyoonyeshwa na local print bridge.': _('Weka token iliyoonyeshwa na local print bridge.'),
        'Local print bridge haikupatikana.': _('Local print bridge haikupatikana.'),
        'Label moja imetumwa kwa POS-5820.': _('Label moja imetumwa kwa POS-5820.'),
        'Direct print imeshindikana. Hakuna print iliyotumwa.': _('Direct print imeshindikana. Hakuna print iliyotumwa.'),
        'POS-5820 clones zinaweza kutumia TSPL au ESC/POS. Direct Print hufanya kazi kwa printer yenye TSPL pekee na local print bridge inayoendesha kwenye kompyuta iliyounganishwa na printer. USB/Bluetooth hupitia print queue ya mfumo; browser haiunganishi Bluetooth Classic moja kwa moja. Hakikisha lebo/manual ya kifaa inasema TSPL kabla ya kutuma.': _('POS-5820 clones zinaweza kutumia TSPL au ESC/POS. Direct Print hufanya kazi kwa printer yenye TSPL pekee na local print bridge inayoendesha kwenye kompyuta iliyounganishwa na printer. USB/Bluetooth hupitia print queue ya mfumo; browser haiunganishi Bluetooth Classic moja kwa moja. Hakikisha lebo/manual ya kifaa inasema TSPL kabla ya kutuma.'),
    }
    for studio_source, studio_translation in studio_i18n.items():
        html = html.replace(studio_source, str(studio_translation))
    replacements = {
        '__TRADECORE_USER_ID__': str(request.user.pk),
        '__PRODUCT_NAME_TITLE__': str(bidhaa.jina_la_bidhaa).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('"','&quot;'),
        '__PRODUCT_NAME_HELP__': safe_name,
        '__CATEGORY_HELP__': (" · " + category_name) if category_name else "",
        '__PRODUCT_NAME_JSON__': json.dumps(str(bidhaa.jina_la_bidhaa), ensure_ascii=False),
        '__BARCODE_VALUE_JSON__': json.dumps(barcode_value, ensure_ascii=False),
        '__BARCODE_SVG_JSON__': json.dumps(barcode_svg, ensure_ascii=False),
        '__PRINT_QUALITY_NOTE__': escape(print_quality_note),
        '__PRINT_QUALITY_NOTE_JSON__': json.dumps(print_quality_note, ensure_ascii=False),
        '__ROLL_WIDTH_DEFAULT_MM__': '58',
        '__LABEL_WIDTH_DEFAULT_MM__': '50',
        '__LABEL_HEIGHT_DEFAULT_MM__': '30',
        '__TC_STUDIO_PRINT_TITLE__': escape(str(_('Choose print option'))),
        '__TC_STUDIO_PRINT_DESCRIPTION__': escape(str(_('Choose an output for this single-label design.'))),
        '__TC_STUDIO_CLOSE__': escape(str(_('Close'))),
        '__TC_STUDIO_BROWSER_PRINT__': escape(str(_('Browser print dialog'))),
        '__TC_STUDIO_DOWNLOAD_PDF__': escape(str(_('Download PDF'))),
        '__TC_STUDIO_DOWNLOAD_PNG__': escape(str(_('Download PNG'))),
        '__TC_STUDIO_DOWNLOAD_JPG__': escape(str(_('Download JPG'))),
        '__TC_STUDIO_DOWNLOAD_SVG__': escape(str(_('Download SVG'))),
        '__TC_STUDIO_DIRECT_TSPL__': escape(str(_('Direct TSPL print'))),
        '__TC_STUDIO_CANCEL__': escape(str(_('Cancel'))),
    }
    for key, value in replacements.items():
        html = html.replace(key, value)

    # The Inventory Barcode popup can request a direct print action. Normal View
    # navigation remains a preview-only Print Studio page.
    if request.GET.get("autoprint") == "1":
        auto_print_script = (
            '<script>(function(){function runPrint(){window.setTimeout(function(){window.print();},350);}'
            'if(document.readyState === "complete"){runPrint();}'
            'else{window.addEventListener("load",runPrint,{once:true});}})();</script>'
        )
        html = html.replace("</body>", auto_print_script + "</body>", 1)

    return HttpResponse(html)


def _product_workbook_sha256(rows):
    """Hash workbook cell values so saving/copying the same sheet still counts as a duplicate."""
    normalized_rows = []
    for row in rows:
        values = list(row)
        while values and values[-1] is None:
            values.pop()
        if not values or all(value is None or (isinstance(value, str) and not value.strip()) for value in values):
            continue
        normalized_rows.append([
            value.strip() if isinstance(value, str) else value.isoformat() if hasattr(value, "isoformat") else value
            for value in values
        ])
    content = json.dumps(normalized_rows, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@login_required(login_url="login")
def import_products(request):
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied
    if request.method != "POST":
        return redirect("stoo_bidhaa")
    upload = request.FILES.get("excel_file")
    if not upload:
        messages.error(request, _("Chagua Excel file kwanza."))
        return redirect("stoo_bidhaa")

    import_committed = False
    created = 0
    wb = None
    try:
        duka = get_store_profile(request, create=True)
        if not duka:
            raise ProductImportValidationError("store_unavailable")
        # Use worksheet contents rather than ZIP bytes: Excel may rewrite workbook
        # metadata when the same sheet is saved again without changing its products.
        upload.seek(0)
        wb = load_workbook(upload, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            raise ProductImportValidationError("empty_workbook")
        file_sha256 = _product_workbook_sha256(rows)
        queue = []
        duplicate_upload = False

        headers = [str(v or "").strip().lower() for v in rows[0]]
        aliases = {
            "name": ["name", "product_name", "product name", "jina_la_bidhaa", "jina la bidhaa", "jina", "product", "bidhaa", "item", "item name"],
            "barcode": ["barcode", "factory barcode", "barcode ya kiwandani", "ean", "code"],
            "category": ["kategoria", "category", "aina"],
            "buying": ["bei_ya_kununulia", "buying price", "cost", "bei ya kununua", "bei"],
            "selling": ["bei_ya_kuuzia", "selling price", "price", "bei ya kuuza", "retail"],
            "qty": ["idadi", "qty", "quantity", "stock", "pcs", "mzigo", "kiasi"],
            "notes": ["maelekezo_maalum", "maelezo", "description", "notes"],
        }
        idx = {k: next((headers.index(n) for n in names if n in headers), None) for k, names in aliases.items()}

        # Retain the existing first-column fallback for older spreadsheets.
        if idx["name"] is None:
            idx["name"] = 0
        if idx["qty"] is None:
            idx["qty"] = 1

        incoming_products = []
        for row in rows[1:]:
            get = lambda key: row[idx[key]] if idx.get(key) is not None and idx[key] < len(row) else None
            name = str(get("name") or "").strip()
            if name:
                incoming_products.append((name, str(get("barcode") or "").strip()))
        if not incoming_products:
            raise ProductImportValidationError("no_product_names")

        # Save the fingerprint and imported rows in one transaction. The unique
        # constraint also prevents two concurrent requests importing the same file.
        with transaction.atomic():
            try:
                with transaction.atomic():
                    import_receipt = ProductImportReceipt.objects.create(
                        duka=duka,
                        sha256=file_sha256,
                        original_filename=(upload.name or "")[:255],
                        imported_by=request.user,
                    )
            except IntegrityError:
                if ProductImportReceipt.objects.filter(duka=duka, sha256=file_sha256).exists():
                    duplicate_upload = True
                else:
                    raise

            if not duplicate_upload:
                # This also protects imports made before file fingerprints were introduced.
                if incoming_products and all(
                    Bidhaa.objects.filter(duka=duka, barcode=barcode).exists()
                    if barcode else Bidhaa.objects.filter(duka=duka, jina_la_bidhaa__iexact=name).exists()
                    for name, barcode in incoming_products
                ):
                    duplicate_upload = True

                if not duplicate_upload:
                    business_type = getattr(duka, "business_type", "GENERAL") or "GENERAL"
                    ensure_business_categories(business_type)

                    for row in rows[1:]:
                        get = lambda key: row[idx[key]] if idx.get(key) is not None and idx[key] < len(row) else None
                        name = str(get("name") or "").strip()
                        if not name:
                            continue

                        factory = str(get("barcode") or "").strip()
                        if factory and Bidhaa.objects.filter(duka=duka, barcode=factory).exists():
                            continue
                        if not factory and Bidhaa.objects.filter(duka=duka, jina_la_bidhaa__iexact=name).exists():
                            continue
                        code = factory or generate_internal_barcode()

                        raw_category = str(get("category") or "").strip()
                        cat = None
                        if raw_category:
                            cat, _unused = Kategoria.objects.get_or_create(
                                jina=raw_category,
                                business_type=business_type,
                                defaults={"is_custom": True},
                            )

                        buying_raw = get("buying")
                        selling_raw = get("selling")
                        qty_raw = get("qty")
                        notes_raw = get("notes")

                        buying_missing = idx["buying"] is None or buying_raw in (None, "")
                        selling_missing = idx["selling"] is None or selling_raw in (None, "")
                        stock_missing = idx["qty"] is None or qty_raw in (None, "")
                        category_missing = idx["category"] is None or raw_category == ""

                        buying_value = Decimal("0.00")
                        selling_value = Decimal("0.00")
                        qty_value = 0
                        if not buying_missing:
                            buying_value = parse_decimal(buying_raw, None)
                            if buying_value is None or buying_value < 0:
                                buying_missing = True
                                buying_value = Decimal("0.00")
                        if not selling_missing:
                            selling_value = parse_decimal(selling_raw, None)
                            if selling_value is None or selling_value < 0:
                                selling_missing = True
                                selling_value = Decimal("0.00")
                        if not stock_missing:
                            try:
                                qty_value = int(qty_raw)
                                if qty_value < 0:
                                    raise ValueError
                            except (TypeError, ValueError):
                                stock_missing = True
                                qty_value = 0

                        location_mode = bool(getattr(duka, "inventory_location_mode", False))
                        bidhaa = Bidhaa.objects.create(
                            duka=duka,
                            jina_la_bidhaa=name,
                            barcode=code,
                            kategoria=cat,
                            bei_ya_kununulia=buying_value,
                            bei_ya_kuuzia=selling_value,
                            idadi_stoo=0 if location_mode else qty_value,
                            maelekezo_maalum=str(notes_raw or "").strip() or None,
                        )
                        if location_mode and qty_value > 0:
                            store_location, _unused = ensure_inventory_locations(duka)
                            add_stock(
                                duka=duka, bidhaa=bidhaa, location=store_location, quantity=qty_value,
                                actor=request.user, reference=f"IMPORT-{bidhaa.id}",
                                reason="Opening stock kupitia Import Excel", movement_type="OPENING",
                            )
                        created += 1

                        missing_fields = []
                        if category_missing:
                            missing_fields.append("category")
                        if buying_missing:
                            missing_fields.append("buying")
                        if selling_missing:
                            missing_fields.append("selling")
                        if stock_missing:
                            missing_fields.append("stock")
                        if missing_fields:
                            queue.append({"id": bidhaa.id, "fields": missing_fields})

                import_receipt.products_created = created
                import_receipt.save(update_fields=["products_created"])

        import_committed = True
        wb.close()

        if duplicate_upload:
            messages.error(request, _("Faili hili au bidhaa zake tayari zipo kwenye biashara hii. Hakuna bidhaa zilizoongezwa tena."))
        else:
            try:
                _save_import_queue(request, queue)
            except Exception:
                logger.exception("Products were imported but the completion queue could not be saved")
                messages.warning(
                    request,
                    _("Bidhaa %(created)s zimesajiliwa, lakini hatua ya mwisho haikukamilika. Sasisha ukurasa wa stoo; usiingize faili hili tena.") % {"created": str(created)},
                )
            else:
                messages.success(request, _('Excel imeingizwa: bidhaa %(created)s zimesajiliwa.') % {'created': str(created)})
    except InvalidFileException:
        logger.info("Product import rejected: unsupported or invalid workbook (%s)", upload.name)
        messages.error(request, _("Faili la Excel halijasomeka. Tumia faili halali la XLSX au XLSM, na uhakikishe halijaharibika."))
    except BadZipFile:
        logger.info("Product import rejected: workbook archive is damaged (%s)", upload.name)
        messages.error(request, _("Faili la Excel halijasomeka. Tumia faili halali la XLSX au XLSM, na uhakikishe halijaharibika."))
    except ProductImportValidationError as exc:
        if str(exc) == "no_product_names":
            messages.error(request, _("Hakuna majina ya bidhaa yaliyopatikana. Hakikisha kuna safu ya Name au Product Name yenye bidhaa."))
        elif str(exc) == "empty_workbook":
            messages.error(request, _("Faili la Excel halina bidhaa za kuingiza."))
        else:
            logger.exception("Product import stopped before saving products")
            messages.error(request, _("Uingizaji haujakamilika kwa sababu biashara haikupatikana. Sasisha ukurasa na ujaribu tena."))
    except Exception:
        logger.exception("Product import failed")
        if import_committed:
            messages.warning(
                request,
                _("Bidhaa %(created)s tayari zimesajiliwa. Hatua ya mwisho ya uingizaji imekwama; sasisha stoo na usitume faili hili tena.") % {"created": str(created)},
            )
        else:
            messages.error(
                request,
                _("Uingizaji umeshindikana kabla ya bidhaa kuhifadhiwa. Hakikisha faili ni XLSX/XLSM na safu zake zina majina yanayotambulika; ikiwa kosa litaendelea, tuma muda wa kosa kwa msimamizi."),
            )
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                logger.exception("Could not close the product import workbook")
    return redirect("stoo_bidhaa")


@login_required(login_url="login")
def import_stock_to_location(request):
    """Import a shipment into an existing Stock Location without creating a second product master.

    Existing products are matched by barcode first, then exact name. New products are created
    with an internal barcode when the spreadsheet does not provide one. The selected destination
    is Store by default, but Duka/POS is explicitly supported for direct-to-shop receiving.
    """
    denied = require_roles(request, 'admin', 'stoo')
    if denied:
        return denied
    ajax = _is_ajax(request)
    if request.method != "POST":
        return JsonResponse({"ok": False, "message": _("POST only.")}, status=405) if ajax else redirect("stoo_bidhaa")
    upload = request.FILES.get("excel_file")
    if not upload:
        messages.error(request, _("Chagua Excel file kwanza."))
        return redirect("stoo_bidhaa")

    try:
        duka = get_store_profile(request)
        store, shop = ensure_inventory_locations(duka)
        if not duka or not store or not shop:
            raise ValueError("Inventory locations hazijapatikana.")
        destination_key = (request.POST.get("destination") or "store").strip().lower()
        destination = shop if destination_key in {"shop", "duka", "pos"} else store
        supplier = (request.POST.get("supplier") or "").strip()
        reference = (request.POST.get("reference") or "").strip() or f"GRN-{timezone.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6].upper()}"
        notes = (request.POST.get("notes") or "").strip()
        if not supplier:
            raise ValueError(_("Weka jina la supplier."))

        wb = load_workbook(upload, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            raise ValueError("Excel haina data.")
        headers = [str(v or "").strip().lower() for v in rows[0]]
        # SURGERY FIX: Tumelegeza masharti ili Excel isome bila kikwazo
        aliases = {
            "name": ["jina_la_bidhaa", "jina", "product", "product name", "bidhaa", "item", "description", "jina la bidhaa"],
            "barcode": ["barcode", "factory barcode", "barcode ya kiwandani", "ean", "code"],
            "category": ["kategoria", "category", "aina"],
            "buying": ["bei_ya_kununulia", "buying price", "cost", "bei ya kununua", "bei"],
            "selling": ["bei_ya_kuuzia", "selling price", "price", "bei ya kuuza", "retail"],
            "qty": ["idadi", "qty", "quantity", "stock", "pcs", "mzigo", "kiasi"],
            "notes": ["maelekezo_maalum", "maelezo", "description", "notes"],
        }
        idx = {k: next((headers.index(n) for n in names if n in headers), None) for k, names in aliases.items()}
        
        # Kama hakuna headers, tunassumye Column A ni Majina na Column B ni Idadi (Fallback Mode)
        if idx["name"] is None:
            idx["name"] = 0
        if idx["qty"] is None:
            idx["qty"] = 1

        created = received = skipped = 0
        issues = []
        with transaction.atomic():
            # Tunaanzia kusoma row ya 2 (ikiwa tunaamini row 1 ilikuwa headers hata kama haikutambuliwa vizuri)
            for row_no, row in enumerate(rows[1:], start=2):
                get = lambda key: row[idx[key]] if idx.get(key) is not None and idx[key] < len(row) else None
                name = str(get("name") or "").strip()
                if not name:
                    continue
                try:
                    qty = int(get("qty") or 0)
                except (TypeError, ValueError):
                    qty = 0
                if qty <= 0:
                    skipped += 1
                    issues.append(f"Row {row_no}: quantity si sahihi.")
                    continue

                barcode = str(get("barcode") or "").strip()
                raw_buying = get("buying")
                raw_selling = get("selling")
                raw_category = str(get("category") or "").strip()
                raw_notes = str(get("notes") or "").strip() or None
                product = None
                if barcode:
                    product = Bidhaa.objects.filter(duka=duka, barcode=barcode).first()
                if product is None:
                    product = Bidhaa.objects.filter(duka=duka, jina_la_bidhaa__iexact=name).first()

                if product is None:
                    buying = parse_decimal(raw_buying, Decimal("0.00")) if raw_buying not in (None, "") else Decimal("0.00")
                    selling = parse_decimal(raw_selling, Decimal("0.00")) if raw_selling not in (None, "") else Decimal("0.00")
                    category = None
                    if raw_category:
                        category, _unused = Kategoria.objects.get_or_create(
                            jina=raw_category,
                            business_type=getattr(duka, "business_type", "GENERAL") or "GENERAL",
                            defaults={"is_custom": True},
                        )
                    # Location-aware stock is maintained exclusively through
                    # ProductStock/add_stock. Do not also mutate the legacy
                    # aggregate here or Store imports will be double-counted/stale.
                    product = Bidhaa.objects.create(
                        duka=duka,
                        jina_la_bidhaa=name,
                        barcode=barcode or generate_internal_barcode(),
                        kategoria=category,
                        bei_ya_kununulia=max(buying, Decimal("0.00")),
                        bei_ya_kuuzia=max(selling, Decimal("0.00")),
                        idadi_stoo=0,
                        maelekezo_maalum=raw_notes,
                    )
                    created += 1
                add_stock(
                    duka=duka, bidhaa=product, location=destination, quantity=qty, actor=request.user,
                    reference=reference, reason=("Import Mzigo → Duka" if destination.aina == "SHOP" else "Import Mzigo → Store"),
                    notes=notes, movement_type="STOCK_IN", supplier=supplier, source_ref=reference,
                )
                received += qty

        location_label = destination.jina
        message = f"Mzigo umeingizwa: {received} units → {location_label}. Bidhaa mpya: {created}."
        if skipped:
            message += f" Rows zilizorukwa: {skipped}."
        if issues:
            message += " " + " ".join(issues[:3])
        try:
            create_activity(request.user, f"Import Mzigo {reference} → {location_label} — {received} units", "stoo")
        except Exception:
            logger.exception("Stock import activity log failed for reference=%s", reference)
        messages.success(request, message)
        if ajax:
            return JsonResponse({"ok": True, "message": message, "destination": location_label, "reference": reference, "received": received, "created": created, "skipped": skipped, "issues": issues[:10]})
    except Exception as exc:
        logger.exception("Stock shipment import failed")
        message = f"Import Mzigo imeshindikana: {exc}"
        messages.error(request, message)
        if ajax:
            return JsonResponse({"ok": False, "message": message}, status=400)
    return redirect("stoo_bidhaa")


@login_required(login_url="login")
def tradecore_inventory_question(request):
    """Lightweight, data-backed TradeCore assistant for common inventory questions.

    It deliberately answers only from current database facts; unsupported questions receive
    example prompts instead of speculative answers.
    """
    denied = require_roles(request, 'admin', 'stoo', 'cashier')
    if denied:
        return denied
    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse({"ok": True, "answer": _("Uliza kuhusu stock, mauzo, transfers au variance.")})
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijaunganishwa na Duka.")}, status=400)
    store, shop = ensure_inventory_locations(duka)
    normalized = re.sub(r"\s+", " ", q.lower()).strip()

    # Find a specific product by barcode first, then by meaningful name tokens.
    product = None
    barcode_match = re.search(r"\b\d{6,}\b", q)
    if barcode_match:
        product = Bidhaa.objects.filter(barcode=barcode_match.group(0)).first()
    if product is None:
        stop = {"niko", "iko", "wapi", "zipi", "gani", "kwa", "nini", "hizi", "hivi", "stock", "mauzo", "bidhaa", "leo", "imepungua", "imebaki", "zimebaki", "zote", "transfer", "transfers", "to", "the"}
        tokens = [t for t in re.findall(r"[a-zA-Z0-9]+", normalized) if len(t) > 2 and t not in stop]
        qs = Bidhaa.objects.select_related("kategoria")
        if tokens:
            cond = Q()
            for token in tokens[:5]:
                cond |= Q(jina_la_bidhaa__icontains=token)
            product = qs.filter(cond).order_by("jina_la_bidhaa").first()

    if any(k in normalized for k in ["wapi", "iko wapi", "zimebaki", "imebaki", "stock ya"] ) and product:
        store_qty = current_quantity(product, store) if store else int(product.idadi_stoo or 0)
        shop_qty = current_quantity(product, shop) if shop else 0
        return JsonResponse({"ok": True, "intent": "stock", "answer": _('%(jina_la_bidhaa)s: Store %(store_qty)s pcs · Duka %(shop_qty)s pcs · Total %(value)s pcs.') % {'jina_la_bidhaa': str(product.jina_la_bidhaa), 'store_qty': str(store_qty), 'shop_qty': str(shop_qty), 'value': str(store_qty + shop_qty)}})

    if any(k in normalized for k in ["mauzo", "zimeuzwa", "sold"]) and product:
        now = timezone.localtime(timezone.now())
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        qty = Mauzo.objects.filter(duka=duka, bidhaa=product, tarehe_ya_mauzo__gte=start).aggregate(v=Sum("idadi"))["v"] or 0
        return JsonResponse({"ok": True, "intent": "sales", "answer": _('%(jina_la_bidhaa)s: zimeuzwa %(value)s pcs leo.') % {'jina_la_bidhaa': str(product.jina_la_bidhaa), 'value': str(int(qty))}})

    if any(k in normalized for k in ["transfer", "hamisho", "zimehamishwa"]):
        now = timezone.localtime(timezone.now())
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        transfers = StockTransfer.objects.filter(duka=duka, created_at__gte=start).select_related("source_location", "destination_location", "performed_by")
        if not transfers.exists():
            return JsonResponse({"ok": True, "intent": "transfers", "answer": _("Hakuna transfer iliyorekodiwa leo.")})
        parts = []
        for t in transfers[:12]:
            sender = t.performed_by.get_full_name() or t.performed_by.username if t.performed_by else "Mfumo"
            parts.append(f"{t.reference}: {t.source_location.jina} → {t.destination_location.jina} · {sender} · {timezone.localtime(t.created_at):%H:%M}")
        return JsonResponse({"ok": True, "intent": "transfers", "answer": "Transfer za leo:\n" + "\n".join(parts)})

    if any(k in normalized for k in ["low stock", "karibu kuisha", "zimekaribia", "stock ndogo"]):
        low = []
        if store:
            for ps in ProductStock.objects.filter(location=store, quantity__lte=5).select_related("bidhaa").order_by("quantity", "bidhaa__jina_la_bidhaa")[:20]:
                low.append(f"{ps.bidhaa.jina_la_bidhaa}: {ps.quantity} pcs")
        return JsonResponse({"ok": True, "intent": "low_stock", "answer": "Low stock:\n" + ("\n".join(low) if low else "Hakuna bidhaa yenye stock ≤ 5 pcs Store.")})

    if any(k in normalized for k in ["variance", "tofauti", "hesabu haifanani", "haifanani"]):
        take = StockTake.objects.filter(duka=duka).order_by("-created_at").first()
        if not take:
            return JsonResponse({"ok": True, "intent": "variance", "answer": _("Bado hakuna Stock Take iliyorekodiwa.")})
        items = list(take.items.select_related("bidhaa").filter(variance__isnull=False).order_by("-id")[:20])
        details = [f"{i.bidhaa.jina_la_bidhaa}: system {i.system_quantity}, physical {i.physical_quantity}, variance {i.variance:+d}" for i in items if i.variance != 0]
        return JsonResponse({"ok": True, "intent": "variance", "answer": f"Stock Take {take.reference}:\n" + ("\n".join(details) if details else "Hakuna variance kwenye Stock Take hiyo." )})

    if product and any(k in normalized for k in ["history", "historia", "movement", "kilichotokea", "kwa nini", "imepungua"]):
        movements = StockMovement.objects.filter(duka=duka, bidhaa=product).select_related("actor", "from_location", "to_location").order_by("-created_at")[:10]
        lines = []
        for m in movements:
            actor = m.actor.get_full_name() or m.actor.username if m.actor else "Mfumo"
            local = timezone.localtime(m.created_at)
            if m.movement_type == "TRANSFER":
                lines.append(f"{local:%d %b %H:%M} · {m.from_location.jina if m.from_location else '-'} → {m.to_location.jina if m.to_location else '-'} · {m.quantity} · {actor}")
            else:
                lines.append(f"{local:%d %b %H:%M} · {dict(StockMovement.TYPE_CHOICES).get(m.movement_type, m.movement_type)} · {m.quantity} · {actor}")
        return JsonResponse({"ok": True, "intent": "history", "answer": f"Historia ya {product.jina_la_bidhaa}:\n" + ("\n".join(lines) if lines else "Hakuna movement iliyorekodiwa.")})

    return JsonResponse({
        "ok": True,
        "intent": "help",
        "answer": _("Ninaweza kujibu kutoka kwenye data ya TradeCore. Jaribu:\n• Pepsi iko wapi?\n• Ni Pepsi ngapi zimeuzwa leo?\n• Transfers za leo ni zipi?\n• Ni bidhaa gani zina stock ndogo?\n• Stock Take ina variance gani?\n• Nionyeshe historia ya Pepsi."),
    })


@login_required(login_url="login")
def stoo_bidhaa_view(request):
    return inventory_view(request)


# =========================================================
# 2. SEHEMU YA MAUZO (POS)
# =========================================================

@login_required(login_url="login")
@require_POST
def create_proforma(request):
    """Save a priced quotation from the POS cart without changing stock or sales."""
    denied = require_roles(request, "admin", "cashier")
    if denied:
        return denied
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)

    try:
        cart_data = json.loads(request.POST.get("cart_data") or "")
    except (TypeError, json.JSONDecodeError):
        return JsonResponse({"ok": False, "message": _("Taarifa za bidhaa si sahihi.")}, status=400)
    if not isinstance(cart_data, list) or not cart_data or len(cart_data) > 100:
        return JsonResponse({"ok": False, "message": _("Weka bidhaa 1 hadi 100 kwenye proforma.")}, status=400)

    customer = None
    customer_id = (request.POST.get("mteja_id") or "").strip()
    if customer_id:
        customer = Mteja.objects.filter(pk=customer_id, duka=duka).first()
        if not customer:
            return JsonResponse({"ok": False, "message": _("Mteja aliyechaguliwa hakupatikana.")}, status=400)

    try:
        grouped = {}
        for item in cart_data:
            if not isinstance(item, dict):
                raise ValueError
            product_id = int(item.get("id"))
            quantity = parse_positive_int(item.get("qty"))
            if product_id <= 0 or quantity <= 0:
                raise ValueError
            if item.get("pack_name"):
                raise ValueError
            grouped[product_id] = grouped.get(product_id, 0) + quantity
        products = list(
            Bidhaa.objects.filter(pk__in=grouped, duka=duka).order_by("pk")
        )
        if len(products) != len(grouped):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return JsonResponse({"ok": False, "message": _("Bidhaa au idadi kwenye proforma si sahihi.")}, status=400)

    discount_type = (request.POST.get("discount_type") or "TZS").strip().upper()
    markup_type = (request.POST.get("markup_type") or "TZS").strip().upper()
    if discount_type not in {"TZS", "PERCENT"}:
        discount_type = "TZS"
    if markup_type not in {"TZS", "PERCENT"}:
        markup_type = "TZS"
    discount_input = max(parse_decimal(request.POST.get("discount")), Decimal("0.00"))
    markup_input = max(parse_decimal(request.POST.get("markup")), Decimal("0.00"))

    priced_items = []
    subtotal = Decimal("0.00")
    for product in products:
        quantity = grouped[product.pk]
        _base_quantity, gross, unit_price = sale_units(product, quantity, "", duka)
        subtotal += gross
        priced_items.append((product, quantity, unit_price, gross))

    if discount_type == "PERCENT":
        discount_input = min(discount_input, Decimal("100.00"))
        discount_amount = subtotal * discount_input / Decimal("100")
    else:
        discount_input = min(discount_input, subtotal)
        discount_amount = discount_input
    after_discount = max(subtotal - discount_amount, Decimal("0.00"))
    if markup_type == "PERCENT":
        markup_input = min(markup_input, Decimal("100.00"))
        markup_amount = after_discount * markup_input / Decimal("100")
    else:
        markup_amount = markup_input
    proforma_total = max(after_discount + markup_amount, Decimal("0.00")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    subtotal = subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    discount_amount = discount_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    markup_amount = markup_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    try:
        with transaction.atomic():
            proforma = Proforma.objects.create(
                duka=duka,
                mteja=customer,
                created_by=request.user,
                number=make_proforma_number(),
                currency=(duka.currency or "TZS").strip() or "TZS",
                subtotal=subtotal,
                discount_type=discount_type,
                discount_input=discount_input,
                discount_amount=discount_amount,
                markup_type=markup_type,
                markup_input=markup_input,
                markup_amount=markup_amount,
                total=proforma_total,
                valid_until=timezone.localdate() + timedelta(days=7),
            )
            remaining = proforma_total
            line_rows = []
            for index, (product, quantity, unit_price, gross) in enumerate(priced_items):
                if index == len(priced_items) - 1:
                    line_total = remaining
                elif subtotal > 0:
                    line_total = (proforma_total * gross / sum(x[3] for x in priced_items)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    line_total = min(max(line_total, Decimal("0.00")), remaining)
                    remaining -= line_total
                else:
                    line_total = Decimal("0.00")
                line_rows.append(ProformaItem(
                    proforma=proforma,
                    bidhaa=product,
                    product_name=str(product.jina_la_bidhaa or "")[:200],
                    quantity=quantity,
                    unit_price=unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                    line_total=line_total,
                ))
            ProformaItem.objects.bulk_create(line_rows)
    except Exception:
        logger.exception("Failed creating POS proforma for user=%s", request.user.pk)
        return JsonResponse({"ok": False, "message": _("Proforma haikuweza kuhifadhiwa. Jaribu tena.")}, status=400)

    return JsonResponse({
        "ok": True,
        "number": proforma.number,
        "url": reverse("proforma_detail", args=[proforma.pk]),
        "share_url": _signed_proforma_share_url(proforma),
    }, status=201)

@login_required(login_url="login")
def mauzo_view(request):
    denied = require_roles(request, 'admin', 'cashier')
    if denied:
        return denied

    # Offline queue ownership is checked again on the server. The browser's
    # IndexedDB owner filter is useful UX, but it is not an authorization boundary:
    # a stale service-worker cookie must never submit User A's queued sale as User B.
    queue_owner = (request.headers.get("X-TradeCore-Queue-Owner") or "").strip()
    if request.method == "POST" and queue_owner:
        if not queue_owner.isdigit() or queue_owner != str(request.user.pk):
            return JsonResponse({
                "ok": False,
                "code": "queue_owner_mismatch",
                "message": _("Offline sale hii ni ya akaunti nyingine. Ingia kwa akaunti iliyoanzisha mauzo hayo kabla ya kusawazisha."),
                "duplicate": False,
            }, status=403)

    sale_duka = get_store_profile(request)
    if sale_duka is None:
        if request.method == "POST":
            response = post_response(False, "Biashara ya mtumiaji haijapatikana.", status=400)
            if response is not None:
                return response
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("mauzo")
    sale_store_location = None
    sale_shop_location = None
    if sale_duka and getattr(sale_duka, "inventory_location_mode", True):
        sale_store_location, sale_shop_location = ensure_inventory_locations(sale_duka)

    ajax_post = (
        request.method == "POST"
        and request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )

    def post_response(ok, message, *, receipt_url=None, status=200, duplicate=False):
        if ajax_post:
            payload = {"ok": bool(ok), "message": message, "duplicate": bool(duplicate)}
            if receipt_url:
                payload["receipt_url"] = receipt_url
            return JsonResponse(payload, status=status)
        return None

    # ------------------------------------------------------------------
    # AI PRODUCT IMAGE GENERATOR
    # Frontend calls this action asynchronously. It must be handled before
    # normal sale checkout so an image request can never fall through into
    # the cart_data validation branch (which previously caused POST /mauzo/
    # -> 400 on every POS visit).
    # ------------------------------------------------------------------
    if request.method == "POST" and request.POST.get("action") == "generate_product_ai_image":
        if not ajax_post:
            return JsonResponse({"ok": False, "message": _("AI image request requires AJAX.")}, status=400)

        api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
        if not api_key:
            return JsonResponse({
                "ok": False,
                "code": "ai_not_configured",
                "message": _("AI product images are not configured. Set OPENAI_API_KEY."),
            }, status=503)

        product_id = (request.POST.get("product_id") or "").strip()
        if not product_id.isdigit():
            return JsonResponse({"ok": False, "code": "invalid_product", "message": _("Invalid product.")}, status=400)

        bidhaa = get_object_or_404(
            Bidhaa.objects.select_related("kategoria", "duka"),
            pk=int(product_id),
            duka=sale_duka,
        )

        # Cache-first: never call the image provider again when the product
        # already has a real image. This is the key to preventing repeat
        # generation and repeat page movement on subsequent POS visits.
        if bidhaa.picha:
            try:
                return JsonResponse({
                    "ok": True,
                    "cached": True,
                    "product_id": bidhaa.id,
                    "image_url": bidhaa.picha.url,
                })
            except Exception:
                pass

        product_name = (bidhaa.jina_la_bidhaa or "Product").strip()
        category_name = (bidhaa.kategoria.jina if bidhaa.kategoria else "General retail").strip()
        business_type = (getattr(sale_duka, "business_type", "GENERAL") or "GENERAL").strip()
        prompt = (
            "Create a clean commercial product photograph for a retail catalog. "
            f"Product: {product_name}. Category: {category_name}. Business type: {business_type}. "
            "Show one clearly identifiable product only, centered, front three-quarter view, "
            "professional studio lighting, soft neutral light background, realistic materials and proportions, "
            "subtle natural shadow, premium e-commerce photography, no people, no extra objects, "
            "no invented text, no promotional badges, no captions, square composition. "
            "Preserve recognizable physical characteristics suggested by the product name and do not add accessories."
        )

        model_name = (os.environ.get("TRADECORE_AI_IMAGE_MODEL") or "gpt-image-2.5-flare").strip()
        endpoint = (os.environ.get("TRADECORE_AI_IMAGE_URL") or "https://api.openai.com/v1/images/generations").strip()

        try:
            global _ai_image_next_request_at
            with _ai_image_rate_lock:
                now_mono = time.monotonic()
                wait_for = max(0.0, _ai_image_next_request_at - now_mono)
                if wait_for:
                    time.sleep(wait_for)
                _ai_image_next_request_at = time.monotonic() + _AI_IMAGE_MIN_INTERVAL

            provider_response = requests.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model_name,
                    "prompt": prompt,
                    "size": "1024x1024",
                    "quality": "low",
                    "n": 1,
                    "output_format": "webp",
                    "background": "opaque",
                },
                timeout=90,
            )
        except requests.RequestException:
            logger.exception("AI product image provider request failed for product=%s", bidhaa.id)
            return JsonResponse({
                "ok": False,
                "code": "ai_provider_unreachable",
                "message": _("AI image service is temporarily unavailable."),
            }, status=503)

        if not provider_response.ok:
            provider_status = provider_response.status_code
            try:
                provider_data = provider_response.json()
            except Exception:
                provider_data = {}
            provider_error = (provider_data.get("error") or {}) if isinstance(provider_data, dict) else {}
            provider_code = str(provider_error.get("code") or "").strip().lower()
            provider_type = str(provider_error.get("type") or "").strip().lower()
            provider_message = str(provider_error.get("message") or "").strip()

            logger.error(
                "AI product image provider returned HTTP %s for product=%s code=%s type=%s message=%s",
                provider_status, bidhaa.id, provider_code, provider_type, provider_message[:500],
            )

            if provider_status == 429:
                quota_like = any(token in f"{provider_code} {provider_type} {provider_message}".lower()
                                 for token in ("insufficient_quota", "quota", "billing", "credit"))
                if quota_like:
                    return JsonResponse({
                        "ok": False,
                        "code": "ai_quota_exceeded",
                        "message": _("AI image quota/credits are unavailable. Add API credits and try again."),
                    }, status=503)
                retry_after = provider_response.headers.get("Retry-After")
                try:
                    retry_after_value = max(10, min(int(float(retry_after)), 300)) if retry_after else 60
                except (TypeError, ValueError):
                    retry_after_value = 60
                return JsonResponse({
                    "ok": False,
                    "code": "ai_rate_limited",
                    "message": _("AI image generation is temporarily rate-limited."),
                    "retry_after": retry_after_value,
                }, status=429)

            return JsonResponse({
                "ok": False,
                "code": "ai_provider_error",
                "message": _("AI image generation failed."),
            }, status=502)

        try:
            provider_data = provider_response.json()
            image_b64 = (provider_data.get("data") or [{}])[0].get("b64_json")
            if not image_b64:
                raise ValueError("Provider did not return b64_json.")
            image_bytes = base64.b64decode(image_b64, validate=True)
            if not image_bytes:
                raise ValueError("Generated image is empty.")
        except Exception:
            logger.exception("Invalid AI product image response for product=%s", bidhaa.id)
            return JsonResponse({
                "ok": False,
                "code": "ai_invalid_response",
                "message": _("AI image response could not be read."),
            }, status=502)

        try:
            bidhaa.picha.save(
                f"ai_product_{bidhaa.id}_{uuid.uuid4().hex[:10]}.webp",
                ContentFile(image_bytes),
                save=True,
            )
            return JsonResponse({
                "ok": True,
                "cached": False,
                "product_id": bidhaa.id,
                "image_url": bidhaa.picha.url,
            })
        except Exception:
            logger.exception("Failed saving AI product image for product=%s", bidhaa.id)
            return JsonResponse({
                "ok": False,
                "code": "ai_save_failed",
                "message": _("Generated image could not be saved."),
            }, status=500)

    # Lightweight live POS stock snapshot used after receiving a transfer.
    # The response is intentionally location-aware: Duka ProductStock is the
    # only source used by POS when inventory locations are enabled.
    if request.method == "GET" and request.GET.get("pos_stock_snapshot") == "1":
        products = []
        if sale_shop_location:
            stock_map = dict(
                ProductStock.objects
                .filter(location=sale_shop_location)
                .values_list("bidhaa_id", "quantity")
            )
            for pid, qty in stock_map.items():
                products.append({"id": pid, "stock": int(qty or 0)})
            return JsonResponse({
                "ok": True,
                "products": products,
                "reload_recommended": True,
                "location": sale_shop_location.jina,
            })
        for product in Bidhaa.objects.only("id", "idadi_stoo"):
            products.append({"id": product.id, "stock": int(product.idadi_stoo or 0)})
        return JsonResponse({"ok": True, "products": products, "reload_recommended": True, "location": "legacy"})

    if request.method == "POST":
        client_transaction_id = (
            request.POST.get("client_transaction_id") or ""
        ).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,80}", client_transaction_id):
            client_transaction_id = ""

        # Idempotency guard for online retries and offline sync retries. The
        # marker is stored in the existing ActivityLog inside the same DB
        # transaction as the sale, so a lost HTTP response cannot create a
        # duplicate sale when the client retries the same transaction.
        if client_transaction_id:
            marker = f"[PWA:{client_transaction_id}]"
            existing_activity = (
                ActivityLog.objects
                .filter(
                    mhusika=request.user,
                    aina="mauzo",
                    kitendo__contains=marker,
                )
                .order_by("-pk")
                .first()
            )
            if existing_activity:
                sale_match = re.search(
                    r"\[SALE_IDS:([0-9,]+)\]",
                    existing_activity.kitendo or "",
                )
                if sale_match:
                    sale_ids = [
                        int(value)
                        for value in sale_match.group(1).split(",")
                        if value.isdigit()
                    ]
                    if sale_ids:
                        receipt_url = reverse("receipt", args=[sale_ids[-1]])
                        response = post_response(
                            True,
                            "Muamala huu ulikwishahifadhiwa.",
                            receipt_url=receipt_url,
                            status=200,
                            duplicate=True,
                        )
                        if response is not None:
                            return response
                        return redirect("receipt", sale_id=sale_ids[-1])

        cart_data_json = request.POST.get(
            "cart_data"
        )
        proforma_id_text = (request.POST.get("proforma_id") or "").strip()

        mteja_id = request.POST.get(
            "mteja_id"
        )

        punguzo_val = parse_decimal(
            request.POST.get("punguzo")
        )

        ongezeko_val = parse_decimal(
            request.POST.get("ongezeko")
        )

        njia_ya_malipo = (
            request.POST.get("njia_ya_malipo")
            or "CASH"
        )

        aina_ya_punguzo = (
            request.POST.get("aina_ya_punguzo")
            or "TZS"
        )

        aina_ya_ongezeko = (
            request.POST.get("aina_ya_ongezeko")
            or "TZS"
        )

        if not cart_data_json:
            response = post_response(False, "Kikapu cha mauzo kiko tupu.", status=400)
            if response is not None:
                return response
            messages.error(request, _("Kikapu cha mauzo kiko tupu."))
            return redirect("mauzo")

        try:
            cart_data = json.loads(
                cart_data_json
            )
        except json.JSONDecodeError:
            response = post_response(False, "Taarifa za kikapu si sahihi.", status=400)
            if response is not None:
                return response
            messages.error(request, _("Taarifa za kikapu si sahihi."))
            return redirect("mauzo")

        if not isinstance(cart_data, list) or not cart_data:
            response = post_response(False, "Hakuna bidhaa kwenye kikapu.", status=400)
            if response is not None:
                return response
            messages.error(request, _("Hakuna bidhaa kwenye kikapu."))
            return redirect("mauzo")

        mteja_obj = None

        if mteja_id and str(mteja_id).strip():
            mteja_obj = (
                Mteja.objects
                .filter(pk=mteja_id)
                .first()
            )

            if not mteja_obj:
                response = post_response(False, "Mteja aliyechaguliwa hakupatikana.", status=400)
                if response is not None:
                    return response
                messages.error(request, _("Mteja aliyechaguliwa hakupatikana."))
                return redirect("mauzo")

        payment_kind = (request.POST.get("payment_kind") or "FULL").strip().upper()
        if payment_kind not in {"FULL", "PARTIAL", "CREDIT"}:
            response = post_response(False, _("Aina ya malipo si sahihi."), status=400)
            if response is not None:
                return response
            messages.error(request, _("Aina ya malipo si sahihi."))
            return redirect("mauzo")
        allowed_tenders = {"CASH", "MPESA", "TIGOPESA", "AIRTELMONEY", "BANK"}
        if payment_kind == "CREDIT":
            njia_ya_malipo = "CREDIT"
        elif njia_ya_malipo not in allowed_tenders:
            response = post_response(False, _("Njia ya malipo si sahihi."), status=400)
            if response is not None:
                return response
            messages.error(request, _("Njia ya malipo si sahihi."))
            return redirect("mauzo")
        tendered_amount = parse_decimal(request.POST.get("amount_paid"))
        if tendered_amount < 0:
            response = post_response(False, _("Kiasi kilicholipwa hakiwezi kuwa hasi."), status=400)
            if response is not None:
                return response
            messages.error(request, _("Kiasi kilicholipwa hakiwezi kuwa hasi."))
            return redirect("mauzo")
        if payment_kind in {"PARTIAL", "CREDIT"} and mteja_obj is None:
            response = post_response(False, _("Chagua mteja kabla ya kurekodi deni au malipo ya sehemu."), status=400)
            if response is not None:
                return response
            messages.error(request, _("Chagua mteja kabla ya kurekodi deni au malipo ya sehemu."))
            return redirect("mauzo")

        try:
            with transaction.atomic():

                created_sales = []
                source_proforma = None
                proforma_lines = {}
                if proforma_id_text:
                    if not proforma_id_text.isdigit():
                        raise ValueError(str(_("Proforma iliyochaguliwa si sahihi.")))
                    source_proforma = (
                        Proforma.objects.select_for_update()
                        .filter(pk=int(proforma_id_text), duka=sale_duka)
                        .prefetch_related("items")
                        .first()
                    )
                    if not source_proforma or source_proforma.status != "OPEN":
                        raise ValueError(str(_("Proforma hii haipo au imeshabadilishwa.")))
                    if source_proforma.valid_until and source_proforma.valid_until < timezone.localdate():
                        raise ValueError(str(_("Muda wa proforma umeisha. Tengeneza proforma mpya.")))
                    for proforma_line in source_proforma.items.all():
                        if not proforma_line.bidhaa_id:
                            raise ValueError(str(_("Bidhaa ya proforma haipo tena. Tengeneza proforma mpya.")))
                        proforma_lines[proforma_line.bidhaa_id] = proforma_line
                    submitted_quantities = {}
                    for raw_item in cart_data:
                        if not isinstance(raw_item, dict):
                            raise ValueError(str(_("Bidhaa au idadi ya proforma si sahihi.")))
                        raw_id = raw_item.get("id")
                        raw_qty = parse_positive_int(raw_item.get("qty"))
                        if not str(raw_id or "").isdigit() or raw_qty <= 0:
                            raise ValueError(str(_("Bidhaa au idadi ya proforma si sahihi.")))
                        product_id = int(raw_id)
                        submitted_quantities[product_id] = submitted_quantities.get(product_id, 0) + raw_qty
                    expected_quantities = {pid: line.quantity for pid, line in proforma_lines.items()}
                    if submitted_quantities != expected_quantities:
                        raise ValueError(str(_("Usibadilishe bidhaa au idadi ya proforma wakati wa kuibadilisha kuwa invoice. Tengeneza proforma mpya kwa marekebisho.")))
                    if source_proforma.mteja_id and (not mteja_obj or mteja_obj.pk != source_proforma.mteja_id):
                        raise ValueError(str(_("Chagua mteja yuleyule aliye kwenye proforma.")))
                    punguzo_val = source_proforma.discount_input
                    ongezeko_val = source_proforma.markup_input
                    aina_ya_punguzo = source_proforma.discount_type
                    aina_ya_ongezeko = source_proforma.markup_type

                invoice_number = make_invoice_number()

                # Read every product from the database first. Never trust the
                # client-side price for financial calculations.
                prepared_items = []
                for item in cart_data:
                    bidhaa_id = item.get("id")
                    quantity = sale_quantity(item.get("qty"), str(item.get("pack_name") or ""))
                    if not bidhaa_id or quantity <= 0:
                        raise ValueError(_("Kuna bidhaa yenye taarifa zisizo sahihi."))

                    bidhaa = (
                        Bidhaa.objects
                        .select_for_update()
                        .filter(pk=bidhaa_id)
                        .first()
                    )
                    if not bidhaa:
                        raise ValueError(_("Bidhaa fulani haipo tena kwenye database."))
                    base_quantity = quantity
                    if not proforma_lines:
                        base_quantity, _line_total, _base_price = sale_units(bidhaa, quantity, str(item.get("pack_name") or ""), sale_duka)
                    available = current_quantity(bidhaa, sale_shop_location) if sale_shop_location else int(bidhaa.idadi_stoo or 0)
                    if available < base_quantity:
                        raise ValueError(
                            f"Samahani, bidhaa '{bidhaa.jina_la_bidhaa}' "
                            f"imebaki {available} tu kwenye Duka!"
                        )

                    proforma_line = proforma_lines.get(bidhaa.pk)
                    pack_name = str(item.get("pack_name") or "")
                    if proforma_line:
                        if pack_name:
                            raise ValueError(_("Tumia vipimo vya proforma wakati wa malipo."))
                        unit_price = proforma_line.unit_price
                        gross_line = unit_price * quantity
                    else:
                        quantity, gross_line, unit_price = sale_units(bidhaa, quantity, pack_name, sale_duka)
                    prepared_items.append((bidhaa, quantity, gross_line, unit_price))

                order_subtotal = sum(
                    (gross for _product, _quantity, gross, _unit_price in prepared_items),
                    Decimal("0.00"),
                )

                normalized_discount_input = max(punguzo_val, Decimal("0.00"))
                if aina_ya_punguzo == "PERCENT":
                    normalized_discount_input = min(normalized_discount_input, Decimal("100"))
                    order_discount = order_subtotal * normalized_discount_input / Decimal("100")
                else:
                    normalized_discount_input = min(normalized_discount_input, order_subtotal)
                    order_discount = normalized_discount_input

                after_discount = max(
                    order_subtotal - order_discount,
                    Decimal("0.00"),
                )

                normalized_markup_input = max(ongezeko_val, Decimal("0.00"))
                if aina_ya_ongezeko == "PERCENT":
                    normalized_markup_input = min(normalized_markup_input, Decimal("100"))
                    order_markup = after_discount * normalized_markup_input / Decimal("100")
                else:
                    order_markup = normalized_markup_input

                order_total = max(
                    after_discount + order_markup,
                    Decimal("0.00"),
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if source_proforma:
                    order_total = source_proforma.total

                if payment_kind == "FULL":
                    invoice_paid = order_total
                elif payment_kind == "PARTIAL":
                    invoice_paid = tendered_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    if invoice_paid <= 0 or invoice_paid >= order_total:
                        raise ValueError(str(_("Malipo ya sehemu lazima yawe zaidi ya sifuri na chini ya jumla ya invoice.")))
                else:
                    invoice_paid = Decimal("0.00")

                # Allocate the real net invoice total proportionally across
                # lines so stored line totals sum exactly to JUMLA KUU.
                allocated_totals = []
                remaining = order_total
                for index, (_product, _quantity, gross_line, _unit_price) in enumerate(prepared_items):
                    if index == len(prepared_items) - 1:
                        line_total = remaining
                    elif order_subtotal > 0:
                        line_total = (
                            order_total * gross_line / order_subtotal
                        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        line_total = min(max(line_total, Decimal("0.00")), remaining)
                        remaining -= line_total
                    else:
                        line_total = Decimal("0.00")
                    allocated_totals.append(line_total)

                for index, ((bidhaa, quantity, _gross_line, unit_price), line_total) in enumerate(
                    zip(prepared_items, allocated_totals)
                ):
                    # Save the line with zero adjustments first. The model's
                    # create-time save then records the correct selling price
                    # and reduces stock safely.
                    retail_profile = getattr(bidhaa, "retail_profile", None)
                    warranty_months = (retail_profile.warranty_months if retail_profile and enabled(sale_duka, "warranty") else 0)
                    sale = Mauzo(
                        retail_gross=_gross_line,
                        retail_warranty_months=warranty_months,
                        bidhaa=bidhaa,
                        mteja=mteja_obj,
                        muuzaji=request.user,
                        duka=sale_duka,
                        stock_location=sale_shop_location,
                        idadi=quantity,
                        namba_ya_invoice=invoice_number,
                        njia_ya_malipo=njia_ya_malipo,
                        aina_ya_punguzo=aina_ya_punguzo,
                        punguzo=Decimal("0.00"),
                        aina_ya_ongezeko=aina_ya_ongezeko,
                        ongezeko=Decimal("0.00"),
                    )
                    from .retail_tracking import consume_tracking
                    original_item = cart_data[index]
                    devices, batch_audits = consume_tracking(product=bidhaa, location=sale_shop_location,
                        quantity=quantity, codes=original_item.get("device_codes") or [], actor=request.user)
                    sale.save()
                    from .models import RetailAudit
                    for audit in RetailAudit.objects.filter(pk__in=batch_audits):
                        audit.details["sale"] = sale.pk
                        audit.save(update_fields=["details"])
                    for device in devices:
                        device.sale = sale
                        device.warranty_months = warranty_months
                        device.save(update_fields=["sale", "warranty_months"])

                    # Attach the order-level adjustment only to the first line
                    # as metadata, while persisting its allocated final line
                    # amount. Existing one-line adjustment fields remain intact.
                    if index == 0:
                        sale.punguzo = normalized_discount_input
                        sale.ongezeko = normalized_markup_input
                    else:
                        sale.punguzo = Decimal("0.00")
                        sale.ongezeko = Decimal("0.00")
                    sale.aina_ya_punguzo = aina_ya_punguzo
                    sale.aina_ya_ongezeko = aina_ya_ongezeko
                    sale.bei_ya_kuuzia_stoo = unit_price
                    sale.jumla_pesa_iliyopokelewa = line_total
                    sale.save(
                        update_fields=[
                            "aina_ya_punguzo",
                            "punguzo",
                            "aina_ya_ongezeko",
                            "ongezeko",
                            "bei_ya_kuuzia_stoo",
                            "jumla_pesa_iliyopokelewa",
                        ]
                    )
                    created_sales.append(sale)

                if mteja_obj is not None:
                    SalePayment.objects.create(
                        duka=sale_duka,
                        mteja=mteja_obj,
                        invoice_number=invoice_number,
                        amount=invoice_paid,
                        payment_method=(request.POST.get("njia_ya_malipo") or "CASH").strip().upper() if invoice_paid else "CREDIT",
                        kind="INITIAL",
                        recorded_by=request.user,
                        idempotency_key=f"sale:{request.user.pk}:{client_transaction_id}" if client_transaction_id else None,
                    )
                    invoice_due = max(order_total - invoice_paid, Decimal("0.00"))
                    if invoice_due:
                        Mteja.objects.filter(pk=mteja_obj.pk).update(
                            outstanding_balance=F("outstanding_balance") + invoice_due
                        )

                if source_proforma:
                    source_proforma.status = "CONVERTED"
                    source_proforma.converted_invoice_number = invoice_number
                    source_proforma.converted_at = timezone.now()
                    source_proforma.save(update_fields=["status", "converted_invoice_number", "converted_at"])

                sale_ids_text = ",".join(str(sale.id) for sale in created_sales)
                activity_message = (
                    f"Mauzo mapya yamekamilishwa "
                    f"({len(created_sales)} line)"
                )
                if client_transaction_id:
                    activity_message += (
                        f" [PWA:{client_transaction_id}]"
                        f" [SALE_IDS:{sale_ids_text}]"
                    )
                create_activity(
                    request.user,
                    activity_message,
                    "mauzo",
                )

                reviewers = (
                    User.objects
                    .filter(profile__duka=sale_duka, is_active=True)
                    .filter(
                        Q(is_superuser=True)
                        | Q(is_staff=True)
                    )
                    .exclude(
                        pk=request.user.pk
                    )
                    .distinct()
                )

                notifications = [
                    Notification(
                        recipient=user,
                        title="Mauzo Mapya",
                        message=(
                            f"{request.user.username} "
                            "amekamilisha mauzo mapya."
                        ),
                        notification_type="SALE",
                    )
                    for user in reviewers
                ]

                if notifications:
                    Notification.objects.bulk_create(
                        notifications
                    )

        except Exception as exc:
            logger.exception(
                "Sale creation failed for user=%s",
                request.user.username,
            )

            response = post_response(
                False,
                "Mauzo hayajakamilika. Tafadhali hakikisha taarifa za mauzo ni sahihi.",
                status=400,
            )
            if response is not None:
                return response

            messages.error(
                request,
                _("Mauzo hayajakamilika. Tafadhali hakikisha taarifa za mauzo ni sahihi."),
            )

            return redirect("mauzo")

        if not ajax_post:
            messages.success(
                request,
                (
                    _("Malipo yamekamilika, "
                    "risiti imeandaliwa na stoo imesasishwa!")
                ),
            )

        receipt_url = reverse("receipt", args=[created_sales[-1].id])
        response = post_response(
            True,
            "Malipo yamekamilika, risiti imeandaliwa na stoo imesasishwa!",
            receipt_url=receipt_url,
            status=201,
        )
        if response is not None:
            return response
        return redirect("receipt", sale_id=created_sales[-1].id)

    if sale_shop_location:
        available_ids = set(ProductStock.objects.filter(location=sale_shop_location, quantity__gt=0).values_list("bidhaa_id", flat=True))
        
        # SURGERY FIX: Tunavuta tu bidhaa ambazo zilishawahi kufika dukani na sasa hivi zimeisha (quantity <= 0)
        # Hii inazuia bidhaa za Store ambazo hazijawahi kuja dukani kutoonekana kabisa kwenye POS.
        sold_out_ids = set(ProductStock.objects.filter(location=sale_shop_location, quantity__lte=0).values_list("bidhaa_id", flat=True))
        
        bidhaa_zote = list(Bidhaa.objects.select_related("retail_profile").filter(id__in=available_ids).order_by("jina_la_bidhaa"))
        bidhaa_zilizokwisha = list(Bidhaa.objects.filter(id__in=sold_out_ids).order_by("jina_la_bidhaa"))
        
        for p in bidhaa_zote + bidhaa_zilizokwisha:
            p.pos_stock = current_quantity(p, sale_shop_location)
    else:
        bidhaa_zote = Bidhaa.objects.filter(idadi_stoo__gt=0).order_by("jina_la_bidhaa")
        bidhaa_zilizokwisha = Bidhaa.objects.filter(idadi_stoo__lte=0).order_by("jina_la_bidhaa")

    wateja_wote = (
        Mteja.objects
        .all()
        .order_by("-id")
    )

    mauzo_ya_nyuma = (
        Mauzo.objects
        .select_related(
            "bidhaa",
            "mteja",
            "muuzaji",
        )
        .order_by("-id")[:20]
    )

    proforma_bootstrap = None
    requested_proforma = (request.GET.get("proforma") or "").strip()
    if requested_proforma.isdigit():
        source = (
            Proforma.objects.filter(pk=int(requested_proforma), duka=sale_duka, status="OPEN")
            .prefetch_related("items")
            .first()
        )
        if source and (not source.valid_until or source.valid_until >= timezone.localdate()):
            bootstrap_items = []
            for row in source.items.all():
                if not row.bidhaa_id:
                    continue
                stock = current_quantity(row.bidhaa, sale_shop_location) if sale_shop_location else int(row.bidhaa.idadi_stoo or 0)
                bootstrap_items.append({
                    "id": str(row.bidhaa_id),
                    "name": row.product_name,
                    "price": str(row.unit_price),
                    "qty": row.quantity,
                    "maxStock": stock,
                })
            if bootstrap_items:
                proforma_bootstrap = {
                    "id": source.pk,
                    "number": source.number,
                    "items": bootstrap_items,
                    "mteja_id": source.mteja_id,
                    "discount": str(source.discount_input),
                    "discount_type": source.discount_type,
                    "markup": str(source.markup_input),
                    "markup_type": source.markup_type,
                }

    context = {
        "title": "Point of Sale (POS)",
        "pos_packs_enabled": enabled(sale_duka, "packs"),
        "pos_wholesale_enabled": enabled(sale_duka, "wholesale"),
        "pos_shift_enabled": enabled(sale_duka, "shift"),
        "pos_hold_enabled": enabled(sale_duka, "hold"),
        "pos_quick_products": [p for p in bidhaa_zote if enabled(sale_duka, "quick_keys") and
                               getattr(getattr(p, "retail_profile", None), "quick_key", False)],
        "bidhaa_zote": bidhaa_zote,
        "bidhaa_zilizokwisha": bidhaa_zilizokwisha,
        "wateja_wote": wateja_wote,
        "mauzo_ya_nyuma": mauzo_ya_nyuma,
        "kategoria_zote": categories_for_store(get_store_profile(request)),
        "pos_proforma_bootstrap": proforma_bootstrap,
    }

    return render(
        request,
        "mauzo.html",
        context,
    )


# =========================================================
# 3. RISITI / RECEIPTS
# =========================================================

def _proforma_context(proforma, *, is_shared=False):
    shop = proforma.duka
    customer = proforma.mteja
    customer_phone = (
        getattr(customer, "whatsapp_no", None)
        or getattr(customer, "namba_ya_simu", "")
        or ""
    )
    phone_digits = re.sub(r"\D", "", customer_phone)
    if phone_digits.startswith("0") and len(phone_digits) >= 10:
        phone_digits = "255" + phone_digits[1:]
    elif phone_digits.startswith("7") and len(phone_digits) >= 9:
        phone_digits = "255" + phone_digits
    share_token = signing.dumps(
        {"proforma_id": proforma.pk, "duka_id": proforma.duka_id},
        salt="tradecore.proforma.share.v1",
    )
    share_url = _tradecore_app_url(reverse("shared_proforma", args=[share_token]))
    pdf_url = (
        reverse("shared_proforma_pdf", args=[share_token])
        if is_shared
        else reverse("proforma_pdf", args=[proforma.pk])
    )
    lines = list(proforma.items.all())
    for line in lines:
        line.display_total = (line.unit_price * line.quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    store_name = (shop.jina_la_duka or "TradeCore").strip()
    message = "\n".join([
        store_name,
        f"PROFORMA: {proforma.number}",
        f"Mteja: {customer.majina_kamili if customer else 'Mteja wa Kawaida'}",
        f"Jumla: {proforma.currency} {proforma.total:,.0f}",
        f"Inatumika hadi: {proforma.valid_until:%d %b %Y}" if proforma.valid_until else "",
        f"Tazama proforma: {share_url}",
    ]).strip()
    return {
        "title": f"Proforma {proforma.number}",
        "proforma": proforma,
        "lines": lines,
        "pdf_url": pdf_url,
        "store_name": store_name,
        "store_address": shop.anwani_au_mahali or "",
        "store_phone": shop.simu or "",
        "store_email": shop.email or "",
        "store_tin": shop.tin or "",
        "store_tagline": shop.tagline or "",
        "customer": customer,
        "share_url": share_url,
        "share_phone": phone_digits,
        "share_message": message,
        "is_shared": is_shared,
        "can_convert": not is_shared and proforma.status == "OPEN" and (not proforma.valid_until or proforma.valid_until >= timezone.localdate()),
    }


@login_required(login_url="login")
def proforma_detail(request, proforma_id):
    denied = require_roles(request, "admin", "cashier")
    if denied:
        return denied
    duka = get_store_profile(request)
    proforma = get_object_or_404(
        Proforma.objects.select_related("duka", "mteja", "created_by").prefetch_related("items"),
        pk=proforma_id,
        duka=duka,
    )
    return render(request, "proforma.html", _proforma_context(proforma))


def shared_proforma(request, token):
    try:
        payload = signing.loads(token, salt="tradecore.proforma.share.v1", max_age=30 * 24 * 60 * 60)
    except (BadSignature, SignatureExpired):
        return HttpResponse(_("Kiungo cha proforma si sahihi au muda wake umeisha."), status=404)
    proforma = Proforma.all_objects.select_related("duka", "mteja").prefetch_related("items").filter(
        pk=payload.get("proforma_id"), duka_id=payload.get("duka_id")
    ).first()
    if not proforma:
        return HttpResponse(_("Proforma haipatikani."), status=404)
    return render(request, "proforma.html", _proforma_context(proforma, is_shared=True))



@login_required(login_url="login")
def proforma_pdf(request, proforma_id):
    denied = require_roles(request, "admin", "cashier")
    if denied:
        return denied
    duka = get_store_profile(request)
    proforma = get_object_or_404(
        Proforma.objects.select_related("duka", "mteja").prefetch_related("items"),
        pk=proforma_id,
        duka=duka,
    )
    return _proforma_pdf_response(
        request,
        proforma,
        print_size=request.GET.get("size"),
    )


def shared_proforma_pdf(request, token):
    try:
        payload = signing.loads(token, salt="tradecore.proforma.share.v1", max_age=30 * 24 * 60 * 60)
    except (BadSignature, SignatureExpired):
        return HttpResponse(_("Kiungo cha proforma si sahihi au muda wake umeisha."), status=404)
    proforma = Proforma.all_objects.select_related("duka", "mteja").prefetch_related("items").filter(
        pk=payload.get("proforma_id"), duka_id=payload.get("duka_id")
    ).first()
    if not proforma:
        return HttpResponse(_("Proforma haipatikani."), status=404)
    return _proforma_pdf_response(
        request,
        proforma,
        print_size=request.GET.get("size"),
    )


def _proforma_pdf_response(request, proforma, *, print_size=None):
    from reportlab.lib.colors import HexColor, white
    from reportlab.lib.pagesizes import A0, A1, A2, A3, A4
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm

    size_key = (print_size or "a4").strip().lower()
    page_sizes = {"a4": A4, "a3": A3, "a2": A2, "a1": A1, "a0": A0}
    if size_key not in page_sizes:
        size_key = "a4"

    page_width, page_height = page_sizes[size_key]
    scale = page_width / A4[0]
    margin = 14 * mm * scale
    content_width = page_width - 2 * margin
    right_x = page_width - margin
    body_font = 9 * scale
    small_font = 7.5 * scale
    label_font = 7 * scale
    line_leading = 5 * mm * scale
    proforma_lines = list(proforma.items.all())
    shop = proforma.duka
    customer = proforma.mteja
    issued = timezone.localtime(proforma.created_at).strftime("%d %b %Y")
    valid_until = proforma.valid_until.strftime("%d %b %Y") if proforma.valid_until else ""

    response = HttpResponse(content_type="application/pdf")
    disposition = "inline" if request.GET.get("inline", "1") == "1" else "attachment"
    response["Content-Disposition"] = (
        f'{disposition}; filename="{proforma.number}_{size_key.upper()}.pdf"'
    )
    pdf = canvas.Canvas(response, pagesize=(page_width, page_height), pageCompression=1)

    purple = HexColor("#4c1d95")
    ink = HexColor("#1f2937")
    muted = HexColor("#64748b")
    pale = HexColor("#f8fafc")
    rule = HexColor("#e2e8f0")
    light_purple = HexColor("#f5f0ff")
    y = page_height - margin

    def pdf_text(value):
        return str(value or "").encode("cp1252", "replace").decode("cp1252").strip()

    def wrap_text(value, font, font_size, max_width):
        words = pdf_text(value).split()
        if not words:
            return [""]
        wrapped = []
        current = ""
        for word in words:
            pieces = []
            piece = ""
            for char in word:
                if piece and stringWidth(piece + char, font, font_size) > max_width:
                    pieces.append(piece)
                    piece = char
                else:
                    piece += char
            if piece:
                pieces.append(piece)
            for part in pieces:
                candidate = (current + " " + part).strip()
                if current and stringWidth(candidate, font, font_size) > max_width:
                    wrapped.append(current)
                    current = part
                else:
                    current = candidate
        if current:
            wrapped.append(current)
        return wrapped or [""]

    def draw_lines(value, x, baseline, max_width, *, font="Helvetica", font_size=body_font, color=ink, align="left", leading=line_leading):
        pdf.setFont(font, font_size)
        pdf.setFillColor(color)
        lines = wrap_text(value, font, font_size, max_width)
        for index, text in enumerate(lines):
            current_y = baseline - index * leading
            if align == "right":
                pdf.drawRightString(x, current_y, text)
            elif align == "center":
                pdf.drawCentredString(x, current_y, text)
            else:
                pdf.drawString(x, current_y, text)
        return len(lines)

    def draw_rule(y_pos):
        pdf.setStrokeColor(rule)
        pdf.setLineWidth(0.7 * scale)
        pdf.line(margin, y_pos, right_x, y_pos)

    def draw_document_header(continued=False):
        nonlocal y
        if continued:
            draw_lines(
                f"PROFORMA / QUOTATION  ·  CONTINUED  ·  {proforma.number}",
                margin,
                y - 4 * mm * scale,
                content_width,
                font="Helvetica-Bold",
                font_size=10 * scale,
                color=purple,
                leading=5 * mm * scale,
            )
            y -= 14 * mm * scale
            draw_rule(y)
            y -= 6 * mm * scale
            return

        left_width = content_width * 0.59
        right_width = content_width - left_width
        draw_lines("TRADECORE", margin, y, left_width, font="Helvetica-Bold", font_size=8 * scale, color=purple, leading=4 * mm * scale)
        store_name = (shop.jina_la_duka or "TradeCore").strip()
        store_name_y = y - 6 * mm * scale
        draw_lines(store_name, margin, store_name_y, left_width, font="Helvetica-Bold", font_size=15 * scale, color=ink, leading=6.5 * mm * scale)
        store_cursor = store_name_y - 7 * mm * scale
        store_details = [
            shop.tagline or "",
            shop.anwani_au_mahali or "",
            f"Phone: {shop.simu}" if shop.simu else "",
            f"Email: {shop.email}" if shop.email else "",
            f"TIN: {shop.tin}" if shop.tin else "",
        ]
        for detail in (item for item in store_details if item):
            detail_count = draw_lines(detail, margin, store_cursor, left_width, font="Helvetica", font_size=small_font, color=muted, leading=4.2 * mm * scale)
            store_cursor -= detail_count * 4.2 * mm * scale

        title_y = y - 2 * mm * scale
        draw_lines("PROFORMA / QUOTATION", right_x, title_y, right_width, font="Helvetica-Bold", font_size=12 * scale, color=purple, align="right", leading=6 * mm * scale)
        draw_lines(proforma.number, right_x, title_y - 9 * mm * scale, right_width, font="Helvetica-Bold", font_size=11 * scale, color=ink, align="right", leading=5.5 * mm * scale)
        block_bottom = min(store_cursor, title_y - 17 * mm * scale)
        y = block_bottom - 6 * mm * scale
        draw_rule(y)
        y -= 7 * mm * scale

    def draw_customer_panel():
        nonlocal y
        gap = 10 * mm * scale
        padding = 5 * mm * scale
        col_width = (content_width - gap - 2 * padding) / 2
        left_x = margin + padding
        right_col_x = left_x + col_width + gap
        label_y = y - padding - 3 * mm * scale
        value_y = label_y - 7 * mm * scale
        customer_name = customer.majina_kamili if customer else "Walk-in customer"
        name_count = len(wrap_text(customer_name, "Helvetica-Bold", 10 * scale, col_width))
        left_bottom = value_y - max(1, name_count) * 5 * mm * scale
        if customer and customer.namba_ya_simu:
            phone_count = len(wrap_text(customer.namba_ya_simu, "Helvetica", small_font, col_width))
            left_bottom -= phone_count * 4.5 * mm * scale
        issued_count = len(wrap_text(f"Issued: {issued}", "Helvetica-Bold", 9 * scale, col_width))
        valid_count = len(wrap_text(f"Valid until: {valid_until}", "Helvetica", small_font, col_width)) if valid_until else 0
        right_bottom = value_y - max(1, issued_count) * 5 * mm * scale
        if valid_count:
            right_bottom -= valid_count * 4.5 * mm * scale
        panel_bottom = min(left_bottom, right_bottom) - padding
        panel_height = y - panel_bottom

        pdf.setFillColor(pale)
        pdf.roundRect(margin, panel_bottom, content_width, panel_height, 3 * mm * scale, fill=1, stroke=0)
        draw_lines("PREPARED FOR", left_x, label_y, col_width, font="Helvetica-Bold", font_size=label_font, color=muted, leading=4 * mm * scale)
        draw_lines(customer_name, left_x, value_y, col_width, font="Helvetica-Bold", font_size=10 * scale, color=ink, leading=5 * mm * scale)
        if customer and customer.namba_ya_simu:
            phone_y = value_y - name_count * 5 * mm * scale - 1 * mm * scale
            draw_lines(customer.namba_ya_simu, left_x, phone_y, col_width, font="Helvetica", font_size=small_font, color=muted, leading=4.5 * mm * scale)
        draw_lines("ISSUED / VALID UNTIL", right_col_x, label_y, col_width, font="Helvetica-Bold", font_size=label_font, color=muted, leading=4 * mm * scale)
        draw_lines(f"Issued: {issued}", right_col_x, value_y, col_width, font="Helvetica-Bold", font_size=9 * scale, color=ink, leading=5 * mm * scale)
        if valid_until:
            draw_lines(f"Valid until: {valid_until}", right_col_x, value_y - issued_count * 5 * mm * scale - 1 * mm * scale, col_width, font="Helvetica", font_size=small_font, color=muted, leading=4.5 * mm * scale)
        y = panel_bottom - 8 * mm * scale

    unit_width = content_width * 0.22
    qty_width = content_width * 0.12
    total_width = content_width * 0.22
    description_width = content_width - unit_width - qty_width - total_width

    def draw_table_header():
        nonlocal y
        header_height = 11 * mm * scale
        pdf.setFillColor(purple)
        pdf.roundRect(margin, y - header_height + 1.5 * mm * scale, content_width, header_height, 2 * mm * scale, fill=1, stroke=0)
        baseline = y - 6.5 * mm * scale
        draw_lines("ITEM DESCRIPTION", margin + 4 * mm * scale, baseline, description_width - 6 * mm * scale, font="Helvetica-Bold", font_size=7.5 * scale, color=white, leading=4 * mm * scale)
        draw_lines("UNIT PRICE", margin + description_width + unit_width - 3 * mm * scale, baseline, unit_width, font="Helvetica-Bold", font_size=7.5 * scale, color=white, align="right", leading=4 * mm * scale)
        draw_lines("QUANTITY", margin + description_width + unit_width + qty_width / 2, baseline, qty_width, font="Helvetica-Bold", font_size=7.5 * scale, color=white, align="center", leading=4 * mm * scale)
        draw_lines("TOTAL", right_x - 3 * mm * scale, baseline, total_width, font="Helvetica-Bold", font_size=7.5 * scale, color=white, align="right", leading=4 * mm * scale)
        y -= header_height + 1 * mm * scale

    def draw_document_footer():
        footer_x = margin
        center_x = footer_x + content_width / 2
        footer_y = 5 * mm * scale
        footer_height = 17 * mm * scale
        pdf.saveState()
        pdf.setFillColor(HexColor("#fcfbff"))
        pdf.roundRect(footer_x, footer_y, content_width, footer_height, 3 * mm * scale, fill=1, stroke=0)
        pdf.setFillColor(HexColor("#978ba3"))
        pdf.setFont("Helvetica", 6.5 * scale)
        pdf.drawCentredString(center_x, footer_y + 11.5 * mm * scale, "Powered by Meron Tech")
        pdf.setFillColor(HexColor("#aaa4b0"))
        pdf.setFont("Helvetica", 5.8 * scale)
        pdf.drawCentredString(center_x, footer_y + 7 * mm * scale, "© 2026 Meron Tech. All rights reserved.")
        pdf.setFillColor(HexColor("#b7b1bd"))
        pdf.setFont("Helvetica", 5.3 * scale)
        pdf.drawCentredString(center_x, footer_y + 2.8 * mm * scale, f"TRADECORE  ·  PROFORMA / QUOTATION  ·  {proforma.number}")
        pdf.restoreState()

    def start_new_page(*, include_table=True):
        nonlocal y
        draw_document_footer()
        pdf.showPage()
        y = page_height - margin
        draw_document_header(continued=True)
        if include_table:
            draw_table_header()

    draw_document_header()
    draw_customer_panel()
    draw_table_header()

    for row in proforma_lines:
        name_lines = wrap_text(row.product_name, "Helvetica-Bold", body_font, description_width - 6 * mm * scale)
        qty_text = f"{row.quantity:,}"
        unit_text = f"{proforma.currency} {row.unit_price:,.2f}"
        total_value = row.unit_price * row.quantity
        total_text = f"{proforma.currency} {total_value:,.2f}"
        qty_lines = wrap_text(qty_text, "Helvetica", body_font, qty_width - 2 * mm * scale)
        unit_lines = wrap_text(unit_text, "Helvetica", body_font, unit_width - 3 * mm * scale)
        total_lines = wrap_text(total_text, "Helvetica-Bold", body_font, total_width - 3 * mm * scale)
        line_count = max(len(name_lines), len(qty_lines), len(unit_lines), len(total_lines), 1)
        row_height = max(10 * mm * scale, line_count * line_leading + 5 * mm * scale)
        if y - row_height < margin + 48 * mm * scale:
            start_new_page(include_table=True)
        baseline = y - 3.5 * mm * scale
        draw_lines(row.product_name, margin + 4 * mm * scale, baseline, description_width - 6 * mm * scale, font="Helvetica-Bold", font_size=body_font, color=ink)
        draw_lines(unit_text, margin + description_width + unit_width - 3 * mm * scale, baseline, unit_width - 3 * mm * scale, font="Helvetica", font_size=body_font, color=ink, align="right")
        draw_lines(qty_text, margin + description_width + unit_width + qty_width / 2, baseline, qty_width - 2 * mm * scale, font="Helvetica", font_size=body_font, color=ink, align="center")
        draw_lines(total_text, right_x - 3 * mm * scale, baseline, total_width - 3 * mm * scale, font="Helvetica-Bold", font_size=body_font, color=ink, align="right")
        y -= row_height
        draw_rule(y)
        y -= 1.5 * mm * scale

    summary_rows = 2 + bool(proforma.discount_amount) + bool(proforma.markup_amount)
    summary_height = (summary_rows * 10 + 13) * mm * scale
    footer_safe_top = margin + 24 * mm * scale
    closing_height = 22 * mm * scale
    if y - summary_height - closing_height < footer_safe_top:
        start_new_page(include_table=False)
    y -= 4 * mm * scale
    summary_width = min(132 * mm * scale, content_width * 0.57)
    summary_left = right_x - summary_width

    def draw_total(label, value, *, strong=False, color=ink, prefix=""):
        nonlocal y
        row_height = (12 if strong else 9) * mm * scale
        baseline = y - (7 if strong else 5.5) * mm * scale
        amount = f"{prefix}{proforma.currency} {value:,.2f}"
        if strong:
            pdf.setFillColor(light_purple)
            pdf.roundRect(summary_left, y - row_height + 1 * mm * scale, summary_width, row_height, 2 * mm * scale, fill=1, stroke=0)
        draw_lines(label, summary_left + 4 * mm * scale, baseline, summary_width * 0.48, font="Helvetica-Bold" if strong else "Helvetica", font_size=(11 if strong else 8.5) * scale, color=purple if strong else muted, leading=5 * mm * scale)
        draw_lines(amount, right_x - 4 * mm * scale, baseline, summary_width * 0.47, font="Helvetica-Bold" if strong else "Helvetica", font_size=(11 if strong else 8.5) * scale, color=purple if strong else ink, align="right", leading=5 * mm * scale)
        y -= row_height

    draw_total("Subtotal", proforma.subtotal)
    if proforma.discount_amount:
        draw_total("Discount", proforma.discount_amount, prefix="− ")
    if proforma.markup_amount:
        draw_total("Markup", proforma.markup_amount, prefix="+ ")
    draw_total("TOTAL", proforma.total, strong=True)

    y -= 7 * mm * scale
    draw_rule(y)
    y -= 8 * mm * scale
    draw_lines("Thank you for your enquiry.", margin, y, content_width, font="Helvetica", font_size=small_font, color=muted, leading=4.5 * mm * scale)

    draw_document_footer()
    pdf.save()
    return response


def _receipt_template_context(sale, data, *, show_settings=False, is_shared=False):
    return {
        "title": f"Invoice {data['invoice']}",
        "sale": sale,
        "lines": data["lines"],
        "receipt_lines": data["receipt_lines"],
        "invoice": data["invoice"],
        "receipt_total": data["receipt_total"],
        "subtotal_total": data["subtotal_total"],
        "discount_input": data["discount_input"],
        "discount_type": data["discount_type"],
        "discount_amount": data["discount_amount"],
        "markup_input": data["markup_input"],
        "markup_type": data["markup_type"],
        "markup_amount": data["markup_amount"],
        "customer_phone": data["customer_phone"],
        "customer_location": data["customer_location"],
        "whatsapp_message": data["whatsapp_message"],
        "share_url": data["share_url"],
        "shop": data["duka"],
        "store_name": data["store_name"],
        "store_phone": data["store_phone"],
        "store_address": data["store_address"],
        "store_email": data["store_email"],
        "store_tin": data["store_tin"],
        "store_tagline": data["store_tagline"],
        "receipt_footer": data["receipt_footer"],
        "currency": data["currency"],
        "qr_data_uri": data["qr_data_uri"],
        "show_receipt_settings": show_settings,
        "is_shared_document": is_shared,
    }

def _receipt_snapshot(request, sale):
    """Build one authoritative receipt dataset from the stored sale lines."""
    invoice = sale.namba_ya_invoice or f"INV-{sale.id:06d}"
    lines = list(
        Mauzo.objects.select_related("bidhaa")
        .filter(duka_id=sale.duka_id, namba_ya_invoice=invoice)
        .order_by("id")
    ) or [sale]

    # IMPORTANT: receipt totals are recalculated from the gross product prices
    # and the order-level adjustment stored on the invoice's first line. This
    # prevents an adjustment from being applied once per line.
    subtotal_total = sum(
        (line.subtotal or Decimal("0.00"))
        for line in lines
    )

    adjustment_line = next(
        (
            line for line in lines
            if (line.punguzo or Decimal("0.00"))
            or (line.ongezeko or Decimal("0.00"))
        ),
        lines[0],
    )

    discount_input = max(
        adjustment_line.punguzo or Decimal("0.00"),
        Decimal("0.00"),
    )
    markup_input = max(
        adjustment_line.ongezeko or Decimal("0.00"),
        Decimal("0.00"),
    )
    discount_type = adjustment_line.aina_ya_punguzo or "TZS"
    markup_type = adjustment_line.aina_ya_ongezeko or "TZS"

    if discount_type == "PERCENT":
        discount_input = min(discount_input, Decimal("100"))
        discount_amount = subtotal_total * discount_input / Decimal("100")
    else:
        discount_amount = min(discount_input, subtotal_total)

    subtotal_after_discount = max(
        subtotal_total - discount_amount,
        Decimal("0.00"),
    )

    if markup_type == "PERCENT":
        markup_input = min(markup_input, Decimal("100"))
        markup_amount = subtotal_after_discount * markup_input / Decimal("100")
    else:
        markup_amount = markup_input

    receipt_total = max(
        subtotal_after_discount + markup_amount,
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Build line totals proportionally from the authoritative invoice total.
    # This also repairs historical receipts created while discount/markup was
    # incorrectly applied to only the first line.
    receipt_lines = []
    remaining = receipt_total
    if subtotal_total > 0:
        for index, line in enumerate(lines):
            gross_line = line.subtotal or Decimal("0.00")
            if index == len(lines) - 1:
                line_total = remaining
            else:
                line_total = (
                    receipt_total * gross_line / subtotal_total
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                line_total = min(max(line_total, Decimal("0.00")), remaining)
                remaining -= line_total
            receipt_lines.append({"line": line, "total": line_total})
    else:
        receipt_lines = [
            {"line": line, "total": Decimal("0.00")}
            for line in lines
        ]

    from .models import DeviceRecord
    device_rows = DeviceRecord.objects.filter(sale_id__in=[line.pk for line in lines])
    devices_by_sale = {}
    for device in device_rows:
        devices_by_sale.setdefault(device.sale_id, []).append(device)
    for row in receipt_lines:
        row["devices"] = devices_by_sale.get(row["line"].pk, [])

    duka = getattr(sale, "duka", None) or get_store_profile(request, create=True)
    customer = sale.mteja
    customer_name = (
        customer.majina_kamili
        if customer
        else "Walk-in Customer"
    )
    customer_phone = (
        getattr(customer, "whatsapp_no", None)
        or getattr(customer, "namba_ya_simu", "")
        or ""
    ).strip()

    location_parts = []
    if customer:
        eneo = (getattr(customer, "eneo", None) or "").strip()
        anwani = (getattr(customer, "anwani", None) or "").strip()
        if eneo:
            location_parts.append(eneo)
        if anwani and anwani.lower() != eneo.lower():
            location_parts.append(anwani)
    customer_location = " — ".join(location_parts)

    store_name = (
        getattr(duka, "jina_la_duka", None)
        or "TradeCore"
    ).strip()
    store_address = (
        getattr(duka, "anwani_au_mahali", None)
        or ""
    ).strip()
    store_phone = (getattr(duka, "simu", None) or "").strip()
    store_email = (getattr(duka, "email", None) or "").strip()
    store_tin = (getattr(duka, "tin", None) or "").strip()
    store_tagline = (getattr(duka, "tagline", None) or "").strip()
    receipt_footer = (
        getattr(duka, "receipt_footer", None)
        or "Asante kwa kufanya manunuzi nasi!"
    ).strip()
    currency = (getattr(duka, "currency", None) or "TZS").strip()

    def normalize_tz_phone(phone):
        digits = re.sub(r"\D", "", phone or "")
        if digits.startswith("0") and len(digits) >= 10:
            digits = "255" + digits[1:]
        elif digits.startswith("7") and len(digits) >= 9:
            digits = "255" + digits
        return digits

    phone_digits = normalize_tz_phone(customer_phone)
    items_text = [
        (
            f"{row['line'].bidhaa.jina_la_bidhaa} x{row['line'].idadi}"
            f" = {currency} {row['total']:,.0f}"
        )
        for row in receipt_lines
    ]

    whatsapp_lines = [
        store_name,
        "RISITI YA MAUZO",
        f"Invoice: {invoice}",
        f"Mteja: {customer_name}",
    ]
    if customer_location:
        whatsapp_lines.append(f"Mahali: {customer_location}")
    whatsapp_lines.extend(items_text)
    whatsapp_lines.append(
        f"Jumla ya bidhaa: {currency} {subtotal_total:,.0f}"
    )
    if discount_amount:
        label = (
            f"Punguzo ({discount_input:,.2f}%):"
            if discount_type == "PERCENT"
            else "Punguzo:"
        )
        whatsapp_lines.append(
            f"{label} - {currency} {discount_amount:,.0f}"
        )
    if markup_amount:
        label = (
            f"Ongezeko ({markup_input:,.2f}%):"
            if markup_type == "PERCENT"
            else "Ongezeko:"
        )
        whatsapp_lines.append(
            f"{label} + {currency} {markup_amount:,.0f}"
        )
    whatsapp_lines.extend([
        f"JUMLA KUU: {currency} {receipt_total:,.0f}",
        receipt_footer,
    ])
    whatsapp_message = "\n".join(whatsapp_lines)

    share_url = _signed_receipt_share_url(sale)
    whatsapp_lines.extend([f"Tazama invoice/risiti: {share_url}"])
    whatsapp_message = "\n".join(whatsapp_lines)
    receipt_url = share_url
    qr_payload = "\n".join([
        "TradeCore",
        store_name,
        f"Invoice: {invoice}",
        f"Mteja: {customer_name}",
        f"Jumla Kuu: {currency} {receipt_total:,.0f}",
        receipt_url,
    ])
    qr_png = BytesIO()
    qrcode.make(qr_payload).save(qr_png, format="PNG")
    qr_data_uri = (
        "data:image/png;base64,"
        + base64.b64encode(qr_png.getvalue()).decode("ascii")
    )

    return {
        "invoice": invoice,
        "lines": lines,
        "receipt_lines": receipt_lines,
        "subtotal_total": subtotal_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "receipt_total": receipt_total,
        "discount_input": discount_input,
        "discount_type": discount_type,
        "discount_amount": discount_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "markup_input": markup_input,
        "markup_type": markup_type,
        "markup_amount": markup_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "duka": duka,
        "customer": customer,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "customer_location": customer_location,
        "store_name": store_name,
        "store_address": store_address,
        "store_phone": store_phone,
        "store_email": store_email,
        "store_tin": store_tin,
        "store_tagline": store_tagline,
        "receipt_footer": receipt_footer,
        "currency": currency,
        "phone_digits": phone_digits,
        "whatsapp_message": whatsapp_message,
        "share_url": share_url,
        "qr_data_uri": qr_data_uri,
        "receipt_url": receipt_url,
    }


@login_required(login_url="login")
def receipt_view(request, sale_id):
    denied = require_roles(request, "admin", "cashier")
    if denied:
        return denied

    sale = get_object_or_404(
        Mauzo.objects.select_related(
            "mteja",
            "muuzaji",
            "bidhaa",
        ),
        pk=sale_id,
    )

    # Receipt business information is editable here and persists in Duka.
    # Only admins can change it; cashiers can still view/print/download receipts.
    if request.method == "POST" and request.POST.get("action") == "save_receipt_profile":
        admin_denied = require_roles(request, "admin")
        if admin_denied:
            return admin_denied

        duka = get_store_profile(request, create=True)
        duka.jina_la_duka = (
            request.POST.get("jina_la_duka") or ""
        ).strip() or None
        duka.anwani_au_mahali = (
            request.POST.get("anwani_au_mahali") or ""
        ).strip() or None
        duka.simu = (
            request.POST.get("simu") or ""
        ).strip() or None
        duka.email = (
            request.POST.get("email") or ""
        ).strip() or None
        duka.tin = (
            request.POST.get("tin") or ""
        ).strip() or None
        duka.tagline = (
            request.POST.get("tagline") or ""
        ).strip() or None
        duka.receipt_footer = (
            request.POST.get("receipt_footer")
            or "Asante kwa kufanya manunuzi nasi!"
        ).strip()

        logo = request.FILES.get("logo")
        if logo:
            duka.logo = logo

        duka.save()
        messages.success(
            request,
            _("Taarifa za risiti zimehifadhiwa kikamilifu."),
        )
        return redirect("receipt", sale_id=sale_id)

    data = _receipt_snapshot(request, sale)

    # Download uses the already-working /receipt/<id>/ URL with a query flag.
    # This avoids depending on a separate receipt_pdf URL pattern being present.
    if request.GET.get("download") == "pdf":
        return receipt_pdf(request, sale_id)

    return render(request, "receipt.html", _receipt_template_context(
        sale, data, show_settings=request.GET.get("settings") == "1"
    ))



def shared_receipt(request, token):
    """Public, time-limited receipt link used for customer document sharing."""
    try:
        payload = signing.loads(token, salt="tradecore.receipt.share.v1", max_age=30 * 24 * 60 * 60)
    except (BadSignature, SignatureExpired):
        return HttpResponse(_("Kiungo cha invoice si sahihi au muda wake umeisha."), status=404)
    sale = Mauzo.all_objects.select_related("mteja", "muuzaji", "bidhaa", "duka").filter(
        pk=payload.get("sale_id"), duka_id=payload.get("duka_id")
    ).first()
    if not sale:
        return HttpResponse(_("Invoice haipatikani."), status=404)
    data = _receipt_snapshot(request, sale)
    if request.GET.get("download") == "pdf":
        return _receipt_pdf_response(
            request, sale, data,
            print_size=request.GET.get("size"),
            custom_width=request.GET.get("width"),
        )
    return render(request, "receipt.html", _receipt_template_context(sale, data, is_shared=True))

@login_required(login_url="login")
def receipt_pdf(request, sale_id):
    denied = require_roles(request, "admin", "cashier")
    if denied:
        return denied

    sale = get_object_or_404(
        Mauzo.objects.select_related("mteja", "muuzaji", "bidhaa"),
        pk=sale_id,
    )
    data = _receipt_snapshot(request, sale)

    return _receipt_pdf_response(
        request,
        sale,
        data,
        print_size=request.GET.get("size"),
        custom_width=request.GET.get("width"),
    )


def _receipt_pdf_response(request, sale, data, *, print_size=None, custom_width=None):

    from reportlab.lib.colors import HexColor, black, white
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader

    # Use a continuous page whose width matches the selected roll. Width is
    # clamped so arbitrary query values cannot create pathological PDFs.
    size_key = (print_size or "80mm").strip().lower()
    if size_key == "58mm":
        width_mm = 58.0
    elif size_key == "custom":
        try:
            width_mm = min(112.0, max(48.0, float(custom_width)))
        except (TypeError, ValueError):
            width_mm = 80.0
    elif size_key == "a4":
        width_mm = 210.0
    else:
        size_key = "80mm"
        width_mm = 80.0
    is_a4 = size_key == "a4"
    page_width = width_mm * mm
    margin = (10.0 if is_a4 else min(4.5, max(2.3, width_mm * 0.055))) * mm
    center_x = page_width / 2
    right_x = page_width - margin
    content_width = right_x - margin
    amount_column_width = (35.0 if is_a4 else max(14.0, min(30.0, content_width / mm * 0.30))) * mm
    quantity_column_width = (14.0 if is_a4 else max(6.0, min(10.0, content_width / mm * 0.14))) * mm
    qty_x = right_x - amount_column_width - quantity_column_width / 2
    item_name_width = max(12 * mm, content_width - amount_column_width - quantity_column_width - 3 * mm)
    body_font = 8.4 if is_a4 else (7.0 if width_mm <= 60 else 7.6)
    small_font = 7.2 if is_a4 else (6.3 if width_mm <= 60 else 6.8)
    qr_size = (34.0 if is_a4 else min(28.0, max(18.0, width_mm * 0.30))) * mm
    estimated_height = (245 if is_a4 else 95) * mm + qr_size
    for row in data["receipt_lines"]:
        text = str(row["line"].bidhaa.jina_la_bidhaa or "")
        estimated_height += (max(1, (len(text) + (18 if width_mm <= 60 else 27)) // (19 if width_mm <= 60 else 28)) * 4.2 + 8) * mm
        estimated_height += len(row.get("devices", [])) * 18 * mm
    # Reserve room below the QR for both company identity lines. The previous
    # estimate was tight for wrapped item names and clipped these lines in
    # downloaded thermal PDFs even though the on-screen receipt showed them.
    page_height = max((297 if is_a4 else 150) * mm, estimated_height + 22 * mm)

    response = HttpResponse(content_type="application/pdf")
    disposition = "inline" if request.GET.get("inline") == "1" else "attachment"
    response["Content-Disposition"] = f'{disposition}; filename="{data["invoice"]}_{size_key}.pdf"'

    c = canvas.Canvas(
        response,
        pagesize=(page_width, page_height),
        pageCompression=1,
    )
    y = page_height - 7 * mm

    purple = HexColor("#4c1d95")
    gray = HexColor("#6b7280")
    light = HexColor("#e5e7eb")

    def wrap_text(value, font, size, max_width):
        words = str(value or "").encode("cp1252", "replace").decode("cp1252").split()
        if not words:
            return [""]
        result, current = [], ""
        for word in words:
            pieces, piece = [], ""
            for char in word:
                if piece and stringWidth(piece + char, font, size) > max_width:
                    pieces.append(piece)
                    piece = char
                else:
                    piece += char
            if piece:
                pieces.append(piece)
            for part in pieces:
                candidate = f"{current} {part}".strip()
                if current and stringWidth(candidate, font, size) > max_width:
                    result.append(current)
                    current = part
                else:
                    current = candidate
        if current:
            result.append(current)
        return result or [""]

    def draw_center(text, font="Helvetica", size=8, color=black, gap=3.5 * mm):
        nonlocal y
        c.setFont(font, size)
        c.setFillColor(color)
        for line in wrap_text(text, font, size, content_width):
            c.drawCentredString(center_x, y, line)
            y -= gap
        c.setFillColor(black)

    def draw_right(text, font="Helvetica", size=8, color=black, gap=4 * mm):
        nonlocal y
        c.setFont(font, size)
        c.setFillColor(color)
        for line in wrap_text(text, font, size, content_width):
            c.drawRightString(right_x, y, line)
            y -= gap
        c.setFillColor(black)

    def draw_left(text, font="Helvetica", size=8, color=black, gap=4 * mm):
        nonlocal y
        c.setFont(font, size)
        c.setFillColor(color)
        for line in wrap_text(text, font, size, content_width):
            c.drawString(margin, y, line)
            y -= gap
        c.setFillColor(black)

    # Optional logo from the configured Duka profile.
    logo = getattr(data["duka"], "logo", None)
    if logo:
        try:
            logo_buf = BytesIO(logo.read())
            logo.seek(0)
            c.drawImage(
                ImageReader(logo_buf),
                center_x - 8 * mm,
                y - 16 * mm,
                width=16 * mm,
                height=16 * mm,
                preserveAspectRatio=True,
                mask="auto",
            )
            y -= 18 * mm
        except Exception:
            pass

    header_font = 13 if is_a4 else (9 if width_mm <= 60 else 11)
    draw_center("TRADECORE", "Helvetica-Bold", header_font, purple, 4 * mm)
    draw_center(data["store_name"], "Helvetica-Bold", header_font, black, 4.5 * mm)
    if data["store_tagline"]:
        draw_center(data["store_tagline"], "Helvetica", small_font, gray, 3.5 * mm)
    if data["store_address"]:
        draw_center(data["store_address"], "Helvetica", small_font, gray, 3.5 * mm)
    if data["store_phone"]:
        draw_center(f"{_('Phone')}: {data['store_phone']}", "Helvetica", small_font, gray, 3.5 * mm)
    if data["store_email"]:
        draw_center(data["store_email"], "Helvetica", small_font, gray, 3.5 * mm)
    if data["store_tin"]:
        # TIN is intentionally below phone + email, matching the screen receipt.
        draw_center(f"TIN No: {data['store_tin']}", "Helvetica-Bold", small_font, black, 5 * mm)

    c.setStrokeColor(light)
    c.line(margin, y, right_x, y)
    y -= 5 * mm

    # Normal-weight tracked title so the letters spread across the thermal receipt.
    title = _("Sales receipt").upper()
    c.setFont("Helvetica-Bold", header_font)
    c.setFillColor(purple)
    draw_center(title, "Helvetica-Bold", header_font, purple, 4 * mm)
    c.setFillColor(black)
    draw_right(f"{_('Invoice No')}: {data['invoice']}", "Helvetica-Bold", 7.2 if width_mm <= 60 else 8, black, 4 * mm)
    y -= 1 * mm

    draw_left(f"{_('Customer')}: {data['customer_name']}", "Helvetica-Bold", 8, black, 4 * mm)
    if data["customer_phone"]:
        draw_left(f"{_('Phone')}: {data['customer_phone']}", "Helvetica", 7.5, gray, 4 * mm)
    if data["customer_location"]:
        draw_left(f"{_('Location')}: {data['customer_location']}", "Helvetica", 7.5, gray, 4 * mm)
    draw_left(
        _("Date") + ": " + sale.tarehe_ya_mauzo.strftime("%d %m %Y %H:%M"),
        "Helvetica",
        7.5,
        gray,
        4.5 * mm,
    )
    draw_left(
        f"{_('Payment method')}: {sale.get_njia_ya_malipo_display()}",
        "Helvetica",
        7.5,
        gray,
        5 * mm,
    )

    c.setStrokeColor(light)
    c.line(margin, y, right_x, y)
    y -= 4.5 * mm

    # Smart columns: product / qty / total.
    c.setFont("Helvetica-Bold", 7.2 if not is_a4 else 8.5)
    c.setFillColor(gray)
    c.drawString(margin, y, _("Product"))
    c.drawCentredString(qty_x, y, _("Qty"))
    c.drawRightString(right_x, y, _("Total"))
    y -= 4.5 * mm
    c.setFillColor(black)

    c.setFont("Helvetica", body_font)
    for row in data["receipt_lines"]:
        line = row["line"]
        name_lines = wrap_text(line.bidhaa.jina_la_bidhaa, "Helvetica-Bold", body_font, item_name_width)
        amount = row["total"]
        amount_lines = wrap_text(f"{amount:,.0f}", "Helvetica-Bold", small_font, amount_column_width)
        quantity_lines = wrap_text(f"{line.idadi:,}", "Helvetica", small_font, quantity_column_width)
        visible_rows = max(len(name_lines), len(amount_lines), len(quantity_lines), 1)
        for idx in range(visible_rows):
            c.setFont("Helvetica-Bold", body_font)
            if idx < len(name_lines):
                c.drawString(margin, y, name_lines[idx])
            if idx < len(quantity_lines):
                c.setFont("Helvetica", small_font)
                c.drawCentredString(qty_x, y, quantity_lines[idx])
            if idx < len(amount_lines):
                c.setFont("Helvetica-Bold", small_font)
                c.drawRightString(right_x, y, amount_lines[idx])
            y -= 4 * mm
        c.setFont("Helvetica", small_font)
        unit = line.bei_ya_kuuzia_stoo or Decimal("0.00")
        c.setFillColor(gray)
        for unit_line in wrap_text(f"{_('Price')}: {data['currency']} {unit:,.0f} / {_("unit")}", "Helvetica", small_font, item_name_width):
            c.drawString(margin, y, unit_line)
            y -= 3.5 * mm
        if line.retail_warranty_months and not row.get("devices"):
            c.drawString(margin, y, f"{_('Warranty')}: {line.retail_warranty_months} {_('months')}")
            y -= 3.5 * mm
        for device in row.get("devices", []):
            label = " / ".join(x for x in (device.serial, device.imei1, device.imei2) if x)
            if device.warranty_months:
                label += f" · {_('Warranty')}: {device.warranty_months} {_('months')}"
            for part in wrap_text(label, "Helvetica", small_font, content_width):
                c.drawString(margin, y, part.replace(" · ", " - "))
                y -= 3.5 * mm
        c.setFillColor(black)
        y -= 4.3 * mm

    c.setStrokeColor(light)
    c.line(margin, y, right_x, y)
    y -= 5 * mm

    draw_right(
        f"{_('Subtotal')}: {data['currency']} {data['subtotal_total']:,.0f}",
        "Helvetica",
        8,
        gray,
        4.2 * mm,
    )
    if data["discount_amount"]:
        discount_label = (
            f"{_('Discount')} ({data['discount_input']:,.2f}%):"
            if data["discount_type"] == "PERCENT"
            else _("Discount") + ":"
        )
        draw_right(
            f"{discount_label} - {data['currency']} {data['discount_amount']:,.0f}",
            "Helvetica",
            8,
            HexColor("#b45309"),
            4.2 * mm,
        )
    if data["markup_amount"]:
        markup_label = (
            f"{_('Markup')} ({data['markup_input']:,.2f}%):"
            if data["markup_type"] == "PERCENT"
            else _("Markup") + ":"
        )
        draw_right(
            f"{markup_label} + {data['currency']} {data['markup_amount']:,.0f}",
            "Helvetica",
            8,
            HexColor("#1d4ed8"),
            4.8 * mm,
        )

    c.setStrokeColor(light)
    c.line(margin, y, right_x, y)
    y -= 5 * mm
    draw_right(
        f"{_('Grand total')}: {data['currency']} {data['receipt_total']:,.0f}",
        "Helvetica-Bold",
        9.2 if width_mm <= 60 else (10.2 if not is_a4 else 13),
        purple,
        5.5 * mm,
    )

    # Thank-you message belongs immediately under the grand-total divider.
    c.setStrokeColor(light)
    c.line(margin, y, right_x, y)
    y -= 4.5 * mm
    draw_center(data["receipt_footer"], "Helvetica-Bold", 7.2, black, 4.2 * mm)

    # Centered QR code.
    qr_buf = BytesIO()
    qrcode.make(data["receipt_url"]).save(qr_buf, format="PNG")
    qr_buf.seek(0)
    c.drawImage(
        ImageReader(qr_buf),
        center_x - (qr_size / 2),
        y - qr_size,
        width=qr_size,
        height=qr_size,
        preserveAspectRatio=True,
        mask="auto",
    )
    y -= qr_size + 4.5 * mm
    draw_center(_("Scan to verify receipt"), "Helvetica", 6.8, gray, 4 * mm)

    draw_center("Powered by Meron Tech", "Helvetica-Bold", 7.2, purple, 3.8 * mm)
    draw_center("© 2026 Meron Tech. All rights reserved.", "Helvetica", 6.5, gray, 2 * mm)

    c.save()
    return response


# =========================================================
# 3. USIMAMIZI WA WATEJA
# =========================================================

@login_required(login_url="login")
def wateja_view(request):
    denied = require_roles(request, 'admin')
    if denied:
        return denied
    query = (
        request.GET.get("q")
        or ""
    ).strip()

    wateja = Mteja.objects.all()

    if query:
        wateja = wateja.filter(
            Q(
                majina_kamili__icontains=query
            )
            | Q(
                namba_ya_simu__icontains=query
            )
        )

    # Build invoice history and opening-balance history from the same tenant.
    customer_history = {}
    customer_rows = list(wateja)
    customer_ids = [customer.id for customer in customer_rows]
    opening_records = {
        row.mteja_id: row
        for row in CustomerOpeningBalance.objects.filter(mteja_id__in=customer_ids)
    } if customer_ids else {}
    opening_payment_rows = {}
    if opening_records:
        for payment in CustomerOpeningPayment.objects.filter(
            opening_balance_id__in=[row.pk for row in opening_records.values()]
        ).select_related("recorded_by", "voided_by").order_by("created_at", "pk"):
            opening_payment_rows.setdefault(payment.opening_balance_id, []).append(payment)

    for customer in customer_rows:
        opening = opening_records.get(customer.pk)
        customer_history[str(customer.pk)] = {
            "customer": {
                "id": customer.id,
                "name": customer.majina_kamili or "",
                "phone": customer.namba_ya_simu or "",
                "whatsapp": customer.whatsapp_no or "",
                "email": customer.email or "",
                "type": customer.aina or "",
                "location": customer.eneo or "",
                "address": customer.anwani or "",
                "registered": timezone.localtime(customer.tarehe_ya_kusajiliwa).strftime("%d %b %Y") if customer.tarehe_ya_kusajiliwa else "",
                "marketing_opt_in": bool(customer.marketing_opt_in),
                "balance": float(customer.outstanding_balance or 0),
                "deposit": float(customer.pre_order_deposit or 0),
            },
            "invoices": {},
            "opening_balance": None,
        }

    for opening in opening_records.values():
        customer_data = customer_history[str(opening.mteja_id)]
        payments = opening_payment_rows.get(opening.pk, [])
        active_paid = sum((payment.amount for payment in payments if not payment.is_voided), Decimal("0.00"))
        opening_data = {
            "amount": float(opening.opening_amount),
            "remaining": float(max(opening.opening_amount - active_paid, Decimal("0.00"))),
            "payments": [],
        }
        for payment in payments:
            local_dt = timezone.localtime(payment.created_at)
            opening_data["payments"].append({
                "id": payment.pk,
                "amount": float(payment.amount),
                "method": payment.get_payment_method_display(),
                "method_code": payment.payment_method,
                "date": local_dt.strftime("%d %b %Y %I:%M %p"),
                "recorded_by": payment.recorded_by.get_full_name() or payment.recorded_by.username if payment.recorded_by else "",
                "is_voided": payment.is_voided,
                "void_reason": payment.void_reason,
            })
        customer_data["opening_balance"] = opening_data

    if customer_ids:
        history_sales = (
            Mauzo.objects
            .filter(mteja_id__in=customer_ids)
            .select_related(
                "mteja",
                "bidhaa",
                "muuzaji",
            )
            .order_by(
                "mteja_id",
                "-tarehe_ya_mauzo",
                "-id",
            )
        )

        for sale in history_sales:
            customer_id = str(sale.mteja_id)
            customer = sale.mteja
            invoice = sale.namba_ya_invoice or ""
            invoice_key = invoice or f"__sale_{sale.id}"

            bucket = customer_history[customer_id]

            invoices = bucket["invoices"]

            if invoice_key not in invoices:
                local_dt = timezone.localtime(
                    sale.tarehe_ya_mauzo
                )

                invoices[invoice_key] = {
                    "invoice": invoice,
                    "sale_id": sale.id,
                    "date": local_dt.strftime("%d %b %Y"),
                    "time": local_dt.strftime("%I:%M %p"),
                    "staff": (
                        (
                            f"{sale.muuzaji.first_name} "
                            f"{sale.muuzaji.last_name}"
                        ).strip()
                        if sale.muuzaji
                        else ""
                    ),
                    "staff_username": (
                        sale.muuzaji.username
                        if sale.muuzaji
                        else ""
                    ),
                    "payment": sale.get_njia_ya_malipo_display(),
                    "total": 0.0,
                    "items": [],
                    "receipt_url": reverse(
                        "receipt",
                        args=[sale.id],
                    ),
                }

            invoice_row = invoices[invoice_key]
            line_total = float(
                sale.jumla_pesa_iliyopokelewa or 0
            )

            invoice_row["total"] += line_total
            invoice_row["items"].append(
                {
                    "product": (
                        sale.bidhaa.jina_la_bidhaa
                        if sale.bidhaa
                        else ""
                    ),
                    "quantity": int(sale.idadi or 0),
                    "unit_price": float(
                        sale.bei_ya_kuuzia_stoo or 0
                    ),
                    "line_total": line_total,
                }
            )

    # Enrich each invoice with its payment rows. Old invoices without payment
    # rows stay explicitly unallocated instead of being falsely shown as paid.
    invoice_refs = [
        (customer_id, invoice_key, invoice_data["invoice"], customer_data["customer"]["id"])
        for customer_id, customer_data in customer_history.items()
        for invoice_key, invoice_data in customer_data["invoices"].items()
        if invoice_data["invoice"]
    ]
    payment_rows = {}
    if invoice_refs:
        invoice_numbers = {row[2] for row in invoice_refs}
        for payment in SalePayment.objects.filter(
            mteja_id__in=customer_ids, invoice_number__in=invoice_numbers
        ).select_related("recorded_by", "voided_by").order_by("created_at", "pk"):
            payment_rows.setdefault((str(payment.mteja_id), payment.invoice_number), []).append(payment)
    for customer_id, invoice_key, invoice_number, customer_id_int in invoice_refs:
        invoice_data = customer_history[customer_id]["invoices"][invoice_key]
        rows = payment_rows.get((customer_id, invoice_number), [])
        active_rows = [row for row in rows if not row.is_voided]
        paid = sum((row.amount for row in active_rows), Decimal("0.00"))
        total = Decimal(str(invoice_data["total"] or 0))
        invoice_data["payments"] = [{
            "id": row.pk,
            "amount": float(row.amount),
            "method": row.get_payment_method_display(),
            "method_code": row.payment_method,
            "kind": row.get_kind_display(),
            "date": timezone.localtime(row.created_at).strftime("%d %b %Y %I:%M %p"),
            "recorded_by": row.recorded_by.get_full_name() or row.recorded_by.username if row.recorded_by else "",
            "is_voided": row.is_voided,
            "void_reason": row.void_reason,
        } for row in rows]
        if rows:
            due = max(total - paid, Decimal("0.00"))
            invoice_data["amount_paid"] = float(paid)
            invoice_data["remaining_balance"] = float(due)
            invoice_data["payment_status"] = "Paid" if due <= 0 else "Credit" if paid <= 0 else "Partial"
            invoice_data["untracked_legacy"] = False
        else:
            invoice_data["amount_paid"] = None
            invoice_data["remaining_balance"] = None
            invoice_data["payment_status"] = "Legacy — account balance"
            invoice_data["untracked_legacy"] = True

    # Convert invoice dictionaries to JSON-ready lists for the template.
    for customer_data in customer_history.values():
        customer_data["invoices"] = list(
            customer_data["invoices"].values()
        )
        customer_data["invoice_count"] = len(
            customer_data["invoices"]
        )
        customer_data["item_count"] = sum(
            item["quantity"]
            for invoice in customer_data["invoices"]
            for item in invoice["items"]
        )
        customer_data["total_spent"] = sum(
            invoice["total"]
            for invoice in customer_data["invoices"]
        )

    wateja = customer_rows

    now = timezone.now()

    start_today = now.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    end_today = (
        start_today
        + timedelta(days=1)
    )

    can_view_customer_metrics = bool(
        request.user.is_superuser or get_profile_role(request.user) == "admin"
    )
    context = {
        "title": "Usimamizi wa Wateja",
        "wateja": wateja,
        "query": query,
        "can_view_customer_metrics": can_view_customer_metrics,
        "can_edit_customer_payments": bool(request.user.is_superuser or get_profile_role(request.user) == "admin"),
        "can_record_repayments": bool(
            request.user.is_superuser
            or get_profile_role(request.user) == "admin"
            or (
                getattr(getattr(request.user, "profile", None), "ruhusa_wateja", False)
                and getattr(getattr(request.user, "profile", None), "ruhusa_mauzo", False)
            )
        ),
        "customer_history": customer_history,
    }

    if can_view_customer_metrics:
        total_customers_today = (
            Mteja.objects.filter(
                tarehe_ya_kusajiliwa__gte=start_today,
                tarehe_ya_kusajiliwa__lt=end_today,
            ).count()
        )
        outstanding_balance = (
            Mteja.objects.aggregate(total=Sum("outstanding_balance"))["total"]
            or Decimal("0.00")
        )
        context.update({
            "total_customers_today": total_customers_today,
            "new_customers": total_customers_today,
            "vip_customers": Mteja.objects.filter(outstanding_balance__gt=0).count(),
            "outstanding_balance": outstanding_balance,
        })

    return render(
        request,
        "wateja.html",
        context,
    )


@login_required(login_url="login")
@require_POST
def record_invoice_payment(request, customer_id, invoice_number):
    """Record a tenant-scoped repayment against a new credit/partial invoice."""
    profile = getattr(request.user, "profile", None)
    is_admin = request.user.is_superuser or get_profile_role(request.user) == "admin"
    can_operate = bool(profile and profile.ruhusa_wateja and profile.ruhusa_mauzo)
    if not (is_admin or can_operate):
        return JsonResponse({"ok": False, "message": _("Huna ruhusa ya kurekodi marejesho.")}, status=403)

    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
    invoice_number = str(invoice_number or "").strip()[:50]
    key = (request.POST.get("idempotency_key") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9:_-]{12,100}", key):
        return JsonResponse({"ok": False, "message": _("Kitambulisho cha muamala si sahihi.")}, status=400)

    try:
        amount = Decimal(str(request.POST.get("amount") or "")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return JsonResponse({"ok": False, "message": _("Weka kiasi sahihi cha malipo.")}, status=400)
    if not amount.is_finite() or amount <= 0:
        return JsonResponse({"ok": False, "message": _("Kiasi cha malipo lazima kiwe zaidi ya sifuri.")}, status=400)
    method = (request.POST.get("payment_method") or "CASH").strip().upper()
    if method not in {"CASH", "MPESA", "TIGOPESA", "AIRTELMONEY", "BANK"}:
        return JsonResponse({"ok": False, "message": _("Njia ya malipo si sahihi.")}, status=400)

    try:
        with transaction.atomic():
            customer = get_object_or_404(
                Mteja.objects.select_for_update(), pk=customer_id, duka=duka
            )
            duplicate = SalePayment.objects.filter(idempotency_key=key, duka=duka).first()
            if duplicate:
                if duplicate.mteja_id != customer.pk or duplicate.invoice_number != invoice_number:
                    return JsonResponse({"ok": False, "message": _("Kitambulisho hiki tayari kimetumika.")}, status=409)
                return JsonResponse({"ok": True, "duplicate": True})

            sales = Mauzo.objects.filter(duka=duka, mteja=customer, namba_ya_invoice=invoice_number)
            if not invoice_number or not sales.exists():
                return JsonResponse({"ok": False, "message": _("Invoice haipo kwa mteja huyu.")}, status=404)

            invoice_total = sales.aggregate(total=Sum("jumla_pesa_iliyopokelewa"))["total"] or Decimal("0.00")
            paid = SalePayment.objects.filter(
                duka=duka, mteja=customer, invoice_number=invoice_number, is_voided=False
            ).aggregate(total=Sum("amount"))["total"]
            if paid is None:
                # Legacy invoices have no invoice-level ledger; do not invent a debt.
                return JsonResponse({"ok": False, "message": _("Marejesho yanapatikana kwa invoice za mkopo zilizorekodiwa kuanzia sasa.")}, status=409)
            due = max(invoice_total - paid, Decimal("0.00"))
            if amount > due:
                return JsonResponse({"ok": False, "message": _("Kiasi kinazidi salio la invoice.")}, status=400)
            SalePayment.objects.create(
                duka=duka, mteja=customer, invoice_number=invoice_number, amount=amount,
                payment_method=method, kind="REPAYMENT", recorded_by=request.user, idempotency_key=key,
            )
            customer.outstanding_balance = max(
                Decimal(str(customer.outstanding_balance or 0)) - amount, Decimal("0.00")
            )
            Mteja.objects.filter(pk=customer.pk).update(
                outstanding_balance=customer.outstanding_balance
            )
    except IntegrityError:
        duplicate = SalePayment.objects.filter(idempotency_key=key, duka=duka).first()
        if duplicate and duplicate.mteja_id == int(customer_id) and duplicate.invoice_number == invoice_number:
            return JsonResponse({"ok": True, "duplicate": True})
        return JsonResponse({"ok": False, "message": _("Kitambulisho hiki tayari kimetumika.")}, status=409)

    return JsonResponse({
        "ok": True, "duplicate": False, "amount_paid": str(paid + amount),
        "remaining_balance": str(due - amount),
        "payment_status": "Paid" if due == amount else "Partial",
    })


def _payment_permissions(request, *, allow_operator=False):
    is_admin = request.user.is_superuser or get_profile_role(request.user) == "admin"
    profile = getattr(request.user, "profile", None)
    can_operate = bool(allow_operator and profile and profile.ruhusa_wateja and profile.ruhusa_mauzo)
    return is_admin, bool(is_admin or can_operate)


def _payment_input(request, *, allow_zero=False):
    try:
        amount = Decimal(str(request.POST.get("amount") or ("0" if allow_zero else ""))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(str(_("Weka kiasi sahihi cha malipo.")))
    if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
        raise ValueError(str(_("Kiasi cha malipo si sahihi.")))
    method = (request.POST.get("payment_method") or "CASH").strip().upper()
    if amount > 0 and method not in {"CASH", "MPESA", "TIGOPESA", "AIRTELMONEY", "BANK"}:
        raise ValueError(str(_("Njia ya malipo si sahihi.")))
    return amount, method


def _payment_correction_reason(request):
    reason = (request.POST.get("reason") or "").strip()
    if len(reason) < 4:
        raise ValueError(str(_("Eleza sababu ya marekebisho kwa angalau herufi 4.")))
    return reason[:255]


@login_required(login_url="login")
@require_POST
def record_opening_balance_payment(request, customer_id):
    """Record repayments against pre-ledger customer debt without inventing an invoice."""
    _is_admin, allowed = _payment_permissions(request, allow_operator=True)
    if not allowed:
        return JsonResponse({"ok": False, "message": _("Huna ruhusa ya kurekodi marejesho.")}, status=403)
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
    key = (request.POST.get("idempotency_key") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9:_-]{12,100}", key):
        return JsonResponse({"ok": False, "message": _("Kitambulisho cha muamala si sahihi.")}, status=400)
    try:
        amount, method = _payment_input(request)
        with transaction.atomic():
            customer = get_object_or_404(Mteja.objects.select_for_update(), pk=customer_id, duka=duka)
            duplicate = CustomerOpeningPayment.objects.filter(idempotency_key=key, duka=duka).first()
            if duplicate:
                if duplicate.mteja_id != customer.pk:
                    return JsonResponse({"ok": False, "message": _("Kitambulisho hiki tayari kimetumika.")}, status=409)
                return JsonResponse({"ok": True, "duplicate": True})
            opening = get_object_or_404(
                CustomerOpeningBalance.objects.select_for_update(), duka=duka, mteja=customer
            )
            paid = opening.payments.filter(is_voided=False).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            due = max(opening.opening_amount - paid, Decimal("0.00"))
            if amount > due:
                return JsonResponse({"ok": False, "message": _("Kiasi kinazidi salio la deni la awali.")}, status=400)
            CustomerOpeningPayment.objects.create(
                opening_balance=opening, duka=duka, mteja=customer, amount=amount,
                payment_method=method, recorded_by=request.user, idempotency_key=key,
            )
            opening.remaining_amount = due - amount
            opening.save(update_fields=["remaining_amount"])
            customer.outstanding_balance = max(Decimal(str(customer.outstanding_balance or 0)) - amount, Decimal("0.00"))
            customer.save(update_fields=["outstanding_balance"])
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except IntegrityError:
        duplicate = CustomerOpeningPayment.objects.filter(idempotency_key=key, duka=duka).first()
        if duplicate and duplicate.mteja_id == int(customer_id):
            return JsonResponse({"ok": True, "duplicate": True})
        return JsonResponse({"ok": False, "message": _("Kitambulisho hiki tayari kimetumika.")}, status=409)
    return JsonResponse({"ok": True, "remaining_balance": str(opening.remaining_amount)})


@login_required(login_url="login")
@require_POST
def edit_invoice_payment(request, customer_id, invoice_number, payment_id):
    """Correct invoice payments by voiding the old entry and keeping an audit trail."""
    is_admin, _allowed = _payment_permissions(request)
    if not is_admin:
        return JsonResponse({"ok": False, "message": _("Msimamizi pekee ndiye anayeruhusiwa kurekebisha malipo.")}, status=403)
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
    try:
        amount, method = _payment_input(request, allow_zero=True)
        reason = _payment_correction_reason(request)
        with transaction.atomic():
            customer = get_object_or_404(Mteja.objects.select_for_update(), pk=customer_id, duka=duka)
            old = get_object_or_404(
                SalePayment.objects.select_for_update(), pk=payment_id, duka=duka,
                mteja=customer, invoice_number=invoice_number,
            )
            if old.is_voided:
                return JsonResponse({"ok": False, "message": _("Malipo haya yamesharekebishwa tayari. Refresh ukurasa uone hali mpya.")}, status=409)
            sales = Mauzo.objects.filter(duka=duka, mteja=customer, namba_ya_invoice=invoice_number)
            if not sales.exists():
                return JsonResponse({"ok": False, "message": _("Invoice haipo kwa mteja huyu.")}, status=404)
            invoice_total = sales.aggregate(total=Sum("jumla_pesa_iliyopokelewa"))["total"] or Decimal("0.00")
            other_paid = SalePayment.objects.filter(
                duka=duka, mteja=customer, invoice_number=invoice_number, is_voided=False
            ).exclude(pk=old.pk).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            maximum = max(invoice_total - other_paid, Decimal("0.00"))
            if amount > maximum:
                return JsonResponse({"ok": False, "message": _("Kiasi kipya kinazidi jumla inayoweza kulipwa kwenye invoice.")}, status=400)
            old.is_voided = True
            old.voided_at = timezone.now()
            old.voided_by = request.user
            old.void_reason = reason
            old.save(update_fields=["is_voided", "voided_at", "voided_by", "void_reason"])
            if amount > 0:
                SalePayment.objects.create(
                    duka=duka, mteja=customer, invoice_number=invoice_number, amount=amount,
                    payment_method=method, kind=old.kind, recorded_by=request.user,
                    correction_of=old, idempotency_key=f"correct:{old.pk}:{uuid.uuid4().hex}",
                )
            customer.outstanding_balance = max(
                Decimal(str(customer.outstanding_balance or 0)) + old.amount - amount,
                Decimal("0.00"),
            )
            customer.save(update_fields=["outstanding_balance"])
            new_paid = other_paid + amount
            remaining = max(invoice_total - new_paid, Decimal("0.00"))
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({
        "ok": True, "amount_paid": str(new_paid), "remaining_balance": str(remaining),
        "payment_status": "Paid" if remaining <= 0 else "Partial" if new_paid > 0 else "Credit",
    })


@login_required(login_url="login")
@require_POST
def edit_opening_payment(request, customer_id, payment_id):
    """Correct an opening-balance repayment while preserving the original row."""
    is_admin, _allowed = _payment_permissions(request)
    if not is_admin:
        return JsonResponse({"ok": False, "message": _("Msimamizi pekee ndiye anayeruhusiwa kurekebisha malipo.")}, status=403)
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
    try:
        amount, method = _payment_input(request, allow_zero=True)
        reason = _payment_correction_reason(request)
        with transaction.atomic():
            customer = get_object_or_404(Mteja.objects.select_for_update(), pk=customer_id, duka=duka)
            old = get_object_or_404(
                CustomerOpeningPayment.objects.select_for_update().select_related("opening_balance"),
                pk=payment_id, duka=duka, mteja=customer,
            )
            opening = CustomerOpeningBalance.objects.select_for_update().get(pk=old.opening_balance_id, duka=duka)
            if old.is_voided:
                return JsonResponse({"ok": False, "message": _("Malipo haya yamesharekebishwa tayari. Refresh ukurasa uone hali mpya.")}, status=409)
            other_paid = opening.payments.filter(is_voided=False).exclude(pk=old.pk).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            maximum = max(opening.opening_amount - other_paid, Decimal("0.00"))
            if amount > maximum:
                return JsonResponse({"ok": False, "message": _("Kiasi kipya kinazidi deni la awali.")}, status=400)
            old.is_voided = True
            old.voided_at = timezone.now()
            old.voided_by = request.user
            old.void_reason = reason
            old.save(update_fields=["is_voided", "voided_at", "voided_by", "void_reason"])
            if amount > 0:
                CustomerOpeningPayment.objects.create(
                    opening_balance=opening, duka=duka, mteja=customer, amount=amount,
                    payment_method=method, recorded_by=request.user, correction_of=old,
                    idempotency_key=f"correct-opening:{old.pk}:{uuid.uuid4().hex}",
                )
            opening.remaining_amount = max(opening.opening_amount - other_paid - amount, Decimal("0.00"))
            opening.save(update_fields=["remaining_amount"])
            customer.outstanding_balance = max(
                Decimal(str(customer.outstanding_balance or 0)) + old.amount - amount,
                Decimal("0.00"),
            )
            customer.save(update_fields=["outstanding_balance"])
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    return JsonResponse({"ok": True, "remaining_balance": str(opening.remaining_amount)})


@login_required(login_url="login")
def edit_mteja(request, customer_id):
    denied = require_roles(request, "admin")
    if denied:
        return denied
    if request.method != "POST":
        return redirect("wateja")
    mteja = get_object_or_404(Mteja, pk=customer_id)
    jina = (request.POST.get("majina_kamili") or "").strip()
    simu = (request.POST.get("namba_ya_simu") or "").strip()
    whatsapp = (request.POST.get("whatsapp_no") or "").strip()
    email = (request.POST.get("email") or "").strip()
    anwani = (request.POST.get("anwani") or request.POST.get("address") or "").strip()
    eneo = (request.POST.get("eneo") or request.POST.get("location") or request.POST.get("mahali") or "").strip()
    if not jina or not simu:
        messages.error(request, _("Jina na namba ya simu ni lazima."))
        return redirect("wateja")
    mteja.majina_kamili = jina
    mteja.namba_ya_simu = simu
    mteja.whatsapp_no = whatsapp or None
    mteja.email = email or None
    mteja.anwani = anwani or None
    mteja.eneo = eneo or None
    mteja.save(
        update_fields=[
            "majina_kamili",
            "namba_ya_simu",
            "whatsapp_no",
            "email",
            "anwani",
            "eneo",
        ]
    )
    create_activity(request.user, f"Mteja amehaririwa: {mteja.majina_kamili}", "wateja")
    messages.success(request, _("Taarifa za mteja zimesasishwa."))
    return redirect("wateja")


@login_required(login_url="login")
def import_customers(request):
    denied = require_roles(request, "admin")
    if denied:
        return denied

    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if request.method != "POST":
        payload = {
            "ok": False,
            "message": "Method hairuhusiwi.",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 0,
            "total_rows": 0,
            "errors": ["Tuma POST request kwa import endpoint."],
        }
        if is_ajax:
            return JsonResponse(payload, status=405)
        return redirect("wateja")

    upload = request.FILES.get("customer_file")
    duka = get_store_profile(request)
    if duka is None:
        payload = {
            "ok": False,
            "message": "Biashara ya mtumiaji haijapatikana.",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 1,
            "total_rows": 0,
            "errors": ["Account hii haijaunganishwa na biashara."],
        }
        if is_ajax:
            return JsonResponse(payload, status=400)
        messages.error(request, payload["message"])
        return redirect("wateja")

    if not upload:
        payload = {
            "ok": False,
            "message": "Chagua CSV file kwanza.",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 0,
            "total_rows": 0,
            "errors": ["Hakuna customer_file iliyopokelewa."],
        }
        if is_ajax:
            return JsonResponse(payload, status=400)
        messages.error(request, payload["message"])
        return redirect("wateja")

    if not (upload.name or "").lower().endswith(".csv"):
        payload = {
            "ok": False,
            "message": "Faili linapaswa kuwa CSV.",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 0,
            "total_rows": 0,
            "errors": ["Extension ya faili si .csv."],
        }
        if is_ajax:
            return JsonResponse(payload, status=400)
        messages.error(request, payload["message"])
        return redirect("wateja")

    try:
        content = upload.read().decode("utf-8-sig")

        try:
            dialect = csv.Sniffer().sniff(
                content[:4096],
                delimiters=",;|\t",
            )
        except csv.Error:
            dialect = csv.excel

        reader = csv.DictReader(
            io.StringIO(content),
            dialect=dialect,
        )

        rows = list(reader)

        total_rows = len(rows)
        imported = 0
        duplicates = 0
        invalid = 0
        failed = 0
        errors = []

        def pick(row, *aliases):
            normalized = {
                str(key).strip().lower(): (value or "").strip()
                for key, value in row.items()
                if key is not None
            }

            for alias in aliases:
                value = normalized.get(alias)
                if value:
                    return value

            return ""

        for row_number, row in enumerate(rows, start=2):

            name = pick(
                row,
                "majina_kamili",
                "jina",
                "name",
                "full_name",
            )

            phone = pick(
                row,
                "namba_ya_simu",
                "simu",
                "phone",
                "phone_number",
            )

            whatsapp = pick(
                row,
                "whatsapp_no",
                "whatsapp",
                "whatsapp_number",
            )

            email = pick(
                row,
                "email",
                "email_address",
            )

            eneo = pick(
                row,
                "eneo",
                "location",
                "mahali",
                "place",
            )

            anwani = pick(
                row,
                "anwani",
                "address",
                "residence",
            )

            if not name or not phone:
                invalid += 1

                if len(errors) < 6:
                    errors.append(
                        f"Row {row_number}: Jina na namba ya simu vinahitajika."
                    )

                continue

            if Mteja.objects.filter(
                namba_ya_simu=phone,
                majina_kamili__iexact=name,
            ).exists():

                duplicates += 1
                continue

            try:
                with transaction.atomic():
                    Mteja.objects.create(
                        duka=duka,
                        majina_kamili=name,
                        namba_ya_simu=phone,
                        whatsapp_no=whatsapp or None,
                        email=email or None,
                        eneo=eneo or None,
                        anwani=anwani or None,
                    )

                imported += 1

            except Exception as exc:

                failed += 1

                logger.exception(
                    "Customer import row failed: row=%s name=%s",
                    row_number,
                    name,
                )

                if len(errors) < 6:
                    errors.append(
                        f"Row {row_number}: {exc}"
                    )

        skipped = duplicates + invalid

        payload = {
            "ok": imported > 0 or failed == 0,
            "message": (
                f"Import imekamilika: contacts {imported} zimeingizwa."
                if imported > 0
                else "Hakuna contact mpya iliyoingizwa."
            ),
            "imported": imported,
            "duplicates": duplicates,
            "invalid": invalid,
            "failed": failed,
            "total_rows": total_rows,
            "skipped": skipped,
            "errors": errors,
        }

        if is_ajax:
            return JsonResponse(
                payload,
                status=200 if payload["ok"] else 400,
                json_dumps_params={"ensure_ascii": False},
            )

        if imported > 0 and (duplicates or invalid or failed):
            messages.warning(
                request,
                (
                    _('Import imekamilika kwa sehemu: %(imported)s imported, %(duplicates)s duplicates, %(invalid)s invalid, %(failed)s failed.') % {'imported': str(imported), 'duplicates': str(duplicates), 'invalid': str(invalid), 'failed': str(failed)}
                ),
            )
        elif imported > 0:
            messages.success(
                request,
                _('Import imefanikiwa: contacts %(imported)s zimeongezwa.') % {'imported': str(imported)},
            )
        else:
            messages.error(
                request,
                _("Import imekamilika lakini hakuna contact mpya iliyoongezwa."),
            )

    except UnicodeDecodeError:

        logger.exception(
            "Customer import failed: invalid encoding"
        )

        payload = {
            "ok": False,
            "message": "CSV haiwezi kusomeka kama UTF-8.",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 1,
            "total_rows": 0,
            "errors": [
                "Save CSV yako kama UTF-8 CSV kisha ujaribu tena."
            ],
        }

        if is_ajax:
            return JsonResponse(
                payload,
                status=400,
                json_dumps_params={"ensure_ascii": False},
            )

        messages.error(
            request,
            payload["message"],
        )

    except Exception as exc:

        logger.exception(
            "Customer import failed"
        )

        payload = {
            "ok": False,
            "message": f"Import imeshindikana: {exc}",
            "imported": 0,
            "duplicates": 0,
            "invalid": 0,
            "failed": 1,
            "total_rows": 0,
            "errors": [str(exc)],
        }

        if is_ajax:
            return JsonResponse(
                payload,
                status=500,
                json_dumps_params={"ensure_ascii": False},
            )

        messages.error(
            request,
            _('Import imeshindikana: %(exc)s') % {'exc': str(exc)},
        )

    return redirect("wateja")


@login_required(login_url="login")
def sajili_mteja_haraka(request):
    denied = require_roles(request, 'admin', 'cashier')
    if denied:
        return denied
    if request.method != "POST":
        return redirect("mauzo")

    jina = (
        request.POST.get("majina_kamili")
        or ""
    ).strip()

    simu = (
        request.POST.get("namba_ya_simu")
        or ""
    ).strip()

    if not jina:
        messages.error(
            request,
            _("Jina la mteja linahitajika."),
        )
        return redirect("mauzo")

    # CUSTOMER LOCATION SURGERY:
    # POS may submit the field as "location" while Wateja uses "eneo".
    # Accept both names and persist them into the existing Mteja fields.
    eneo = (
        request.POST.get("eneo")
        or request.POST.get("location")
        or request.POST.get("mahali")
        or ""
    ).strip()

    anwani = (
        request.POST.get("anwani")
        or request.POST.get("address")
        or ""
    ).strip()

    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("mauzo")

    mteja = Mteja.objects.create(
        duka=duka,
        majina_kamili=jina,
        namba_ya_simu=simu,
        eneo=eneo or None,
        anwani=anwani or None,
    )

    create_activity(
        request.user,
        (
            f"Mteja mpya amesajiliwa: "
            f"{mteja.majina_kamili}"
        ),
        "wateja",
    )

    messages.success(
        request,
        (
            _('Mteja %(majina_kamili)s amesajiliwa kikamilifu!') % {'majina_kamili': str(mteja.majina_kamili)}
        ),
    )

    return redirect("mauzo")


# =========================================================
# 4. DASHBOARD
# =========================================================

@login_required(login_url="login")
def dashboard(request):
    # Role-based landing: Cashier and Storekeeper use their dedicated workspaces
    # directly instead of entering the management dashboard.
    role = get_profile_role(request.user)

    if role == "cashier":
        return redirect("mauzo")

    if role == "stoo":
        return redirect("stoo_bidhaa")

    now = timezone.localtime(timezone.now())
    duka = get_store_profile(request)
    bidhaa_qs = Bidhaa.objects.filter(duka=duka) if duka else Bidhaa.objects.none()

    jumla_bidhaa = bidhaa_qs.count()

    inventory_store_map = {}
    inventory_shop_map = {}
    inventory_store_units = 0
    inventory_shop_units = 0
    if duka and getattr(duka, "inventory_location_mode", False):
        store_location, shop_location = ensure_inventory_locations(duka)
        if store_location:
            inventory_store_map = dict(
                ProductStock.objects.filter(
                    location=store_location,
                    bidhaa__duka=duka,
                ).values_list("bidhaa_id", "quantity")
            )
        if shop_location:
            inventory_shop_map = dict(
                ProductStock.objects.filter(
                    location=shop_location,
                    bidhaa__duka=duka,
                ).values_list("bidhaa_id", "quantity")
            )
        inventory_store_units = sum(int(v or 0) for v in inventory_store_map.values())
        inventory_shop_units = sum(int(v or 0) for v in inventory_shop_map.values())

        thamani_stoo = sum(
            (
                (p.bei_ya_kuuzia or Decimal("0.00"))
                * (
                    int(inventory_store_map.get(p.id, 0) or 0)
                    + int(inventory_shop_map.get(p.id, 0) or 0)
                )
            )
            for p in bidhaa_qs
        ) or Decimal("0.00")

        low_stock_count = 0
        out_of_stock_count = 0
        for p in bidhaa_qs:
            total_on_hand = (
                int(inventory_store_map.get(p.id, 0) or 0)
                + int(inventory_shop_map.get(p.id, 0) or 0)
            )
            if total_on_hand == 0:
                out_of_stock_count += 1
            elif total_on_hand <= 5:
                low_stock_count += 1
    else:
        thamani_stoo = (
            bidhaa_qs
            .aggregate(
                total=Sum(
                    ExpressionWrapper(
                        F("bei_ya_kuuzia") * F("idadi_stoo"),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    )
                )
            )["total"]
            or Decimal("0.00")
        )
        low_stock_count = bidhaa_qs.filter(idadi_stoo__lte=5, idadi_stoo__gt=0).count()
        out_of_stock_count = bidhaa_qs.filter(idadi_stoo=0).count()

    goods_received_count = MzigoUlioingia.objects.filter(duka=duka).count() if duka else 0
    stock_issued_count = Mauzo.objects.filter(duka=duka).aggregate(total=Sum("idadi"))["total"] or 0

    pending_purchase_requests = (
        PurchaseRequest.objects.filter(duka=duka, status="PENDING")
        if duka else PurchaseRequest.objects.none()
    )
    pending_po_count = pending_purchase_requests.count()
    reorder_request_count = pending_po_count

    # Acknowledge only the floating reminder, not the underlying pending order.
    # The request remains available from the order review entry point.
    dashboard_profile = getattr(request.user, "profile", None)
    dashboard_preferences = (
        dashboard_profile.ui_preferences
        if dashboard_profile and isinstance(dashboard_profile.ui_preferences, dict)
        else {}
    )
    dismissed_order_ids = set()
    for value in dashboard_preferences.get("dismissed_live_alerts", []):
        value = str(value)
        if value.startswith("order:") and value[6:].isdigit():
            dismissed_order_ids.add(int(value[6:]))

    pending_purchase_requests = pending_purchase_requests.select_related(
        "requested_by", "reviewed_by"
    ).prefetch_related("items__bidhaa").order_by("-created_at", "-pk")
    active_reorder_requests = pending_purchase_requests.exclude(pk__in=dismissed_order_ids)
    reorder_alert_request = active_reorder_requests.first()
    reorder_alert_request_count = active_reorder_requests.count()
    reorder_request = reorder_alert_request or pending_purchase_requests.first()
    requested_review_id = (request.GET.get("purchase_request") or "").strip()
    if requested_review_id.isdigit() and (
        get_profile_role(request.user) == "admin" or request.user.is_staff or request.user.is_superuser
    ):
        requested_review = pending_purchase_requests.filter(pk=int(requested_review_id)).first()
        if requested_review:
            reorder_request = requested_review
    show_floating_reorder_alert = reorder_alert_request is not None

    current_month = now.month
    current_year = now.year

    last_month = (
        current_month - 1
        if current_month > 1
        else 12
    )

    last_month_year = (
        current_year
        if current_month > 1
        else current_year - 1
    )

    mauzo_mwezi = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__year=current_year,
            tarehe_ya_mauzo__month=current_month,
        )
        .aggregate(
            total=Sum(
                "jumla_pesa_iliyopokelewa"
            )
        )["total"]
        or Decimal("0.00")
    )

    mauzo_mwezi_jana = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__year=last_month_year,
            tarehe_ya_mauzo__month=last_month,
        )
        .aggregate(
            total=Sum(
                "jumla_pesa_iliyopokelewa"
            )
        )["total"]
        or Decimal("0.00")
    )

    if mauzo_mwezi_jana > 0:
        growth_percentage = (
            (
                mauzo_mwezi
                - mauzo_mwezi_jana
            )
            / mauzo_mwezi_jana
        ) * 100
    else:
        growth_percentage = (
            100
            if mauzo_mwezi > 0
            else 0
        )

    mauzo_leo = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date=now.date()
        )
        .aggregate(
            total=Sum(
                "jumla_pesa_iliyopokelewa"
            )
        )["total"]
        or Decimal("0.00")
    )

    # Target bado haijaunganishwa na model.
    target_ya_leo = Decimal("0.00")
    asilimia_target = 0
    bakiza_target = Decimal("0.00")

    if target_ya_leo > 0:
        asilimia_target = min(
            int(
                (
                    mauzo_leo
                    / target_ya_leo
                ) * 100
            ),
            100,
        )

        bakiza_target = max(
            target_ya_leo
            - mauzo_leo,
            Decimal("0.00"),
        )

    # MONTHLY FINANCIAL SNAPSHOT
    # Reuse the same sales/return/expense definitions used by the reporting layer:
    # Gross Sales = selling price × quantity
    # Net Sales = recorded sales − approved refunds
    # Net Profit = Net Sales − COGS − expenses
    # Cash Flow = recorded sales − approved refunds − paid expenses
    monthly_sales_qs = Mauzo.objects.filter(
        tarehe_ya_mauzo__year=current_year,
        tarehe_ya_mauzo__month=current_month,
    )
    monthly_returns_qs = SaleReturn.objects.filter(
        status="APPROVED",
        sale__tarehe_ya_mauzo__year=current_year,
        sale__tarehe_ya_mauzo__month=current_month,
    )

    monthly_sales_financials = monthly_sales_qs.annotate(
        actual_cogs=Coalesce(
            F("bei_ya_kununulia_stoo"),
            F("bidhaa__bei_ya_kununulia"),
            Value(Decimal("0.00")),
        )
    ).aggregate(
        gross_sales=Sum(
            ExpressionWrapper(
                F("bei_ya_kuuzia_stoo") * F("idadi"),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        ),
        recorded_sales=Sum("jumla_pesa_iliyopokelewa"),
        cogs=Sum(
            ExpressionWrapper(
                F("actual_cogs") * F("idadi"),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        ),
    )

    dashboard_gross_sales_mwezi = (
        monthly_sales_financials["gross_sales"]
        or Decimal("0.00")
    )
    dashboard_recorded_sales_mwezi = (
        monthly_sales_financials["recorded_sales"]
        or Decimal("0.00")
    )
    dashboard_cogs_mwezi = (
        monthly_sales_financials["cogs"]
        or Decimal("0.00")
    )

    dashboard_refund_mwezi = (
        monthly_returns_qs.aggregate(total=Sum("refund_amount"))["total"]
        or Decimal("0.00")
    )

    dashboard_net_sales_mwezi = (
        dashboard_recorded_sales_mwezi
        - dashboard_refund_mwezi
    )

    # Preserve the existing dashboard Gross Profit card semantics:
    # gross sales value minus historical COGS, before operating expenses.
    gross_profit_mwezi = (
        dashboard_gross_sales_mwezi
        - dashboard_cogs_mwezi
    )

    dashboard_expenses_qs = Matumizi.objects.filter(
        created_at__year=current_year,
        created_at__month=current_month,
    )
    dashboard_total_expenses_mwezi = (
        dashboard_expenses_qs.aggregate(total=Sum("kiasi"))["total"]
        or Decimal("0.00")
    )
    dashboard_paid_expenses_mwezi = (
        dashboard_expenses_qs
        .filter(status="PAID")
        .aggregate(total=Sum("kiasi"))["total"]
        or Decimal("0.00")
    )

    dashboard_net_profit_mwezi = (
        dashboard_net_sales_mwezi
        - dashboard_cogs_mwezi
        - dashboard_total_expenses_mwezi
    )
    dashboard_cash_flow_mwezi = (
        dashboard_recorded_sales_mwezi
        - dashboard_refund_mwezi
        - dashboard_paid_expenses_mwezi
    )

    if dashboard_gross_sales_mwezi > 0:
        profit_margin = (
            gross_profit_mwezi
            / dashboard_gross_sales_mwezi
        ) * 100
    else:
        profit_margin = Decimal("0.00")

    miamala_recent = (
        Mauzo.objects
        .select_related(
            "bidhaa",
            "mteja",
            "muuzaji",
        )
        .order_by("-id")[:10]
    )

    # Dashboard history datasets — reuse the existing models and relationships.
    # No new route, model, table or service is introduced.
    dashboard_sales_history = (
        Mauzo.objects
        .select_related(
            "bidhaa",
            "mteja",
            "muuzaji",
        )
        .order_by("-tarehe_ya_mauzo", "-id")[:200]
    )

    # Invoice-level amounts actually received, including initial payments
    # and repayments. The dashboard uses this ledger instead of the last
    # individual product line amount when displaying Sales History.
    dashboard_sales_payment_totals = (
        SalePayment.objects
        .values("mteja_id", "invoice_number")
        .annotate(total_paid=Sum("amount"))
    )

    dashboard_expense_history = (
        Matumizi.objects
        .select_related("created_by")
        .order_by("-created_at")[:100]
    )

    dashboard_order_history = (
        PurchaseRequest.objects
        .select_related(
            "requested_by",
            "reviewed_by",
        )
        .prefetch_related("items__bidhaa")
        .order_by("-created_at")[:100]
    )

    activity_logs = (
        ActivityLog.objects
        .select_related("mhusika")
        .order_by("-muda")[:250]
    )

    activity_total = ActivityLog.objects.count()
    activity_summary = (
        ActivityLog.objects
        .values("aina")
        .annotate(total=Count("id"))
        .order_by("-total", "aina")
    )
    activity_type_count = activity_summary.count()

    top_selling = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date=now.date()
        )
        .values(
            "bidhaa__jina_la_bidhaa"
        )
        .annotate(
            quantity=Sum("idadi")
        )
        .order_by("-quantity")
        .first()
    )

    top_selling_product = (
        top_selling[
            "bidhaa__jina_la_bidhaa"
        ]
        if top_selling
        else None
    )

    top_selling_product_quantity = (
        top_selling["quantity"]
        if top_selling
        else None
    )

    if duka and getattr(duka, "inventory_location_mode", False):
        healthy_count = sum(
            1
            for p in bidhaa_qs
            if (
                int(inventory_store_map.get(p.id, 0) or 0)
                + int(inventory_shop_map.get(p.id, 0) or 0)
            ) > 5
        )
    else:
        healthy_count = bidhaa_qs.filter(idadi_stoo__gt=5).count()

    critical_count = low_stock_count

    total_inventory_items = (
        jumla_bidhaa
    )

    if total_inventory_items:
        inventory_healthy_percentage = (
            healthy_count
            / total_inventory_items
        ) * 100

        inventory_critical_percentage = (
            critical_count
            / total_inventory_items
        ) * 100

        inventory_out_percentage = (
            out_of_stock_count
            / total_inventory_items
        ) * 100
    else:
        inventory_healthy_percentage = 0
        inventory_critical_percentage = 0
        inventory_out_percentage = 0

    inventory_health_percentage = (
        inventory_healthy_percentage
    )

    inventory_health_message = (
        f"{low_stock_count} bidhaa ziko kwenye low stock."
        if low_stock_count
        else "Inventory iko katika hali nzuri."
    )

    # Sales Trend must be scoped to the active business. Do not aggregate
    # another tenant's sales into this dashboard chart.
    sales_chart_qs = Mauzo.objects.filter(tarehe_ya_mauzo__date=now.date())
    if duka is not None:
        sales_chart_qs = sales_chart_qs.filter(duka=duka)
    else:
        sales_chart_qs = sales_chart_qs.none()

    sales_rows = (
        sales_chart_qs
        .values("tarehe_ya_mauzo")
        .annotate(total=Sum("jumla_pesa_iliyopokelewa"))
        .order_by("tarehe_ya_mauzo")
    )

    sales_chart_data = {
        "labels": [
            row[
                "tarehe_ya_mauzo"
            ].strftime("%H:%M")
            for row in sales_rows
        ],
        "values": [
            float(
                row["total"] or 0
            )
            for row in sales_rows
        ],
    }

    context = {
        "title": "TradeCore Dashboard",
        "jumla_bidhaa": jumla_bidhaa,
        "thamani_stoo": thamani_stoo,
        "low_stock_count": low_stock_count,
        "out_of_stock_count": out_of_stock_count,
        "goods_received_count": goods_received_count,
        "pending_po_count": pending_po_count,
        "stock_issued_count": stock_issued_count,
        "mauzo_leo": mauzo_leo,
        "mauzo_mwezi": mauzo_mwezi,
        "growth_percentage": round(
            float(growth_percentage),
            1,
        ),
        "target_ya_leo": target_ya_leo,
        "asilimia_target": asilimia_target,
        "bakiza_target": bakiza_target,
        "gross_profit_mwezi": gross_profit_mwezi,
        "profit_margin": round(float(profit_margin), 1),
        "dashboard_gross_sales_mwezi": dashboard_gross_sales_mwezi,
        "dashboard_net_sales_mwezi": dashboard_net_sales_mwezi,
        "dashboard_total_expenses_mwezi": dashboard_total_expenses_mwezi,
        "dashboard_net_profit_mwezi": dashboard_net_profit_mwezi,
        "dashboard_cash_flow_mwezi": dashboard_cash_flow_mwezi,
        "dashboard_refund_mwezi": dashboard_refund_mwezi,
        "dashboard_paid_expenses_mwezi": dashboard_paid_expenses_mwezi,
        "top_selling_product": top_selling_product,
        "top_selling_product_quantity": (
            top_selling_product_quantity
        ),
        "miamala_recent": miamala_recent,
        "latest_sale_id": miamala_recent[0].id if miamala_recent else None,
        "dashboard_sales_history": dashboard_sales_history,
        "dashboard_sales_payment_totals": dashboard_sales_payment_totals,
        "dashboard_expense_history": dashboard_expense_history,
        "dashboard_order_history": dashboard_order_history,
        "activity_logs": activity_logs,
        "activity_total": activity_total,
        "activity_summary": activity_summary,
        "activity_type_count": activity_type_count,
        "sales_chart_data": sales_chart_data,
        "reorder_request": reorder_request,
        "reorder_request_count": reorder_request_count,
        "reorder_alert_request": reorder_alert_request,
        "reorder_alert_request_count": reorder_alert_request_count,
        "show_floating_reorder_alert": show_floating_reorder_alert,
        "inventory_health_percentage": (
            inventory_health_percentage
        ),
        "inventory_healthy_percentage": (
            inventory_healthy_percentage
        ),
        "inventory_critical_percentage": (
            inventory_critical_percentage
        ),
        "inventory_out_percentage": (
            inventory_out_percentage
        ),
        "inventory_health_message": (
            inventory_health_message
        ),
    }

    return render(
        request,
        "dashboard.html",
        context,
    )


# =========================================================
# 5. USIMAMIZI WA MATUMIZI
# =========================================================

@login_required(login_url="login")
def matumizi_view(request):
    # SURGERY: Tunamruhusu Cashier na Storekeeper (Stoo) kuingia kwenye ukurasa wa Matumizi
    denied = require_roles(request, "admin", "cashier", "stoo")
    if denied:
        return denied

    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("dashboard")

    now = timezone.localtime(
        timezone.now()
    )

    start_today = now.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    if start_today.month == 12:
        start_next_month = start_today.replace(
            year=start_today.year + 1,
            month=1,
            day=1,
        )
    else:
        start_next_month = start_today.replace(
            month=start_today.month + 1,
            day=1,
        )

    start_month = start_today.replace(
        day=1
    )

    if request.method == "POST":

        action = (
            request.POST.get("action")
            or ""
        ).strip().lower()

        role = get_profile_role(
            request.user
        )

        # SURGERY: Tunamruhusu Cashier kusajili matumizi ya duka
        can_manage = (
            request.user.is_superuser
            or request.user.is_staff
            or role in ["admin", "cashier","stoo"]
        )

        if not can_manage:
            messages.error(
                request,
                _("Huna mamlaka ya kusajili au kulipa matumizi."),
            )
            return redirect("matumizi")

        if action == "create":

            category = (
                request.POST.get(
                    "category"
                )
                or "Others"
            ).strip()

            maelezo = (
                request.POST.get(
                    "maelezo"
                )
                or ""
            ).strip()

            reference = (
                request.POST.get(
                    "reference"
                )
                or ""
            ).strip()

            kiasi = parse_decimal(
                request.POST.get("kiasi")
            )

            status = (
                request.POST.get(
                    "status"
                )
                or "PAID"
            ).strip().upper()

            valid_categories = {
                value
                for value, _label
                in Matumizi.CATEGORY_CHOICES
            }

            valid_statuses = {
                "PAID",
                "PENDING",
            }

            if category not in valid_categories:
                messages.error(
                    request,
                    _("Category ya matumizi si sahihi."),
                )
                return redirect("matumizi")

            if status not in valid_statuses:
                messages.error(
                    request,
                    _("Status ya matumizi si sahihi."),
                )
                return redirect("matumizi")

            if not maelezo:
                messages.error(
                    request,
                    _("Maelezo ya matumizi yanahitajika."),
                )
                return redirect("matumizi")

            if kiasi <= 0:
                messages.error(
                    request,
                    _("Kiasi lazima kiwe zaidi ya sifuri."),
                )
                return redirect("matumizi")

            matumizi = Matumizi.objects.create(
                duka=duka,
                category=category,
                maelezo=maelezo,
                reference=reference,
                kiasi=kiasi,
                status=status,
                created_by=request.user,
                paid_at=(
                    now
                    if status == "PAID"
                    else None
                ),
            )

            create_activity(
                request.user,
                (
                    f"Matumizi mapya yamesajiliwa: "
                    f"{matumizi.maelezo} - "
                    f"TZS {matumizi.kiasi:,.2f}"
                ),
                "matumizi",
            )

            messages.success(
                request,
                _("Matumizi yamesajiliwa kikamilifu."),
            )

            return redirect("matumizi")

        if action == "pay":

            matumizi_id = request.POST.get(
                "matumizi_id"
            )

            matumizi = get_object_or_404(
                Matumizi,
                pk=matumizi_id,
                duka=duka,
            )

            if matumizi.status == "PAID":
                messages.info(
                    request,
                    _("Matumizi haya tayari yameshalipwa."),
                )
                return redirect("matumizi")

            matumizi.status = "PAID"
            matumizi.paid_at = now

            matumizi.save(
                update_fields=[
                    "status",
                    "paid_at",
                ]
            )

            create_activity(
                request.user,
                (
                    f"Matumizi yamelipwa: "
                    f"{matumizi.maelezo} - "
                    f"TZS {matumizi.kiasi:,.2f}"
                ),
                "matumizi",
            )

            messages.success(
                request,
                _("Bili imelipwa na status imebadilishwa kuwa Paid."),
            )

            return redirect("matumizi")

        if action == "delete":
            # Deletion is intentionally restricted to superusers, matching
            # the delete control rendered by matumizi.html. Never trust the
            # visibility of a template button as the permission boundary.
            if not request.user.is_superuser:
                messages.error(
                    request,
                    _("Huna ruhusa ya kufuta rekodi za matumizi."),
                )
                return redirect("matumizi")

            matumizi_id = parse_positive_int(
                request.POST.get("matumizi_id")
            )
            if not matumizi_id:
                messages.error(
                    request,
                    _("Rekodi ya matumizi haijatambulika."),
                )
                return redirect("matumizi")

            # Scope the lookup to the active business and lock the row while
            # deleting it. This prevents cross-tenant deletion and concurrent
            # duplicate delete requests from operating on an unrelated row.
            with transaction.atomic():
                matumizi = get_object_or_404(
                    Matumizi.objects.select_for_update(),
                    pk=matumizi_id,
                    duka=duka,
                )

                deleted_summary = (
                    f"{matumizi.maelezo} - "
                    f"TZS {matumizi.kiasi:,.2f} "
                    f"({matumizi.category}, {matumizi.status})"
                )
                matumizi.delete()

                create_activity(
                    request.user,
                    f"Matumizi yamefutwa: {deleted_summary}",
                    "matumizi",
                )

            messages.success(
                request,
                _("Rekodi ya matumizi imefutwa kikamilifu."),
            )
            return redirect("matumizi")

        messages.error(
            request,
            _("Action ya matumizi haijulikani."),
        )

        return redirect("matumizi")

    query = (
        request.GET.get("q")
        or ""
    ).strip()

    status_filter = (
        request.GET.get("status")
        or ""
    ).strip().upper()

    matumizi_qs = (
        Matumizi.objects
        .select_related("created_by")
        .all()
    )

    if query:
        matumizi_qs = matumizi_qs.filter(
            Q(category__icontains=query)
            | Q(
                maelezo__icontains=query
            )
            | Q(
                reference__icontains=query
            )
            | Q(
                created_by__username__icontains=query
            )
        )

    if status_filter in {
        "PAID",
        "PENDING",
    }:
        matumizi_qs = matumizi_qs.filter(
            status=status_filter
        )

    all_expenses = Matumizi.objects.all()

    today_qs = all_expenses.filter(
        created_at__gte=start_today,
        created_at__lt=(
            start_today
            + timedelta(days=1)
        ),
    )

    monthly_qs = all_expenses.filter(
        created_at__gte=start_month,
        created_at__lt=start_next_month,
    )

    pending_qs = all_expenses.filter(
        status="PENDING"
    )

    today_total = (
        today_qs.aggregate(
            total=Sum("kiasi")
        )["total"]
        or Decimal("0.00")
    )

    monthly_total = (
        monthly_qs.aggregate(
            total=Sum("kiasi")
        )["total"]
        or Decimal("0.00")
    )

    pending_total = (
        pending_qs.aggregate(
            total=Sum("kiasi")
        )["total"]
        or Decimal("0.00")
    )

    largest_expense = (
        monthly_qs
        .order_by(
            "-kiasi",
            "-created_at",
        )
        .first()
    )

    context = {
        "title": "Usimamizi wa Matumizi",
        "matumizi": matumizi_qs[:200],
        "query": query,
        "status_filter": status_filter,
        "today_total": today_total,
        "monthly_total": monthly_total,
        "pending_total": pending_total,
        "largest_expense": largest_expense,
        "expense_categories": (
            Matumizi.CATEGORY_CHOICES
        ),
        "now": now,
    }

    return render(
        request,
        "matumizi.html",
        context,
    )


# =========================================================
# 6. RIPOTI & UCHAMBUZI
# =========================================================


def _daily_report_data(duka, report_date):
    """Build one authoritative, product-level operational report for a business day."""
    sales_qs = (
        Mauzo.objects
        .filter(tarehe_ya_mauzo__date=report_date)
        .select_related("bidhaa", "muuzaji", "mteja")
    )
    if duka:
        sales_qs = sales_qs.filter(duka=duka)

    sales_rows = []
    sales_product = {}
    for sale in sales_qs.order_by("tarehe_ya_mauzo", "id"):
        key = sale.bidhaa_id
        row = sales_product.setdefault(
            key,
            {
                "name": sale.bidhaa.jina_la_bidhaa,
                "quantity": 0,
                "sales": Decimal("0"),
                "cogs": Decimal("0"),
                "profit": Decimal("0"),
            },
        )
        qty = int(sale.idadi or 0)
        amount = Decimal(sale.jumla_pesa_iliyopokelewa or 0)
        # SURGERY FIX: Tumia Historical Cost kwenye Daily Report
        historical_cost = sale.bei_ya_kununulia_stoo or sale.bidhaa.bei_ya_kununulia or Decimal("0.00")
        cogs = historical_cost * qty
        row["quantity"] += qty
        row["sales"] += amount
        row["cogs"] += cogs
        row["profit"] += amount - cogs
        local = timezone.localtime(sale.tarehe_ya_mauzo)
        sales_rows.append(
            {
                "time": local.strftime("%H:%M"),
                "invoice": sale.namba_ya_invoice or f"INV-{sale.id:06d}",
                "product": sale.bidhaa.jina_la_bidhaa,
                "quantity": qty,
                "amount": amount,
                "user": sale.muuzaji.username if sale.muuzaji else "Mfumo",
            }
        )
    product_rows = sorted(
        sales_product.values(),
        key=lambda x: (-x["quantity"], x["name"].lower()),
    )
    gross_sales = sum((x["sales"] for x in product_rows), Decimal("0"))
    cogs = sum((x["cogs"] for x in product_rows), Decimal("0"))
    profit = sum((x["profit"] for x in product_rows), Decimal("0"))

    expenses_qs = Matumizi.objects.filter(created_at__date=report_date)
    if duka:
        expenses_qs = expenses_qs.filter(duka=duka)
    expense_rows = [
        {
            "time": timezone.localtime(x.created_at).strftime("%H:%M"),
            "category": x.category,
            "description": x.maelezo,
            "amount": Decimal(x.kiasi or 0),
            "user": x.created_by.username if x.created_by else "Mfumo",
        }
        for x in expenses_qs.order_by("created_at")
    ]
    expenses_total = sum((x["amount"] for x in expense_rows), Decimal("0"))

    movement_qs = (
        StockMovement.objects
        .filter(created_at__date=report_date)
        .select_related("bidhaa", "actor", "location", "from_location", "to_location", "transfer")
    )
    if duka:
        movement_qs = movement_qs.filter(duka=duka)

    movements = []
    touched_product_ids = set(sales_product.keys())
    transfer_map = {}
    for m in movement_qs.order_by("created_at", "id"):
        touched_product_ids.add(m.bidhaa_id)
        local = timezone.localtime(m.created_at)
        if m.movement_type == "TRANSFER":
            detail = f"{m.from_location.jina if m.from_location else '-'} → {m.to_location.jina if m.to_location else '-'} · {m.quantity}"
            if m.reference not in transfer_map:
                transfer_map[m.reference] = {
                    "time": local.strftime("%H:%M"),
                    "reference": m.reference,
                    "from": m.from_location.jina if m.from_location else "-",
                    "to": m.to_location.jina if m.to_location else "-",
                    "reason": m.reason or "",
                    "user": m.actor.username if m.actor else "Mfumo",
                    "items": [],
                }
            transfer_map[m.reference]["items"].append(
                {"product": m.bidhaa.jina_la_bidhaa, "quantity": int(m.quantity or 0)}
            )
        else:
            detail = f"{m.location.jina if m.location else '-'} · {m.quantity}"
        movements.append(
            {
                "time": local.strftime("%H:%M"),
                "type": dict(StockMovement.TYPE_CHOICES).get(m.movement_type, m.movement_type),
                "product": m.bidhaa.jina_la_bidhaa,
                "detail": detail,
                "reason": m.reason,
                "reference": m.reference,
                "user": m.actor.username if m.actor else "Mfumo",
            }
        )

    transfer_rows = list(transfer_map.values())
    stock_in_rows = [m for m in movements if m["type"] == "Stock In"]
    adjustment_rows = [m for m in movements if m["type"] in {"Adjustment", "Damage", "Stock Take"}]
    stock_in_count = len(stock_in_rows)
    adjustment_count = len(adjustment_rows)

    closing_stock_rows = []
    if duka:
        store_location, shop_location = ensure_inventory_locations(duka)
        if store_location and shop_location and touched_product_ids:
            products = (
                Bidhaa.objects
                .filter(id__in=touched_product_ids)
                .order_by("jina_la_bidhaa")
            )
            store_map = {
                x.bidhaa_id: int(x.quantity or 0)
                for x in ProductStock.objects.filter(location=store_location, bidhaa_id__in=touched_product_ids)
            }
            shop_map = {
                x.bidhaa_id: int(x.quantity or 0)
                for x in ProductStock.objects.filter(location=shop_location, bidhaa_id__in=touched_product_ids)
            }
            for product in products:
                store_qty = store_map.get(product.id, 0)
                shop_qty = shop_map.get(product.id, 0)
                closing_stock_rows.append(
                    {
                        "name": product.jina_la_bidhaa,
                        "store": store_qty,
                        "shop": shop_qty,
                        "total": store_qty + shop_qty,
                    }
                )

    transfer_count = len(transfer_rows)
    total_items = sum(x["quantity"] for x in product_rows)
    return {
        "date": report_date,
        "product_rows": product_rows,
        "sales_rows": sales_rows,
        "gross_sales": gross_sales,
        "cogs": cogs,
        "profit": profit,
        "expense_rows": expense_rows,
        "expenses_total": expenses_total,
        "balance": gross_sales - expenses_total,
        "movements": movements,
        "transfer_rows": transfer_rows,
        "stock_in_rows": stock_in_rows,
        "adjustment_rows": adjustment_rows,
        "closing_stock_rows": closing_stock_rows,
        "transfer_count": transfer_count,
        "stock_in_count": stock_in_count,
        "adjustment_count": adjustment_count,
        "total_items": total_items,
        "sales_transactions": sales_qs.count(),
    }


def _daily_whatsapp_message(report, store_name, kind="full"):
    d = report["date"].strftime("%d %b %Y")
    lines = []
    if kind == "morning":
        lines += [
            _("TRADECORE — HABARI ZA ASUBUHI"),
            store_name or "TradeCore",
            f"{_('Taarifa ya')} {d}",
            "",
            _("MAUZO YA JANA"),
            f"• {_('Items')}: {report['total_items']}",
            f"• {_('Mauzo')}: TZS {report['gross_sales']:,.0f}",
            f"• {_('Faida')}: TZS {report['profit']:,.0f}",
            f"• {_('Matumizi')}: TZS {report['expenses_total']:,.0f}",
            f"• {_('Bakio ya Mauzo − Matumizi')}: TZS {report['balance']:,.0f}",
            "",
            _("BIDHAA ZILIZOUZWA"),
        ]
        if report["product_rows"]:
            for x in report["product_rows"]:
                lines.append(f"• {x['name']} × {x['quantity']} — TZS {x['sales']:,.0f} — {_('Faida')} TZS {x['profit']:,.0f}")
        else:
            lines.append(_("• Hakuna bidhaa iliyouzwa."))
        lines += [
            "",
            f"{_('Mizigo iliyoingia')}: {report['stock_in_count']}",
            f"{_('Uhamisho')}: {report['transfer_count']}",
            f"{_('Marekebisho na ukaguzi')}: {report['adjustment_count']}",
            "",
            _("Ripoti kamili: PDF"),
        ]
    else:
        lines += [
            _("TRADECORE — FULL DAILY REPORT"),
            store_name or "TradeCore",
            f"{_('Tarehe')}: {d}",
            "",
            _("1. MAUZO — PRODUCT DETAIL"),
        ]
        if report["product_rows"]:
            for x in report["product_rows"]:
                lines.append(f"• {x['name']} × {x['quantity']} | {_('Mauzo')} TZS {x['sales']:,.0f} | COGS TZS {x['cogs']:,.0f} | {_('Faida')} TZS {x['profit']:,.0f}")
        else:
            lines.append(_("• Hakuna bidhaa iliyouzwa siku hii."))
        lines += [
            f"{_('Jumla ya bidhaa')}: {report['total_items']}",
            f"{_('Jumla ya mauzo')}: TZS {report['gross_sales']:,.0f}",
            f"{_('Jumla ya gharama ya bidhaa zilizouzwa')}: TZS {report['cogs']:,.0f}",
            f"{_('Jumla ya faida')}: TZS {report['profit']:,.0f}",
            "",
            _("2. SALES TRANSACTIONS"),
        ]
        if report["sales_rows"]:
            for x in report["sales_rows"]:
                lines.append(f"• {x['time']} | {x['invoice']} | {x['product']} × {x['quantity']} | TZS {x['amount']:,.0f} | {x['user']}")
        else:
            lines.append(_("• Hakuna invoice/line ya mauzo."))
        lines += ["", _("3. STOCK IN")]
        if report["stock_in_rows"]:
            for m in report["stock_in_rows"]:
                lines.append(f"• {m['time']} | {m['product']} | {m['detail']} | {m['reference']} | {m['user']} | {m['reason'] or '—'}")
        else:
            lines.append(_("• Hakuna Stock In."))
        lines += ["", _("4. TRANSFERS")]
        if report["transfer_rows"]:
            for t in report["transfer_rows"]:
                lines.append(f"• {t['time']} | {t['reference']} | {t['from']} → {t['to']} | {t['reason'] or '—'} | By {t['user']}")
                for item in t["items"]:
                    lines.append(f"   - {item['product']} × {item['quantity']}")
        else:
            lines.append(_("• Hakuna transfer."))
        lines += ["", _("5. RETURNS / DAMAGE / ADJUSTMENTS")]
        detail_rows = [m for m in report["movements"] if m["type"] in {"Return", "Damage", "Adjustment", "Stock Take"}]
        if detail_rows:
            for m in detail_rows:
                lines.append(f"• {m['time']} | {_(m['type'])} | {m['product']} | {m['detail']} | {m['reference']} | {m['user']} | {m['reason'] or '—'}")
        else:
            lines.append(_("• Hakuna return/damage/adjustment."))
        lines += ["", _("6. MATUMIZI")]
        if report["expense_rows"]:
            for e in report["expense_rows"]:
                lines.append(f"• {e['time']} | {e['category']} | {e['description']} | TZS {e['amount']:,.0f} | {e['user']}")
        else:
            lines.append(_("• Hakuna matumizi yaliyorekodiwa."))
        lines += [
            f"{_('Jumla ya matumizi')}: TZS {report['expenses_total']:,.0f}",
            "",
            _("7. CLOSING STOCK — PRODUCT ZILIZOGUSWA LEO"),
        ]
        if report["closing_stock_rows"]:
            for x in report["closing_stock_rows"]:
                lines.append(f"• {x['name']} | Store {x['store']} | {_('Duka')} {x['shop']} | Total {x['total']}")
        else:
            lines.append(_("• Hakuna stock position ya bidhaa zilizoguswa leo."))
        lines += [
            "",
            _("8. MUHTASARI WA FEDHA"),
            f"• {_('Mauzo')}: TZS {report['gross_sales']:,.0f}",
            f"• COGS: TZS {report['cogs']:,.0f}",
            f"• {_('Faida')}: TZS {report['profit']:,.0f}",
            f"• {_('Matumizi')}: TZS {report['expenses_total']:,.0f}",
            f"• {_('Bakio ya Mauzo − Matumizi')}: TZS {report['balance']:,.0f}",
        ]
    return "\n".join(lines)


def _build_daily_report_pdf(duka, report_date):
    """Render the authoritative daily report as a PDF byte string."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.units import mm

    report = _daily_report_data(duka, report_date)
    store_name = getattr(duka, "jina_la_duka", None) or "TradeCore"
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"TradeCore Daily Report {report_date}",
    )
    styles = getSampleStyleSheet()
    title = ParagraphStyle(
        "TCTitle",
        parent=styles["Title"],
        fontSize=18,
        leading=21,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#5b21b6"),
    )
    sub = ParagraphStyle(
        "TCSub",
        parent=styles["Normal"],
        fontSize=8,
        textColor=colors.HexColor("#6b7280"),
        alignment=TA_CENTER,
    )
    h = ParagraphStyle(
        "TCH",
        parent=styles["Heading2"],
        fontSize=10,
        leading=12,
        textColor=colors.HexColor("#5b21b6"),
        spaceBefore=8,
        spaceAfter=5,
    )
    story = [
        Paragraph("TRADECORE", title),
        Paragraph(_("Full Daily Business Report"), sub),
        Paragraph(f"{store_name} · {report_date.strftime('%d %b %Y')}", sub),
        Spacer(1, 7 * mm),
    ]

    summary = [
        [_("Metric"), _("Value")],
        [_("Sales"), f"TZS {report['gross_sales']:,.0f}"],
        [_("Items"), str(report["total_items"])],
        [_("COGS"), f"TZS {report['cogs']:,.0f}"],
        [_("Profit"), f"TZS {report['profit']:,.0f}"],
        [_("Expenses"), f"TZS {report['expenses_total']:,.0f}"],
        [_("Balance"), f"TZS {report['balance']:,.0f}"],
    ]
    t = Table(summary, colWidths=[65 * mm, 65 * mm])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ede9fe")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#4c1d95")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#e5e7eb")),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [t, Spacer(1, 5 * mm), Paragraph(_("1. PRODUCTS SOLD"), h)]

    sales = [[_("Product"), _("Qty"), _("Sales"), _("Profit")]] + [
        [x["name"], x["quantity"], f"TZS {x['sales']:,.0f}", f"TZS {x['profit']:,.0f}"]
        for x in report["product_rows"]
    ]
    if len(sales) == 1:
        sales.append([_("Hakuna bidhaa iliyouzwa"), "0", "TZS 0", "TZS 0"])
    t = Table(sales, colWidths=[72 * mm, 18 * mm, 40 * mm, 40 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f0f7")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(t)

    story += [Spacer(1, 5 * mm), Paragraph(_("2. STOCK MOVEMENTS"), h)]
    mv = [[_("Time"), _("Type"), _("Product"), _("Detail"), _("User")]] + [
        [
            m["time"],
            m["type"],
            m["product"],
            m["detail"] + (f" | {m['reason']}" if m["reason"] else ""),
            m["user"],
        ]
        for m in report["movements"]
    ]
    if len(mv) == 1:
        mv.append(["—", "—", "—", _("Hakuna stock movement"), "—"])
    t = Table(mv, colWidths=[15 * mm, 28 * mm, 45 * mm, 65 * mm, 25 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f0f7")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 6.3),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t)

    story += [Spacer(1, 5 * mm), Paragraph(_("3. TRANSFERS"), h)]
    transfer_rows = [[_("Time"), _("Ref"), _("From"), _("To"), _("Product"), _("Qty"), _("Reason")]]
    for tr in report["transfer_rows"]:
        for item in tr["items"]:
            transfer_rows.append([
                tr["time"], tr["reference"], tr["from"], tr["to"],
                item["product"], str(item["quantity"]), tr["reason"] or "—",
            ])
    if len(transfer_rows) == 1:
        transfer_rows.append(["—", "—", "—", "—", _("Hakuna transfer"), "0", "—"])
    t = Table(
        transfer_rows,
        colWidths=[14 * mm, 23 * mm, 27 * mm, 27 * mm, 47 * mm, 14 * mm, 30 * mm],
        repeatRows=1,
    )
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f0f7")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 6.1),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t)

    story += [Spacer(1, 5 * mm), Paragraph(_("4. CLOSING STOCK"), h)]
    closing = [[_("Product"), _("Store"), _("Duka"), _("Total")]] + [
        [x["name"], str(x["store"]), str(x["shop"]), str(x["total"])]
        for x in report["closing_stock_rows"]
    ]
    if len(closing) == 1:
        closing.append([_("Hakuna stock position"), "0", "0", "0"])
    t = Table(closing, colWidths=[100 * mm, 24 * mm, 24 * mm, 24 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f0f7")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 6.5),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t)

    story += [Spacer(1, 5 * mm), Paragraph(_("5. EXPENSES"), h)]
    ex = [[_("Time"), _("Category"), _("Description"), _("Amount"), _("User")]] + [
        [e["time"], e["category"], e["description"], f"TZS {e['amount']:,.0f}", e["user"]]
        for e in report["expense_rows"]
    ]
    if len(ex) == 1:
        ex.append(["—", "—", _("Hakuna matumizi yaliyorekodiwa"), "TZS 0", "—"])
    t = Table(ex, colWidths=[15 * mm, 30 * mm, 70 * mm, 32 * mm, 28 * mm], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f0f7")),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#e5e7eb")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 6.5),
        ("ALIGN", (3, 1), (3, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t)

    doc.build(story)
    buf.seek(0)
    return buf.getvalue()


def _make_daily_report_token(duka, report_date):
    payload = {"duka_id": duka.pk, "date": report_date.isoformat()}
    return signing.TimestampSigner(salt="tradecore-daily-report").sign_object(payload)


@login_required(login_url="login")
def daily_report_view(request):
    denied = require_roles(request, "admin")
    if denied:
        return denied
    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("dashboard")
    date_raw = (request.GET.get("date") or "").strip()
    try:
        report_date = timezone.datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else timezone.localdate()
    except ValueError:
        report_date = timezone.localdate()
    report = _daily_report_data(duka, report_date)
    store_name = getattr(duka, "jina_la_duka", None) or "TradeCore"
    return render(
        request,
        "daily_report.html",
        {
            "title": "Daily Business Report",
            "store": store_name,
            "report": report,
            "whatsapp_message": _daily_whatsapp_message(report, store_name, "full"),
            "morning_message": _daily_whatsapp_message(report, store_name, "morning"),
        },
    )


@login_required(login_url="login")
def daily_report_pdf(request):
    denied = require_roles(request, "admin")
    if denied:
        return denied
    duka = get_store_profile(request)
    if duka is None:
        return HttpResponse(_("Biashara ya mtumiaji haijapatikana."), status=400)
    raw = (request.GET.get("date") or "").strip()
    try:
        report_date = timezone.datetime.strptime(raw, "%Y-%m-%d").date() if raw else timezone.localdate()
    except ValueError:
        report_date = timezone.localdate()
    pdf_bytes = _build_daily_report_pdf(duka, report_date)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="TradeCore_Daily_Report_{report_date.isoformat()}.pdf"'
    return response


@require_GET
def daily_report_pdf_public(request, token):
    signer = signing.TimestampSigner(salt="tradecore-daily-report")
    try:
        payload = signer.unsign_object(token, max_age=settings.TRADECORE_REPORT_TOKEN_MAX_AGE)
    except SignatureExpired:
        return HttpResponse(_("Kiungo cha ripoti kimekwisha muda. Omba report mpya."), status=410)
    except BadSignature:
        return HttpResponse(_("Kiungo cha ripoti si sahihi."), status=404)

    if not isinstance(payload, dict) or "duka_id" not in payload or "date" not in payload:
        return HttpResponse(_("Kiungo cha ripoti si sahihi."), status=404)

    try:
        report_date = timezone.datetime.strptime(str(payload["date"]), "%Y-%m-%d").date()
        duka = Duka.objects.select_related("mwenye_duka").get(pk=int(payload["duka_id"]))
    except (ValueError, TypeError, Duka.DoesNotExist):
        return HttpResponse(_("Ripoti haijapatikana."), status=404)

    tenant_token = set_current_duka_id(duka.pk)
    try:
        pdf_bytes = _build_daily_report_pdf(duka, report_date)
    finally:
        reset_current_duka(tenant_token)

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="TradeCore_Daily_Report_{report_date.isoformat()}.pdf"'
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@login_required(login_url="login")
def ripoti_view(request):
    denied = require_roles(request, "admin")
    if denied:
        return denied

    now = timezone.localtime(
        timezone.now()
    )

    role = get_profile_role(
        request.user
    )

    # Ripoti za kifedha ni za management.
    if role != "admin" and not request.user.is_superuser:
        messages.error(
            request,
            _("Huna ruhusa ya kuona ripoti za kifedha."),
        )
        return redirect("dashboard")

    period = (
        request.GET.get("period")
        or "month"
    ).lower()

    if period not in {
        "week",
        "month",
        "year",
    }:
        period = "month"

    today = now.date()

    # -----------------------------------------------------
    # PERIOD RANGE
    # -----------------------------------------------------

    if period == "week":
        start_date = (
            today
            - timedelta(days=6)
        )
        end_date = today

    elif period == "year":
        start_date = today.replace(
            month=1,
            day=1,
        )
        end_date = today.replace(
            month=12,
            day=31,
        )

    else:
        start_date = today.replace(
            day=1
        )

        if start_date.month == 12:
            next_month = start_date.replace(
                year=start_date.year + 1,
                month=1,
                day=1,
            )
        else:
            next_month = start_date.replace(
                month=start_date.month + 1,
                day=1,
            )

        end_date = (
            next_month
            - timedelta(days=1)
        )

    # -----------------------------------------------------
    # SALES
    # -----------------------------------------------------

    sales_qs = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date__gte=start_date,
            tarehe_ya_mauzo__date__lte=end_date,
        )
        .select_related(
            "bidhaa",
            "mteja",
            "muuzaji",
        )
    )

    # -----------------------------------------------------
    # APPROVED RETURNS / REFUNDS
    # -----------------------------------------------------

    approved_returns = (
        SaleReturn.objects
        .filter(
            status="APPROVED",
            sale__tarehe_ya_mauzo__date__gte=start_date,
            sale__tarehe_ya_mauzo__date__lte=end_date,
        )
        .select_related(
            "sale",
            "sale__bidhaa",
        )
    )

    refund_total = (
        approved_returns.aggregate(
            total=Sum(
                "refund_amount"
            )
        )["total"]
        or Decimal("0.00")
    )

    # -----------------------------------------------------
    # GROSS SALES
    # Formula:
    # SUM(Selling Price × Quantity)
    # -----------------------------------------------------

    gross_sales = (
        sales_qs.aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("bei_ya_kuuzia_stoo")
                    * F("idadi"),
                    output_field=DecimalField(
                        max_digits=14,
                        decimal_places=2,
                    ),
                )
            )
        )["total"]
        or Decimal("0.00")
    )

    # -----------------------------------------------------
    # RECORDED SALES
    # -----------------------------------------------------

    recorded_sales = (
        sales_qs.aggregate(
            total=Sum(
                "jumla_pesa_iliyopokelewa"
            )
        )["total"]
        or Decimal("0.00")
    )

    # -----------------------------------------------------
    # NET SALES
    # Formula:
    # Recorded Sales - Approved Refunds
    # -----------------------------------------------------

    net_sales = (
        recorded_sales
        - refund_total
    )

    # -----------------------------------------------------
    # COGS BEFORE RETURNS
    # Formula:
    # Purchase Price × Sold Quantity
    # -----------------------------------------------------

    cogs_before_returns = (
        sales_qs.annotate(
            # SURGERY FIX: Tumia Coalesce kuhakikisha inapata Historical Cost kwanza, akikosa anavuta Live Price (Kwa data za zamani)
            actual_cogs=Coalesce(F("bei_ya_kununulia_stoo"), F("bidhaa__bei_ya_kununulia"))
        ).aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("actual_cogs") * F("idadi"),
                    output_field=DecimalField(
                        max_digits=14,
                        decimal_places=2,
                    ),
                )
            )
        )["total"]
        or Decimal("0.00")
    )

    # -----------------------------------------------------
    # COGS OF RETURNED GOODS
    # -----------------------------------------------------

    return_cogs = (
        approved_returns.annotate(
            # SURGERY FIX: Hapa napo tunatumia Historical cost kwa bidhaa zilizorudishwa
            actual_return_cogs=Coalesce(F("sale__bei_ya_kununulia_stoo"), F("sale__bidhaa__bei_ya_kununulia"))
        ).aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("actual_return_cogs") * F("quantity_returned"),
                    output_field=DecimalField(
                        max_digits=14,
                        decimal_places=2,
                    ),
                )
            )
        )["total"]
        or Decimal("0.00")
    )

    # Net COGS after returned goods
    cogs = (
        cogs_before_returns
        - return_cogs
    )

    # -----------------------------------------------------
    # EXPENSES
    # -----------------------------------------------------

    expenses_qs = (
        Matumizi.objects
        .filter(
            created_at__date__gte=start_date,
            created_at__date__lte=end_date,
        )
    )

    total_expenses = (
        expenses_qs.aggregate(
            total=Sum("kiasi")
        )["total"]
        or Decimal("0.00")
    )

    # -----------------------------------------------------
    # NET PROFIT
    # Formula:
    # Net Sales - Net COGS - Expenses
    # -----------------------------------------------------

    net_profit = (
        net_sales
        - cogs
        - total_expenses
    )

    # -----------------------------------------------------
    # SALES CHART
    # -----------------------------------------------------

    chart_labels = []
    chart_values = []

    if period == "year":

        rows = (
            sales_qs
            .values(
                "tarehe_ya_mauzo__month"
            )
            .annotate(
                total=Sum(
                    "jumla_pesa_iliyopokelewa"
                )
            )
            .order_by(
                "tarehe_ya_mauzo__month"
            )
        )

        monthly = {
            row[
                "tarehe_ya_mauzo__month"
            ]: float(
                row["total"] or 0
            )
            for row in rows
        }

        for month in range(1, 13):

            label = timezone.datetime(
                today.year,
                month,
                1,
            ).strftime("%b")

            chart_labels.append(
                label
            )

            chart_values.append(
                monthly.get(
                    month,
                    0,
                )
            )

    else:

        rows = (
            sales_qs
            .values(
                "tarehe_ya_mauzo__date"
            )
            .annotate(
                total=Sum(
                    "jumla_pesa_iliyopokelewa"
                )
            )
            .order_by(
                "tarehe_ya_mauzo__date"
            )
        )

        daily = {
            row[
                "tarehe_ya_mauzo__date"
            ]: float(
                row["total"] or 0
            )
            for row in rows
        }

        current = start_date

        while current <= end_date:

            chart_labels.append(
                current.strftime(
                    "%d %b"
                )
            )

            chart_values.append(
                daily.get(
                    current,
                    0,
                )
            )

            current += timedelta(
                days=1
            )

    sales_chart_data = {
        "labels": chart_labels,
        "values": chart_values,
    }

    # -----------------------------------------------------
    # CASH FLOW
    # -----------------------------------------------------

    payment_rows = (
        sales_qs
        .values(
            "njia_ya_malipo"
        )
        .annotate(
            total=Sum(
                "jumla_pesa_iliyopokelewa"
            )
        )
        .order_by("-total")
    )

    cashflow_data = {
        "labels": [
            row[
                "njia_ya_malipo"
            ]
            for row in payment_rows
        ],
        "values": [
            float(
                row["total"] or 0
            )
            for row in payment_rows
        ],
    }

    # -----------------------------------------------------
    # TRENDING PRODUCTS
    # -----------------------------------------------------

    week_start = (
        today
        - timedelta(days=6)
    )

    week_trending = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date__gte=week_start,
            tarehe_ya_mauzo__date__lte=today,
        )
        .values(
            "bidhaa__jina_la_bidhaa"
        )
        .annotate(
            quantity=Sum(
                "idadi"
            )
        )
        .order_by(
            "-quantity",
            "bidhaa__jina_la_bidhaa",
        )[:3]
    )

    month_trending = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__year=today.year,
            tarehe_ya_mauzo__month=today.month,
        )
        .values(
            "bidhaa__jina_la_bidhaa"
        )
        .annotate(
            quantity=Sum(
                "idadi"
            )
        )
        .order_by(
            "-quantity",
            "bidhaa__jina_la_bidhaa",
        )[:3]
    )

    def _serialize_trending(rows):
        return [
            {
                "name": row["bidhaa__jina_la_bidhaa"],
                "quantity": int(row["quantity"] or 0),
            }
            for row in rows
        ]

    trending_data = {
        "week": _serialize_trending(week_trending),
        "month": _serialize_trending(month_trending),
    }

    # -----------------------------------------------------
    # CUSTOMER DAILY REPORT
    # -----------------------------------------------------

    customer_daily_report = []

    today_sales = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date=today
        )
        .select_related(
            "mteja",
            "bidhaa",
        )
        .order_by(
            "-tarehe_ya_mauzo"
        )
    )

    for sale in today_sales:

        local_time = timezone.localtime(
            sale.tarehe_ya_mauzo
        )

        customer_daily_report.append({
            "customer": (
                sale.mteja.majina_kamili
                if sale.mteja
                else "Walk-in Customer"
            ),
            "day": local_time.strftime("%A"), # Inaleta jina la siku (Mf. Monday)
            "date": local_time.strftime("%d %b %Y"), # Inaleta tarehe (Mf. 26 Sep 2026)
            "time": local_time.strftime("%I:%M %p"), # Hii inaleta ule muda vizuri
            "product": (
                sale.bidhaa.jina_la_bidhaa
            ),
            "quantity": sale.idadi,
            "amount": float(
                sale.jumla_pesa_iliyopokelewa
                or 0
            ),
        })

    # -----------------------------------------------------
    # EMPLOYEE DAILY REPORT
    # -----------------------------------------------------

    employee_rows = (
        Mauzo.objects
        .filter(
            tarehe_ya_mauzo__date=today
        )
        .values(
            "muuzaji__username",
            "muuzaji__first_name",
            "muuzaji__last_name",
        )
        .annotate(
            transactions=Count("id"),
            total_sales=Sum(
                "jumla_pesa_iliyopokelewa"
            ),
        )
        .order_by(
            "-total_sales"
        )
    )

    employee_daily_report = []

    for row in employee_rows:

        full_name = (
            f'{row["muuzaji__first_name"] or ""} '
            f'{row["muuzaji__last_name"] or ""}'
        ).strip()

        employee_daily_report.append({
            "name": (
                full_name
                or row[
                    "muuzaji__username"
                ]
                or "Unknown"
            ),
            "transactions": int(
                row["transactions"] or 0
            ),
            "total_sales": float(
                row["total_sales"] or 0
            ),
        })

    # -----------------------------------------------------
    # CONTEXT
    # -----------------------------------------------------

    context = {
        "title": "Ripoti & Uchambuzi",
        "report_period": period,

        "gross_sales": gross_sales,
        "recorded_sales": recorded_sales,
        "refund_total": refund_total,
        "net_sales": net_sales,

        "cogs_before_returns": (
            cogs_before_returns
        ),
        "return_cogs": return_cogs,
        "cogs": cogs,

        "total_expenses": (
            total_expenses
        ),

        "net_profit": net_profit,

        "sales_chart_data": (
            sales_chart_data
        ),

        "cashflow_data": (
            cashflow_data
        ),

        "trending_data": (
            trending_data
        ),

        "customer_daily_report": (
            customer_daily_report
        ),

        "employee_daily_report": (
            employee_daily_report
        ),
    }

    return render(
        request,
        "ripoti.html",
        context,
    )


# =========================================================
# 7. MAWASILIANO
# =========================================================
# =========================================================
# 7. MAWASILIANO
# =========================================================

@login_required(login_url="login")
def ujumbe_view(request):
    disabled_response = _communications_feature_disabled_response()
    if disabled_response is not None:
        return disabled_response
    denied = require_roles(request, "admin")
    if denied:
        return denied

    # WATEJA WOTE KWA AJILI YA COMPOSER
    wateja_list = (
        Mteja.objects
        .all()
        .order_by("majina_kamili")
    )

    # SMS BALANCE
    sms_balance = 0

    try:
        vocha = VochaYaDuka.objects.first()

        if vocha:
            sms_balance = vocha.salio_la_sms

    except Exception:
        sms_balance = 0


    # COMMUNICATION HISTORY
    communication_history = []

    try:
        communication_history = (
            CommunicationLog.objects
            .select_related(
                "customer",
                "created_by",
            )
            .order_by("-created_at")[:20]
        )

    except Exception:
        # Ikiwa CommunicationLog bado haija-migrate,
        # page isi-crash.
        communication_history = []


    # DAILY REPORT STATUS / REAL COMMUNICATION & SALES STATS
    duka = get_store_profile(request)
    daily_report_settings, _ = DailyReportSettings.objects.get_or_create(duka=duka)
    daily_report_active = daily_report_settings.enabled
    today = timezone.localtime(timezone.now()).date()
    sales_today = Mauzo.objects.filter(tarehe_ya_mauzo__date=today)
    transaction_count_today = sales_today.values("namba_ya_invoice").distinct().count()
    items_sold_today = sales_today.aggregate(total=Sum("idadi"))["total"] or 0
    customers_today = sales_today.filter(mteja__isnull=False).values("mteja_id").distinct().count()
    payment_breakdown = {
        code: sales_today.filter(njia_ya_malipo=code).aggregate(total=Sum("jumla_pesa_iliyopokelewa"))["total"] or Decimal("0.00")
        for code, _label in Mauzo.PAYMENT_CHOICES
    }
    sales_by_staff = (
        sales_today.filter(muuzaji__isnull=False)
        .values("muuzaji__username")
        .annotate(total=Sum("jumla_pesa_iliyopokelewa"))
        .order_by("-total")[:5]
    )
    latest_transaction = sales_today.select_related("mteja", "bidhaa").order_by("-id").first()

    context = {
        "title": "Kituo cha Mawasiliano",
        "wateja_list": wateja_list,
        "sms_balance": sms_balance,
        "communication_history": communication_history,
        "daily_report_active": daily_report_active,
        "transaction_count_today": transaction_count_today,
        "items_sold_today": items_sold_today,
        "customers_today": customers_today,
        "payment_breakdown": payment_breakdown,
        "sales_by_staff": sales_by_staff,
        "latest_transaction": latest_transaction,
    }


    return render(
        request,
        "ujumbe.html",
        context,
    )



# =========================================================
# 8. PURCHASE REQUESTS + NOTIFICATIONS
# =========================================================

def _purchase_request_stock_snapshot(duka, products):
    """Capture current Store/Shop stock and the previous 30 days of receipts and sales."""
    products = list(products)
    product_ids = [product.pk for product in products]
    if not product_ids:
        return {}

    store_stock_map = {}
    shop_stock_map = {}
    if getattr(duka, "inventory_location_mode", False):
        store_location, shop_location = ensure_inventory_locations(duka)
        location_stocks = ProductStock.objects.filter(
            bidhaa__duka=duka,
            bidhaa_id__in=product_ids,
            location_id__in=[location.pk for location in (store_location, shop_location) if location],
        ).values_list("bidhaa_id", "location_id", "quantity")
        store_stock_map = {
            product_id: int(quantity or 0)
            for product_id, location_id, quantity in location_stocks
            if store_location and location_id == store_location.pk
        }
        shop_stock_map = {
            product_id: int(quantity or 0)
            for product_id, location_id, quantity in location_stocks
            if shop_location and location_id == shop_location.pk
        }
    else:
        store_stock_map = {product.pk: int(product.idadi_stoo or 0) for product in products}

    since = timezone.now() - timedelta(days=30)
    received_map = {
        row["bidhaa_id"]: int(row["total"] or 0)
        for row in MzigoUlioingia.objects.filter(
            duka=duka, bidhaa_id__in=product_ids, tarehe__gte=since
        ).values("bidhaa_id").annotate(total=Sum("quantity"))
    }
    sold_map = {
        row["bidhaa_id"]: int(row["total"] or 0)
        for row in Mauzo.objects.filter(
            duka=duka, bidhaa_id__in=product_ids, tarehe_ya_mauzo__gte=since
        ).values("bidhaa_id").annotate(total=Sum("idadi"))
    }
    return {
        product_id: {
            "store_stock": store_stock_map.get(product_id, 0),
            "shop_stock": shop_stock_map.get(product_id, 0),
            "received_last_30_days": received_map.get(product_id, 0),
            "sold_last_30_days": sold_map.get(product_id, 0),
        }
        for product_id in product_ids
    }


def _notify_purchase_request_reviewers(purchase_request, requester, duka):
    reviewers = (
        User.objects.filter(profile__duka=duka, is_active=True)
        .filter(Q(is_superuser=True) | Q(is_staff=True) | Q(profile__ni_admin=True))
        .exclude(pk=requester.pk)
        .distinct()
    )
    review_url = f"{reverse('dashboard')}?purchase_request={purchase_request.pk}"
    Notification.objects.bulk_create([
        Notification(
            recipient=user,
            title="Purchase Request Mpya",
            message=f"{requester.username} ametuma {purchase_request.display_number} kwa ajili ya mapitio.",
            notification_type="PURCHASE_REQUEST",
            purchase_request=purchase_request,
            link_url=review_url,
        )
        for user in reviewers
    ])


def _purchase_request_json(purchase_request):
    items = []
    for item in purchase_request.items.select_related("bidhaa", "bidhaa__kategoria").all():
        product = item.bidhaa
        items.append({
            "id": product.pk,
            "name": product.jina_la_bidhaa,
            "barcode": product.barcode or "",
            "category": product.kategoria.jina if product.kategoria_id else "",
            "quantity": item.quantity,
            "current_stock": item.current_stock,
            "store_stock": item.store_stock,
            "shop_stock": item.shop_stock,
            "received_last_30_days": item.received_last_30_days,
            "sold_last_30_days": item.sold_last_30_days,
            "unit_price": str(item.unit_price),
            "total": str(item.total_amount),
        })
    return {
        "id": purchase_request.pk,
        "number": purchase_request.display_number,
        "status": purchase_request.status,
        "supplier": purchase_request.supplier_name,
        "phone": purchase_request.supplier_phone,
        "delivery_date": purchase_request.requested_delivery_date.isoformat() if purchase_request.requested_delivery_date else "",
        "notes": purchase_request.notes or "",
        "reviewer_note": purchase_request.reviewer_note or "",
        "requested_by": (
            purchase_request.requested_by.get_full_name().strip()
            or purchase_request.requested_by.username
            if purchase_request.requested_by else ""
        ),
        "created_at": timezone.localtime(purchase_request.created_at).isoformat(),
        "items": items,
    }


def _find_recent_matching_supplier_request(duka, requester, supplier, phone, delivery_date, notes, quantities_by_id):
    """Return an identical request sent moments ago so a lost reply cannot duplicate it."""
    cutoff = timezone.now() - timedelta(seconds=90)
    candidates = (
        PurchaseRequest.objects.filter(
            duka=duka,
            requested_by=requester,
            supplier_name=supplier,
            supplier_phone=phone,
            requested_delivery_date=delivery_date,
            status="PENDING",
            created_at__gte=cutoff,
        )
        .prefetch_related("items")
        .order_by("-created_at", "-pk")
    )
    expected = {int(product_id): int(quantity) for product_id, quantity in quantities_by_id.items()}
    normalized_notes = (notes or "").strip() or None
    for candidate in candidates:
        if (candidate.notes or None) != normalized_notes:
            continue
        existing = {item.bidhaa_id: item.quantity for item in candidate.items.all()}
        if existing == expected:
            return candidate
    return None


@login_required(login_url="login")
def purchase_request_comparison(request):
    if request.method != "GET":
        return JsonResponse({"ok": False, "message": _("Njia ya ombi si sahihi.")}, status=405)
    if not is_storekeeper_for_orders(request.user) and get_profile_role(request.user) != "admin" and not request.user.is_superuser:
        return JsonResponse({"ok": False, "message": _("Huna ruhusa ya kuona ulinganisho wa stock.")}, status=403)
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara haijatambulika.")}, status=403)
    raw_ids = (request.GET.get("ids") or "").split(",")
    try:
        product_ids = list(dict.fromkeys(int(value) for value in raw_ids if value.strip()))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "message": _("Orodha ya bidhaa si sahihi.")}, status=400)
    if not product_ids or len(product_ids) > 1000:
        return JsonResponse({"ok": False, "message": _("Chagua bidhaa 1 hadi 1,000.")}, status=400)
    products = list(Bidhaa.objects.filter(duka=duka, pk__in=product_ids))
    snapshots = _purchase_request_stock_snapshot(duka, products)
    return JsonResponse({"ok": True, "snapshots": snapshots, "as_of": timezone.now().isoformat()})


@login_required(login_url="login")
def purchase_request_detail(request, request_id):
    if request.method != "GET":
        return JsonResponse({"ok": False, "message": _("Njia ya ombi si sahihi.")}, status=405)
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara haijatambulika.")}, status=403)
    can_review = (
        get_profile_role(request.user) == "admin"
        or request.user.is_staff
        or request.user.is_superuser
    )
    can_view_pending = can_review or get_profile_role(request.user) not in {"cashier", "stoo"}
    request_query = PurchaseRequest.objects.prefetch_related("items__bidhaa", "items__bidhaa__kategoria")
    if can_view_pending:
        purchase_request = get_object_or_404(
            request_query,
            pk=request_id,
            duka=duka,
            supplier_name__gt="",
        )
    else:
        purchase_request = get_object_or_404(
            request_query,
            pk=request_id,
            duka=duka,
            requested_by=request.user,
            status__in=["APPROVED", "CHANGES_REQUESTED"],
            supplier_name__gt="",
        )
    return JsonResponse({
        "ok": True,
        "can_review": can_review,
        "request": _purchase_request_json(purchase_request),
    })


@login_required(login_url="login")
@require_POST
def request_purchase_request_changes(request, request_id):
    role = get_profile_role(request.user)
    if role != "admin" and not request.user.is_staff and not request.user.is_superuser:
        return JsonResponse({"ok": False, "message": _("Huna mamlaka ya kuomba marekebisho.")}, status=403)
    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara haijatambulika.")}, status=403)
    purchase_request = get_object_or_404(PurchaseRequest.objects.select_related("requested_by"), pk=request_id, duka=duka)
    if purchase_request.status != "PENDING":
        return JsonResponse({"ok": False, "message": _("Ombi hili tayari limechakatwa.")}, status=409)
    if not purchase_request.supplier_name:
        return JsonResponse({"ok": False, "message": _("Marekebisho ya mtiririko huu yanapatikana kwa supplier order pekee.")}, status=400)
    note = (request.POST.get("reviewer_note") or "").strip()[:1200]
    if not note:
        return JsonResponse({"ok": False, "message": _("Andika maelezo ya marekebisho yanayotakiwa.")}, status=400)
    purchase_request.status = "CHANGES_REQUESTED"
    purchase_request.reviewer_note = note
    purchase_request.reviewed_by = request.user
    purchase_request.reviewed_at = timezone.now()
    purchase_request.save(update_fields=["status", "reviewer_note", "reviewed_by", "reviewed_at"])
    if purchase_request.requested_by_id and Profile.objects.filter(user_id=purchase_request.requested_by_id, duka=duka).exists():
        Notification.objects.create(
            recipient=purchase_request.requested_by,
            title="Purchase Request Inahitaji Marekebisho",
            message=f"{purchase_request.display_number}: {note}",
            notification_type="PURCHASE_REQUEST",
            purchase_request=purchase_request,
            link_url=f"{reverse('stoo_bidhaa')}?purchase_request_edit={purchase_request.pk}",
        )
    return JsonResponse({"ok": True, "message": _("Ombi limerudishwa kwa stoo kwa marekebisho.")})

@login_required(login_url="login")
def create_smart_reorder_request(request):
    if request.method != "POST":
        return redirect("dashboard")
        
    # SURGERY FIX: Kutafuta duka la user kabla ya kulitumia
    duka = get_store_profile(request)
    if not duka:
        messages.error(request, _("Biashara haijatambulika."))
        return redirect("dashboard")

    role = get_profile_role(
        request.user
    )

    if (
        role not in {"stoo", "admin"}
        and not request.user.is_superuser
    ):
        messages.error(
            request,
            _("Huna mamlaka ya kutengeneza smart reorder."),
        )
        return redirect("dashboard")

    if getattr(duka, "inventory_location_mode", False):
        store_location, _unused = ensure_inventory_locations(duka)
        low_stock_rows = (
            ProductStock.objects
            .filter(
                location=store_location,
                bidhaa__duka=duka,
                quantity__gt=0,
                quantity__lte=5,
            )
            .select_related("bidhaa")
            .order_by("quantity", "bidhaa__jina_la_bidhaa")
        )
        low_stock_products = [row.bidhaa for row in low_stock_rows]
        current_stock_map = {row.bidhaa_id: int(row.quantity or 0) for row in low_stock_rows}
    else:
        low_stock_products = list(
            Bidhaa.objects
            .filter(
                duka=duka,
                idadi_stoo__lte=5,
                idadi_stoo__gt=0,
            )
            .order_by("idadi_stoo", "jina_la_bidhaa")
        )
        current_stock_map = {
            product.id: int(product.idadi_stoo or 0)
            for product in low_stock_products
        }

    if not low_stock_products:
        messages.info(
            request,
            (
                _("Hakuna bidhaa yenye low stock "
                "inayohitaji reorder kwa sasa.")
            ),
        )
        return redirect("dashboard")

    with transaction.atomic():

        existing = (
            PurchaseRequest.objects
            .filter(
                status="PENDING",
                requested_by=request.user,
            )
            .first()
        )

        if existing:
            messages.info(
                request,
                (
                    _('%(display_number)s bado ipo pending.') % {'display_number': str(existing.display_number)}
                ),
            )
            return redirect("dashboard")

        purchase_request = (
            PurchaseRequest.objects.create(
                duka=duka,
                requested_by=request.user,
                source_department="Stoo",
                notes=(
                    "Smart reorder generated "
                    "from current low-stock levels."
                ),
            )
        )

        for product in low_stock_products:

            recommended_quantity = max(1, 10 - current_stock_map.get(product.id, 0))

            PurchaseRequestItem.objects.create(
                purchase_request=purchase_request,
                bidhaa=product,
                quantity=recommended_quantity,
                unit_price=product.bei_ya_kununulia,
                current_stock=current_stock_map.get(product.id, 0),
            )

        reviewers = (
            User.objects
            .filter(profile__duka=duka, is_active=True)
            .filter(
                Q(is_superuser=True)
                | Q(is_staff=True)
                | Q(profile__ni_admin=True)
            )
            .distinct()
        )

        notifications = [
            Notification(
                recipient=user,
                title="Smart Reorder Request Mpya",
                message=(
                    f"{request.user.username} "
                    f"ametengeneza "
                    f"{purchase_request.display_number} "
                    "kutoka low-stock data."
                ),
                notification_type="PURCHASE_REQUEST",
                purchase_request=purchase_request,
                link_url=f"{reverse('dashboard')}?purchase_request={purchase_request.pk}",
            )
            for user in reviewers
            if user.pk != request.user.pk
        ]

        if notifications:
            Notification.objects.bulk_create(
                notifications
            )

        create_activity(
            request.user,
            (
                f"Smart reorder "
                f"{purchase_request.display_number} "
                "imetengenezwa"
            ),
            "purchase_request",
        )

    messages.success(
        request,
        (
            _('%(display_number)s imetengenezwa kutoka low-stock data.') % {'display_number': str(purchase_request.display_number)}
        ),
    )

    return redirect("dashboard")


@login_required(login_url="login")
def create_purchase_request(request):
    if request.method != "POST":
        return redirect("dashboard")
        
    # SURGERY FIX: Kutafuta duka la user kabla ya kulitumia
    duka = get_store_profile(request)
    if not duka:
        messages.error(request, _("Biashara haijatambulika."))
        return redirect("dashboard")

    role = get_profile_role(
        request.user
    )
    supplier_order_action = (request.POST.get("action") or "").strip() == "supplier_purchase_request"

    if (
        role not in {"stoo", "admin"}
        and not request.user.is_superuser
        and not (supplier_order_action and is_storekeeper_for_orders(request.user))
    ):
        messages.error(
            request,
            _("Huna mamlaka ya kutuma purchase request."),
        )
        return redirect("dashboard")

    if supplier_order_action:
        if not is_storekeeper_for_orders(request.user):
            return JsonResponse({"ok": False, "message": _("Hatua hii ni ya msimamizi wa stoo.")}, status=403)
        supplier_name = (request.POST.get("supplier") or "").strip()
        supplier_phone = (request.POST.get("supplier_phone") or "").strip()[:30]
        delivery_value = (request.POST.get("delivery_date") or "").strip()
        notes = (request.POST.get("notes") or "").strip()[:1200]
        delivery_date = None
        quantities_by_id = {}
        edit_id = (request.POST.get("request_id") or "").strip()
        try:
            if not supplier_name:
                raise ValueError(_("Weka jina la supplier."))
            if len(supplier_name) > 160:
                raise ValueError(_("Jina la supplier limezidi herufi 160."))
            delivery_date = datetime.strptime(delivery_value, "%Y-%m-%d").date() if delivery_value else None
            raw_items = json.loads(request.POST.get("items") or "[]")
            if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 1000:
                raise ValueError(_("Chagua bidhaa halali za kuomba."))

            products = []
            quantities_by_id = {}
            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    raise ValueError(_("Muundo wa bidhaa kwenye ombi si sahihi."))
                product_id = int(raw_item.get("id") or 0)
                quantity = int(raw_item.get("quantity") or 0)
                if product_id <= 0 or product_id in quantities_by_id:
                    raise ValueError(_("Bidhaa haijatambulika au imejirudia."))
                if quantity <= 0 or quantity > 1000000:
                    raise ValueError(_("Weka quantity kati ya 1 na 1,000,000."))
                product = get_object_or_404(Bidhaa.objects.select_related("kategoria"), pk=product_id, duka=duka)
                products.append(product)
                quantities_by_id[product_id] = quantity

            def accepted_response(order, duplicate=False):
                return JsonResponse({
                    "ok": True,
                    "request_id": order.pk,
                    "display_number": order.display_number,
                    "message": (
                        _("Ombi hili la order lilikuwa tayari limefika kwa boss/admin.")
                        if duplicate
                        else _("Ombi la order limetumwa kwa boss/admin kwa mapitio.")
                    ),
                })

            if not edit_id:
                recent_duplicate = _find_recent_matching_supplier_request(
                    duka,
                    request.user,
                    supplier_name,
                    supplier_phone,
                    delivery_date,
                    notes,
                    quantities_by_id,
                )
                if recent_duplicate:
                    return accepted_response(recent_duplicate, duplicate=True)

            snapshots = _purchase_request_stock_snapshot(duka, products)
            with transaction.atomic():
                if edit_id:
                    purchase_request = get_object_or_404(
                        PurchaseRequest.objects.select_for_update(),
                        pk=edit_id,
                        duka=duka,
                        requested_by=request.user,
                        status="CHANGES_REQUESTED",
                        supplier_name__gt="",
                    )
                    purchase_request.supplier_name = supplier_name
                    purchase_request.supplier_phone = supplier_phone
                    purchase_request.requested_delivery_date = delivery_date
                    purchase_request.notes = notes or None
                    purchase_request.reviewed_by = None
                    purchase_request.reviewed_at = None
                    purchase_request.status = "PENDING"
                    purchase_request.save(update_fields=[
                        "supplier_name", "supplier_phone", "requested_delivery_date", "notes",
                        "reviewed_by", "reviewed_at", "status",
                    ])
                    PurchaseRequestItem.objects.filter(purchase_request=purchase_request).delete()
                else:
                    purchase_request = PurchaseRequest.objects.create(
                        duka=duka,
                        requested_by=request.user,
                        source_department="Stoo",
                        supplier_name=supplier_name,
                        supplier_phone=supplier_phone,
                        requested_delivery_date=delivery_date,
                        notes=notes or None,
                    )

                for product in products:
                    snapshot = snapshots.get(product.pk, {})
                    PurchaseRequestItem.objects.create(
                        purchase_request=purchase_request,
                        bidhaa=product,
                        quantity=quantities_by_id[product.pk],
                        unit_price=product.bei_ya_kununulia,
                        current_stock=snapshot.get("store_stock", 0) + snapshot.get("shop_stock", 0),
                        store_stock=snapshot.get("store_stock", 0),
                        shop_stock=snapshot.get("shop_stock", 0),
                        received_last_30_days=snapshot.get("received_last_30_days", 0),
                        sold_last_30_days=snapshot.get("sold_last_30_days", 0),
                    )
                _notify_purchase_request_reviewers(purchase_request, request.user, duka)
                create_activity(
                    request.user,
                    f"Supplier order request {purchase_request.display_number} imetumwa kwa mapitio",
                    "purchase_request",
                )
            return accepted_response(purchase_request)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        except Exception:
            logger.exception("Supplier purchase request failed for user=%s", request.user.username)
            # If the transaction committed but its response preparation failed,
            # acknowledge the matching record instead of telling the user it failed.
            try:
                matching_order = None if edit_id else _find_recent_matching_supplier_request(
                    duka,
                    request.user,
                    supplier_name,
                    supplier_phone,
                    delivery_date,
                    notes,
                    quantities_by_id,
                )
            except (NameError, UnboundLocalError, TypeError, ValueError):
                matching_order = None
            if matching_order:
                return accepted_response(matching_order, duplicate=True)
            return JsonResponse({"ok": False, "message": _("Ombi halikuweza kutumwa. Refresh stoo ujaribu tena.")}, status=500)

    product_ids = request.POST.getlist(
        "bidhaa_id"
    )

    quantities = request.POST.getlist(
        "quantity"
    )

    notes = (
        request.POST.get("notes")
        or ""
    ).strip()

    if not product_ids:
        messages.error(
            request,
            _("Chagua angalau bidhaa moja."),
        )
        return redirect("dashboard")

    try:
        store_location = None
        current_stock_map = {}
        if getattr(duka, "inventory_location_mode", False):
            store_location, _unused = ensure_inventory_locations(duka)
            if store_location:
                current_stock_map = dict(
                    ProductStock.objects.filter(
                        location=store_location,
                        bidhaa_id__in=product_ids,
                    ).values_list("bidhaa_id", "quantity")
                )

        with transaction.atomic():

            purchase_request = (
                PurchaseRequest.objects.create(
                    duka=duka,
                    requested_by=request.user,
                    source_department="Stoo",
                    notes=notes or None,
                )
            )

            for product_id, quantity_value in zip(
                product_ids,
                quantities,
            ):

                quantity = parse_positive_int(
                    quantity_value
                )

                if quantity <= 0:
                    continue

                product = get_object_or_404(
                    Bidhaa.objects.select_for_update(),
                    pk=product_id,
                    duka=duka,
                )

                PurchaseRequestItem.objects.create(
                    purchase_request=purchase_request,
                    bidhaa=product,
                    quantity=quantity,
                    unit_price=product.bei_ya_kununulia,
                    current_stock=(current_stock_map.get(product.id, 0) if store_location else int(product.idadi_stoo or 0)),
                )

            if not purchase_request.items.exists():
                raise ValueError(
                    _("Hakuna item halali kwenye purchase request.")
                )

            reviewers = (
                User.objects
                .filter(profile__duka=duka, is_active=True)
                .filter(
                    Q(is_superuser=True)
                    | Q(is_staff=True)
                    | Q(profile__ni_admin=True)
                )
                .distinct()
            )

            notifications = [
                Notification(
                    recipient=user,
                    title="Purchase Request Mpya",
                    message=(
                        f"{request.user.username} "
                        f"ametuma "
                        f"{purchase_request.display_number} "
                        "kwa ajili ya mapitio."
                    ),
                    notification_type="PURCHASE_REQUEST",
                    purchase_request=purchase_request,
                    link_url=f"{reverse('dashboard')}?purchase_request={purchase_request.pk}",
                )
                for user in reviewers
                if user.pk != request.user.pk
            ]

            if notifications:
                Notification.objects.bulk_create(
                    notifications
                )

            create_activity(
                request.user,
                (
                    f"Purchase request "
                    f"{purchase_request.display_number} "
                    "imetumwa"
                ),
                "purchase_request",
            )

    except Exception:
        logger.exception(
            "Purchase request creation failed for user=%s",
            request.user.username,
        )

        messages.error(
            request,
            _("Purchase request haijatumwa. Tafadhali hakikisha taarifa ni sahihi."),
        )

        return redirect("dashboard")

    messages.success(
        request,
        (
            _('%(display_number)s imetumwa kwa mapitio.') % {'display_number': str(purchase_request.display_number)}
        ),
    )

    return redirect("dashboard")


@login_required(login_url="login")
def approve_purchase_request(
    request,
    request_id,
):
    if request.method != "POST":
        return redirect("dashboard")

    role = get_profile_role(
        request.user
    )

    if (
        role != "admin"
        and not request.user.is_staff
        and not request.user.is_superuser
    ):
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Huna mamlaka ya ku-approve purchase request.")}, status=403)
        messages.error(
            request,
            (
                _("Huna mamlaka ya "
                "ku-approve purchase request.")
            ),
        )
        return redirect("dashboard")

    duka = get_store_profile(request)
    if duka is None:
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("dashboard")

    purchase_request = get_object_or_404(
        PurchaseRequest.objects.prefetch_related(
            "items__bidhaa"
        ),
        pk=request_id,
        duka=duka,
    )

    if purchase_request.status != "PENDING":
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Purchase request hii tayari imechakatwa.")}, status=409)
        messages.error(
            request,
            _("Purchase request hii tayari imechakatwa."),
        )
        return redirect("dashboard")

    purchase_request.status = "APPROVED"
    purchase_request.reviewed_by = request.user
    purchase_request.reviewed_at = timezone.now()

    purchase_request.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
        ]
    )

    if purchase_request.requested_by_id and Profile.objects.filter(
        user_id=purchase_request.requested_by_id,
        duka=purchase_request.duka,
    ).exists():

        Notification.objects.create(
            recipient=purchase_request.requested_by,
            title="Purchase Request Imeidhinishwa",
            message=(
                f"{purchase_request.display_number} "
                f"imeidhinishwa na "
                f"{request.user.username}."
            ),
            notification_type="PURCHASE_REQUEST",
            purchase_request=purchase_request,
            link_url=(
                f"{reverse('stoo_bidhaa')}?approved_request={purchase_request.pk}"
                if purchase_request.supplier_name else reverse("dashboard")
            ),
        )

    create_activity(
        request.user,
        (
            f"Purchase request "
            f"{purchase_request.display_number} "
            "imeidhinishwa"
        ),
        "purchase_request",
    )

    if _is_ajax(request):
        return JsonResponse({"ok": True, "message": _("Ombi limeidhinishwa.")})

    messages.success(
        request,
        (
            _('%(display_number)s imeidhinishwa.') % {'display_number': str(purchase_request.display_number)}
        ),
    )

    return redirect("dashboard")


@login_required(login_url="login")
def reject_purchase_request(
    request,
    request_id,
):
    if request.method != "POST":
        return redirect("dashboard")

    role = get_profile_role(
        request.user
    )

    if (
        role != "admin"
        and not request.user.is_staff
        and not request.user.is_superuser
    ):
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Huna mamlaka ya kukataa purchase request.")}, status=403)
        messages.error(
            request,
            (
                _("Huna mamlaka ya "
                "kukataa purchase request.")
            ),
        )
        return redirect("dashboard")

    duka = get_store_profile(request)
    if duka is None:
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")}, status=403)
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("dashboard")

    purchase_request = get_object_or_404(
        PurchaseRequest.objects.prefetch_related(
            "items__bidhaa"
        ),
        pk=request_id,
        duka=duka,
    )

    if purchase_request.status != "PENDING":
        if _is_ajax(request):
            return JsonResponse({"ok": False, "message": _("Purchase request hii tayari imechakatwa.")}, status=409)
        messages.error(
            request,
            _("Purchase request hii tayari imechakatwa."),
        )
        return redirect("dashboard")

    purchase_request.status = "REJECTED"
    purchase_request.reviewed_by = request.user
    purchase_request.reviewed_at = timezone.now()

    purchase_request.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
        ]
    )

    if purchase_request.requested_by_id and Profile.objects.filter(
        user_id=purchase_request.requested_by_id,
        duka=purchase_request.duka,
    ).exists():

        Notification.objects.create(
            recipient=purchase_request.requested_by,
            title="Purchase Request Imekataliwa",
            message=(
                f"{purchase_request.display_number} "
                f"imekataliwa na "
                f"{request.user.username}."
            ),
            notification_type="PURCHASE_REQUEST",
            purchase_request=purchase_request,
            link_url=(
                reverse("stoo_bidhaa")
                if purchase_request.supplier_name else reverse("dashboard")
            ),
        )

    create_activity(
        request.user,
        (
            f"Purchase request "
            f"{purchase_request.display_number} "
            "imekataliwa"
        ),
        "purchase_request",
    )

    if _is_ajax(request):
        return JsonResponse({"ok": True, "message": _("Ombi limekataliwa.")})

    messages.info(
        request,
        (
            _('%(display_number)s imekataliwa.') % {'display_number': str(purchase_request.display_number)}
        ),
    )

    return redirect("dashboard")


@login_required(login_url="login")
@require_POST
def mark_notification_read(request, notification_id):
    duka = get_store_profile(request)
    tenant_filter = Q(purchase_request__isnull=True)
    if duka is not None:
        tenant_filter |= Q(purchase_request__duka=duka)
    else:
        tenant_filter = Q(pk__in=[])

    notification = get_object_or_404(
        Notification.objects.filter(tenant_filter),
        pk=notification_id,
        recipient=request.user,
    )
    if not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=["is_read"])
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "notification_id": notification.pk})
    return redirect("dashboard")


@login_required(login_url="login")
@require_POST
def mark_all_notifications_read(request):
    duka = get_store_profile(request)
    tenant_filter = Q(purchase_request__isnull=True)
    if duka is not None:
        tenant_filter |= Q(purchase_request__duka=duka)
    else:
        tenant_filter = Q(pk__in=[])

    Notification.objects.filter(
        Q(recipient=request.user)
        & Q(is_read=False)
        & tenant_filter,
    ).update(is_read=True)

    # Persist dismissal of generated live alerts as well as marking database
    # notifications read, so the same alerts do not immediately reappear on
    # another device after the user chooses Soma zote.
    live_keys = []
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}") if request.body else {}
        supplied_keys = payload.get("live_alert_keys", []) if isinstance(payload, dict) else []
        if isinstance(supplied_keys, list):
            live_keys = [str(value)[:100] for value in supplied_keys[:100] if value]
    except (UnicodeDecodeError, json.JSONDecodeError):
        live_keys = []

    valid_keys = set()
    if duka is not None:
        # Acknowledge all current pending order summaries as part of Soma zote,
        # including the dashboard floating summary if it is outside the feed's
        # 20-item preview window.
        pending_order_ids = PurchaseRequest.objects.filter(duka=duka, status="PENDING").values_list("id", flat=True)[:300]
        valid_keys.update(f"order:{order_id}" for order_id in pending_order_ids)
        for key in live_keys:
            parts = key.split(":")
            if len(parts) == 2 and parts[0] == "order" and parts[1].isdigit():
                if PurchaseRequest.objects.filter(pk=int(parts[1]), duka=duka, status="PENDING").exists():
                    valid_keys.add(key)
            elif len(parts) == 3 and parts[0] == "stock" and parts[1].isdigit() and parts[2].isdigit():
                if Bidhaa.objects.filter(pk=int(parts[1]), duka=duka).exists():
                    valid_keys.add(key)

    if valid_keys:
        profile, _unused = Profile.objects.get_or_create(user=request.user)
        preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
        dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
        dismissed.update(valid_keys)
        preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
        profile.ui_preferences = preferences
        profile.save(update_fields=["ui_preferences"])

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "dismissed_live": len(valid_keys)})
    messages.success(request, _("Notifications zote zimesomwa."))
    return redirect("dashboard")


@login_required(login_url="login")
@require_POST
def delete_notification(request, notification_id):
    """Delete only this user's notification row; never delete its business record."""
    duka = get_store_profile(request)
    tenant_filter = Q(purchase_request__isnull=True)
    if duka is not None:
        tenant_filter |= Q(purchase_request__duka=duka)
    else:
        tenant_filter = Q(pk__in=[])

    notification = get_object_or_404(
        Notification.objects.filter(tenant_filter),
        pk=notification_id,
        recipient=request.user,
    )
    if notification.purchase_request_id:
        profile, _ = Profile.objects.get_or_create(user=request.user)
        preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
        dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
        dismissed.add(f"order:{notification.purchase_request_id}")
        preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
        profile.ui_preferences = preferences
        profile.save(update_fields=["ui_preferences"])
    notification.delete()
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "notification_id": notification_id})
    return redirect("dashboard")


@login_required(login_url="login")
@require_POST
def clear_notifications(request):
    """Clear this user's notification rows within the current tenant only."""
    duka = get_store_profile(request)
    tenant_filter = Q(purchase_request__isnull=True)
    if duka is not None:
        tenant_filter |= Q(purchase_request__duka=duka)
    else:
        tenant_filter = Q(pk__in=[])

    live_keys = []
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}") if request.body else {}
        supplied_keys = payload.get("live_alert_keys", []) if isinstance(payload, dict) else []
        if isinstance(supplied_keys, list):
            live_keys = [str(value)[:100] for value in supplied_keys[:100] if value]
    except (UnicodeDecodeError, json.JSONDecodeError):
        live_keys = []

    queryset = Notification.objects.filter(Q(recipient=request.user) & tenant_filter)
    linked_order_ids = list(queryset.exclude(purchase_request__isnull=True).values_list("purchase_request_id", flat=True))
    deleted, _unused = queryset.delete()

    profile, _unused = Profile.objects.get_or_create(user=request.user)
    preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
    dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
    dismissed.update(f"order:{order_id}" for order_id in linked_order_ids if order_id)
    if duka is not None:
        for key in live_keys:
            parts = key.split(":")
            if len(parts) == 2 and parts[0] == "order" and parts[1].isdigit():
                if PurchaseRequest.objects.filter(pk=int(parts[1]), duka=duka, status="PENDING").exists():
                    dismissed.add(key)
            elif len(parts) == 3 and parts[0] == "stock" and parts[1].isdigit() and parts[2].isdigit():
                if Bidhaa.objects.filter(pk=int(parts[1]), duka=duka).exists():
                    dismissed.add(key)
    preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
    profile.ui_preferences = preferences
    profile.save(update_fields=["ui_preferences"])

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "deleted": deleted})
    messages.success(request, _("Notifications zimeondolewa."))
    return redirect("dashboard")


@login_required(login_url="login")
@require_POST
def mark_pending_purchase_request_notifications_read(request):
    """Mark only this user's pending purchase-request notifications as read."""
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara haijapatikana.")}, status=400)

    updated = Notification.objects.filter(
        recipient=request.user,
        is_read=False,
        purchase_request__duka=duka,
        purchase_request__status="PENDING",
    ).update(is_read=True)
    profile, _unused = Profile.objects.get_or_create(user=request.user)
    preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
    dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
    pending_ids = PurchaseRequest.objects.filter(duka=duka, status="PENDING").values_list("id", flat=True)[:300]
    dismissed.update(f"order:{order_id}" for order_id in pending_ids)
    preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
    profile.ui_preferences = preferences
    profile.save(update_fields=["ui_preferences"])
    return JsonResponse({"ok": True, "updated": updated})


@login_required(login_url="login")
@require_POST
def dismiss_pending_purchase_request_alerts(request):
    """Dismiss the dashboard floating order alert for this user without changing orders."""
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara haijapatikana.")}, status=400)
    profile, _unused = Profile.objects.get_or_create(user=request.user)
    preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
    dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
    pending_ids = PurchaseRequest.objects.filter(duka=duka, status="PENDING").values_list("id", flat=True)[:300]
    dismissed.update(f"order:{order_id}" for order_id in pending_ids)
    preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
    profile.ui_preferences = preferences
    profile.save(update_fields=["ui_preferences"])
    return JsonResponse({"ok": True, "dismissed": len(pending_ids)})


@login_required(login_url="login")
@require_POST
def dismiss_live_notification_alert(request):
    """Dismiss a generated stock/order alert for this user; do not change business data."""
    duka = get_store_profile(request)
    if duka is None:
        return JsonResponse({"ok": False, "message": _("Biashara haijapatikana.")}, status=400)
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"ok": False, "message": _("Taarifa si sahihi.")}, status=400)
    key = str(payload.get("alert_key") or "")[:100] if isinstance(payload, dict) else ""
    parts = key.split(":")
    valid = False
    if len(parts) == 2 and parts[0] == "order" and parts[1].isdigit():
        valid = PurchaseRequest.objects.filter(pk=int(parts[1]), duka=duka, status="PENDING").exists()
    elif len(parts) == 3 and parts[0] == "stock" and parts[1].isdigit() and parts[2].isdigit():
        valid = Bidhaa.objects.filter(pk=int(parts[1]), duka=duka).exists()
    if not valid:
        return JsonResponse({"ok": False, "message": _("Alert hii haipo tena au si ya biashara yako.")}, status=404)
    profile, _unused = Profile.objects.get_or_create(user=request.user)
    preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
    dismissed = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
    dismissed.add(key)
    preferences["dismissed_live_alerts"] = list(dismissed)[-300:]
    profile.ui_preferences = preferences
    profile.save(update_fields=["ui_preferences"])
    return JsonResponse({"ok": True, "alert_key": key})


# =========================================================
# 9. USIMAMIZI WA WAFANYAKAZI
# =========================================================

@login_required(login_url="login")
def wafanyakazi_view(request):
    denied = require_roles(request, "admin")
    if denied:
        return denied

    duka = get_store_profile(request)
    wafanyakazi_wote = (
        User.objects
        .filter(profile__duka=duka)
        .select_related("profile")
        .order_by("username")
    ) if duka else User.objects.none()

    idadi_online = sum(
        1
        for mfanyakazi in wafanyakazi_wote
        if hasattr(
            mfanyakazi,
            "profile",
        )
        and mfanyakazi.profile.yuko_online
    )

    active_employees = (
        wafanyakazi_wote
        .filter(
            is_active=True
        )
        .count()
    )

    blocked_employees = (
        wafanyakazi_wote
        .filter(
            is_active=False
        )
        .count()
    )

    context = {
        "title": "Usimamizi wa Wafanyakazi",
        "wafanyakazi": wafanyakazi_wote,
        "staff_locations": StockLocation.objects.filter(duka=duka, is_active=True) if duka else StockLocation.objects.none(),
        "idadi_online": idadi_online,
        "total_employees": (
            wafanyakazi_wote.count()
        ),
        "active_employees": (
            active_employees
        ),
        "blocked_employees": (
            blocked_employees
        ),
    }

    return render(
        request,
        "wafanyakazi.html",
        context,
    )


@login_required(login_url="login")
@require_POST
def sajili_mfanyakazi(request):
    if (
        get_profile_role(request.user) != "admin"
        and not request.user.is_superuser
    ):
        messages.error(
            request,
            _("Huna mamlaka ya kusajili mfanyakazi."),
        )
        return redirect("wafanyakazi")

    if request.method != "POST":
        return redirect("wafanyakazi")

    jina = (request.POST.get("username") or "").strip()
    password = request.POST.get("password") or ""
    jukumu = (
        request.POST.get("jukumu") or "cashier"
    ).strip().lower()

    allowed_roles = {"admin", "cashier", "stoo"}
    if jukumu not in allowed_roles:
        messages.error(
            request,
            _("Jukumu lililochaguliwa si sahihi."),
        )
        return redirect("wafanyakazi")

    if not jina or not password:
        messages.error(
            request,
            _("Username na password vinahitajika."),
        )
        return redirect("wafanyakazi")

    # Read the permission controls that are already posted by the existing UI.
    # The selected role provides a safe fallback when a role checkbox is absent.
    ni_admin = (
        request.POST.get("ni_admin", "").strip().lower()
        in {"true", "on", "1", "yes"}
    )

    def posted_flag(name):
        return (
            request.POST.get(name, "").strip().lower()
            in {"true", "on", "1", "yes"}
        )

    ruhusa_mauzo = posted_flag("ruhusa_mauzo") or jukumu == "cashier"
    ruhusa_stoo = posted_flag("ruhusa_stoo") or jukumu == "stoo"
    ruhusa_wateja = posted_flag("ruhusa_wateja")
    ruhusa_matumizi = posted_flag("ruhusa_matumizi")
    ruhusa_ripoti = posted_flag("ruhusa_ripoti")
    ruhusa_mawasiliano = posted_flag("ruhusa_mawasiliano")

    if jukumu == "admin":
        ni_admin = True

    if ni_admin:
        ruhusa_mauzo = True
        ruhusa_stoo = True
        ruhusa_wateja = True
        ruhusa_matumizi = True
        ruhusa_ripoti = True
        ruhusa_mawasiliano = True

    owner_duka = get_store_profile(request)
    if owner_duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("wafanyakazi")

    staff_email = (request.POST.get("email") or "").strip()[:254]
    if staff_email and User.objects.filter(email__iexact=staff_email).exists():
        messages.error(request, _("Barua pepe hiyo tayari inatumika."))
        return redirect("wafanyakazi")

    if User.objects.filter(username=jina).exists():
        messages.error(
            request,
            (
                _("Jina la '%(jina)s' tayari linatumika. Tumia jina jingine.") % {'jina': str(jina)}
            ),
        )
        return redirect("wafanyakazi")

    with transaction.atomic():
        user_mpya = User.objects.create_user(
            username=jina,
            email=staff_email,
            password=password,
        )
        user_mpya.first_name = (request.POST.get("first_name") or "").strip()[:150]
        user_mpya.last_name = (request.POST.get("last_name") or "").strip()[:150]
        user_mpya.save(update_fields=["first_name", "last_name", "email"])

        # Profile is normally created by the model signal; keep a safe fallback.
        profile = getattr(user_mpya, "profile", None)
        if not profile:
            profile = Profile.objects.create(user=user_mpya)

        # Preserve both the new permission flags and the legacy role flags.
        profile.ni_admin = ni_admin
        profile.ruhusa_mauzo = ruhusa_mauzo
        profile.ruhusa_stoo = ruhusa_stoo
        profile.ruhusa_wateja = ruhusa_wateja
        profile.ruhusa_matumizi = ruhusa_matumizi
        profile.ruhusa_ripoti = ruhusa_ripoti
        profile.ruhusa_mawasiliano = ruhusa_mawasiliano

        profile.ni_cashier = ruhusa_mauzo
        profile.ni_stoo = ruhusa_stoo

        update_fields = [
            "ni_admin",
            "ruhusa_mauzo",
            "ruhusa_stoo",
            "ruhusa_wateja",
            "ruhusa_matumizi",
            "ruhusa_ripoti",
            "ruhusa_mawasiliano",
            "ni_cashier",
            "ni_stoo",
        ]

        # Attach the staff member to the admin's existing Duka.
        if owner_duka is not None:
            profile.duka = owner_duka
            update_fields.append("duka")
        profile.phone_number = (request.POST.get("phone_number") or "").strip()[:30]
        profile.assigned_location = StockLocation.objects.filter(
            pk=request.POST.get("assigned_location"), duka=owner_duka, is_active=True
        ).first() if request.POST.get("assigned_location") else None
        update_fields.extend(["phone_number", "assigned_location"])
        profile.save(update_fields=update_fields)

    create_activity(
        request.user,
        f"Mfanyakazi mpya amesajiliwa: {user_mpya.username}",
        "wafanyakazi",
    )

    messages.success(
        request,
        (
            _('Mfanyakazi %(username)s amesajiliwa kikamilifu!') % {'username': str(user_mpya.username)}
        ),
    )

    return redirect("wafanyakazi")


@login_required(login_url="login")
@require_POST
def hariri_mfanyakazi(request, user_id):
    if get_profile_role(request.user) != "admin" and not request.user.is_superuser:
        return JsonResponse({"ok": False, "message": _("Huna ruhusa ya kuhariri mfanyakazi.")}, status=403)
    duka = get_store_profile(request)
    target = get_object_or_404(User.objects.select_related("profile").filter(profile__duka=duka), pk=user_id)
    if target == request.user:
        return JsonResponse({"ok": False, "message": _("Tumia mipangilio ya akaunti yako kubadili taarifa zako.")}, status=400)
    username = (request.POST.get("username") or "").strip()
    first_name = (request.POST.get("first_name") or "").strip()[:150]
    last_name = (request.POST.get("last_name") or "").strip()[:150]
    email = (request.POST.get("email") or "").strip()[:254]
    phone = (request.POST.get("phone_number") or "").strip()[:30]
    role = (request.POST.get("jukumu") or "cashier").strip().lower()
    if not username or role not in {"admin", "cashier", "stoo"}:
        return JsonResponse({"ok": False, "message": _("Jina la mtumiaji au jukumu si sahihi.")}, status=400)
    if User.objects.filter(username__iexact=username).exclude(pk=target.pk).exists():
        return JsonResponse({"ok": False, "message": _("Jina hilo tayari linatumika.")}, status=400)
    if email and User.objects.filter(email__iexact=email).exclude(pk=target.pk).exists():
        return JsonResponse({"ok": False, "message": _("Barua pepe hiyo tayari inatumika.")}, status=400)
    profile = target.profile
    if role == "admin" and not (request.user.is_superuser or get_profile_role(request.user) == "admin"):
        return JsonResponse({"ok": False, "message": _("Ni msimamizi pekee anayeweza kumpa mtu jukumu la Admin.")}, status=403)
    location_id = (request.POST.get("assigned_location") or "").strip()
    location = None
    if location_id:
        location = get_object_or_404(StockLocation.objects, pk=location_id, duka=duka, is_active=True)
    active = request.POST.get("is_active") in {"on", "true", "1"}
    new_password = request.POST.get("new_password") or ""
    if new_password and len(new_password) < 8:
        return JsonResponse({"ok": False, "message": _("Nenosiri jipya lazima liwe na angalau herufi 8.")}, status=400)
    profile.ni_admin = role == "admin"
    profile.ruhusa_mauzo = request.POST.get("ruhusa_mauzo") in {"on", "true", "1"} or role == "cashier"
    profile.ruhusa_stoo = request.POST.get("ruhusa_stoo") in {"on", "true", "1"} or role == "stoo"
    profile.ruhusa_wateja = request.POST.get("ruhusa_wateja") in {"on", "true", "1"} or role == "admin"
    profile.ruhusa_matumizi = request.POST.get("ruhusa_matumizi") in {"on", "true", "1"} or role == "admin"
    profile.ruhusa_ripoti = request.POST.get("ruhusa_ripoti") in {"on", "true", "1"} or role == "admin"
    profile.ruhusa_mawasiliano = request.POST.get("ruhusa_mawasiliano") in {"on", "true", "1"} or role == "admin"
    profile.ni_cashier = profile.ruhusa_mauzo
    profile.ni_stoo = profile.ruhusa_stoo
    profile.phone_number = phone
    profile.assigned_location = location
    with transaction.atomic():
        target.username = username
        target.first_name = first_name
        target.last_name = last_name
        target.email = email
        target.is_active = active
        target.save(update_fields=["username", "first_name", "last_name", "email", "is_active"])
        if new_password:
            target.set_password(new_password)
            target.save(update_fields=["password"])
        profile.save()
    create_activity(request.user, f"Taarifa za mfanyakazi zimehaririwa: {target.username}", "wafanyakazi")
    return redirect("wafanyakazi")


@login_required(login_url="login")
@require_POST
def badili_hali_mfanyakazi(
    request,
    user_id,
):
    if (
        get_profile_role(request.user)
        != "admin"
        and not request.user.is_superuser
    ):
        messages.error(
            request,
            (
                _("Huna mamlaka ya "
                "kubadilisha hali ya mfanyakazi.")
            ),
        )

        return redirect(
            "wafanyakazi"
        )

    duka = get_store_profile(request)
    mfanyakazi_user = get_object_or_404(
        User.objects.filter(profile__duka=duka),
        pk=user_id,
    )

    if mfanyakazi_user == request.user:
        messages.error(
            request,
            _("Huwezi kujizuia mwenyewe."),
        )

        return redirect(
            "wafanyakazi"
        )

    mfanyakazi_user.is_active = (
        not mfanyakazi_user.is_active
    )

    mfanyakazi_user.save(
        update_fields=[
            "is_active"
        ]
    )

    hali = (
        "Amezuiwa"
        if not mfanyakazi_user.is_active
        else "Ameruhusiwa"
    )

    create_activity(
        request.user,
        (
            f"Hali ya "
            f"{mfanyakazi_user.username} "
            f"imebadilishwa kuwa "
            f"{hali}"
        ),
        "wafanyakazi",
    )

    messages.info(
        request,
        (
            _('Hali ya %(username)s imebadilishwa kuwa: %(hali)s') % {'username': str(mfanyakazi_user.username), 'hali': str(hali)}
        ),
    )

    return redirect(
        "wafanyakazi"
    )


@login_required(login_url="login")
def futa_mfanyakazi(
    request,
    user_id,
):
    if (
        get_profile_role(request.user)
        != "admin"
        and not request.user.is_superuser
    ):
        messages.error(
            request,
            _("Huna mamlaka ya kufuta mfanyakazi."),
        )

        return redirect(
            "wafanyakazi"
        )

    if request.method != "POST":
        messages.error(
            request,
            _("Tumia POST kufuta mfanyakazi."),
        )

        return redirect(
            "wafanyakazi"
        )

    duka = get_store_profile(request)
    mfanyakazi = get_object_or_404(
        User.objects.filter(profile__duka=duka),
        pk=user_id,
    )

    if mfanyakazi == request.user:
        messages.error(
            request,
            (
                _("Huwezi kujifuta mwenyewe "
                "kwenye mfumo!")
            ),
        )

        return redirect(
            "wafanyakazi"
        )

    jina = mfanyakazi.username

    # SURGERY FIX: Kamata ProtectedError kuzuia mfumo ku-crash
    try:
        mfanyakazi.delete()
    except ProtectedError:
        messages.error(
            request,
            (
                _("Huwezi kumfuta '%(jina)s' kabisa kwa sababu tayari ana historia ya miamala kwenye mfumo (k.m. aliwahi kuuza au kuingiza stock). Tafadhali tumia kitufe cha 'Zulia / Block' kumsimamisha kazi badala ya kumfuta.") % {'jina': str(jina)}
            ),
        )
        return redirect("wafanyakazi")
    except Exception as e:
        messages.error(
            request,
            _('Imeshindikana kumfuta mfanyakazi. Kosa: %(value)s') % {'value': str(str(e))},
        )
        return redirect("wafanyakazi")

    create_activity(
        request.user,
        (
            f"Mfanyakazi amefutwa: "
            f"{jina}"
        ),
        "wafanyakazi",
    )

    messages.success(
        request,
        (
            _("Mfanyakazi '%(jina)s' amefutwa kikamilifu kwenye mfumo!") % {'jina': str(jina)}
        ),
    )

    return redirect(
        "wafanyakazi"
    )


# =========================================================
# =========================================================
# 10. REGISTRATION / ONBOARDING
# =========================================================

def register_view(request):
    """
    TradeCore public account + business onboarding.

    Creates, atomically:
        User -> Profile (auto-created by the model signal) -> Duka

    The registration UI keeps Username as the short account identity used
    by the avatar, while Email is also accepted by login_view as the login
    identity.  Business information is persisted in Duka for the header,
    receipts and store-level settings.
    """
    if request.user.is_authenticated:
        return redirect_by_role(request.user)

    def registration_context(step=1):
        # Preserve only non-secret form values after a validation error.
        # Passwords and uploaded files must be entered/selected again.
        value_names = (
            "full_name", "first_name", "middle_name", "last_name", "phone", "email", "username", "business_name",
            "business_type", "location", "business_address", "address_region", "address_district", "address_ward", "address_street", "business_phone",
            "business_email", "tin", "tagline", "terminal_name",
            "receipt_footer", "currency",
        )
        values = {
            name: (request.POST.get(name) or "")
            for name in value_names
        } if request.method == "POST" else {}
        values["agree"] = request.method == "POST" and request.POST.get("agree") == "on"
        return {
            "business_type_choices": [(k, v) for k, v in BUSINESS_TYPE_CHOICES if k not in {"PHARMACY", "RESTAURANT"}],
            "registration_values": values,
            "registration_step": step,
            "registration_submitted": request.method == "POST",
        }

    if request.method != "POST":
        # REGISTRATION UI SURGERY: discard stale flash messages left by
        # another page/session action (e.g. product delete/status notices).
        # Validation errors created below are rendered immediately and remain
        # visible to the user without polluting the clean onboarding screen.
        list(get_messages(request))
        return render(
            request,
            "registration.html",
            registration_context(),
        )

    # ---------------------------------------------------------
    # ACCOUNT
    # ---------------------------------------------------------
    first_name = (request.POST.get("first_name") or "").strip()
    middle_name = (request.POST.get("middle_name") or "").strip()
    last_name = (request.POST.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first_name, middle_name, last_name) if part) or (request.POST.get("full_name") or "").strip()
    phone = (request.POST.get("phone") or "").strip()
    email = (request.POST.get("email") or "").strip().lower()
    username = (request.POST.get("username") or "").strip().lower()
    password = request.POST.get("password") or ""
    confirm_password = request.POST.get("confirm_password") or ""

    # ---------------------------------------------------------
    # BUSINESS
    # ---------------------------------------------------------
    business_name = (request.POST.get("business_name") or "").strip()
    business_type = (request.POST.get("business_type") or "GENERAL").strip().upper()
    location = (request.POST.get("location") or "").strip()
    business_address = (request.POST.get("business_address") or "").strip()
    business_phone = (request.POST.get("business_phone") or "").strip()
    business_email = (request.POST.get("business_email") or "").strip().lower()
    tin = (request.POST.get("tin") or "").strip()

    # ---------------------------------------------------------
    # RECEIPT / STORE IDENTITY
    # ---------------------------------------------------------
    logo = request.FILES.get("logo")
    tagline = (request.POST.get("tagline") or "").strip()
    terminal_name = (request.POST.get("terminal_name") or "").strip() or "POS-01"
    receipt_footer = (
        (request.POST.get("receipt_footer") or "").strip()
        or "Asante kwa kufanya manunuzi nasi!"
    )
    currency = (request.POST.get("currency") or "TZS").strip().upper() or "TZS"
    try:
        structured_address, has_address = parse_address(request.POST)
    except ValueError as exc:
        structured_address, has_address = {}, False
        address_error = str(exc)
    else:
        address_error = ""
    if has_address:
        location = address_text(structured_address)
    agreed = request.POST.get("agree") == "on"

    # ---------------------------------------------------------
    # SERVER-SIDE VALIDATION
    # ---------------------------------------------------------
    errors = []
    registration_step = 3

    def add_registration_error(message, step):
        nonlocal registration_step
        errors.append(message)
        registration_step = min(registration_step, step)

    if not full_name or ((first_name or middle_name or last_name) and not (first_name and last_name)):
        add_registration_error(_("Jaza jina lako kamili."), 1)
    if any(len(part) > 70 for part in (first_name, middle_name, last_name)):
        add_registration_error(_("Jaza jina lako kamili."), 1)

    # Personal phone is collected by the current UI. The current Profile
    # model has no dedicated phone column, so we validate it here but do not
    # silently write it into an unrelated field.
    phone_digits = re.sub(r"\D+", "", phone)
    if not phone or len(phone_digits) < 7:
        add_registration_error(_("Weka namba sahihi ya simu."), 1)

    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        add_registration_error(_("Weka email sahihi."), 1)

    if not username:
        add_registration_error(_("Weka username ya account."), 1)
    elif not re.fullmatch(r"[a-z0-9_.-]{3,30}", username):
        add_registration_error(_("Username itumie herufi ndogo, namba, underscore, dot au dash (3–30 characters)."), 1)

    if len(password) < 8:
        add_registration_error(_("Nenosiri liwe angalau characters 8."), 1)
    if password != confirm_password:
        add_registration_error(_("Nenosiri na confirmation hazilingani."), 1)

    if not business_name:
        add_registration_error(_("Weka jina la biashara."), 2)
    if business_type not in dict(BUSINESS_TYPE_CHOICES):
        add_registration_error(_("Aina ya biashara haijatambuliwa."), 2)
    if address_error:
        add_registration_error(address_error, 2)
    if len(", ".join(x for x in [location, business_address] if x)) > 150:
        add_registration_error(_("Anwani ya biashara isizidi herufi 150."), 2)
    if not location:
        add_registration_error(_("Weka location / eneo la biashara."), 2)

    business_phone_digits = re.sub(r"\D+", "", business_phone)
    if not business_phone or len(business_phone_digits) < 7:
        add_registration_error(_("Weka namba sahihi ya simu ya biashara."), 2)

    if business_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", business_email):
        add_registration_error(_("Email ya biashara si sahihi."), 2)

    if not agreed:
        add_registration_error(_("Kubali masharti ya demo kabla ya kutengeneza account."), 3)

    if logo:
        # Small guard for the public registration endpoint.
        if getattr(logo, "size", 0) > 5 * 1024 * 1024:
            add_registration_error(_("Logo isiwe kubwa kuliko 5MB."), 3)
        content_type = (getattr(logo, "content_type", "") or "").lower()
        if content_type and content_type not in {"image/png", "image/jpeg", "image/webp"}:
            add_registration_error(_("Logo itumie PNG, JPG au WEBP."), 3)

    if errors:
        for error in errors:
            messages.error(request, error)
        return render(
            request,
            "registration.html",
            registration_context(registration_step),
        )

    # ---------------------------------------------------------
    # DUPLICATE CHECKS
    # ---------------------------------------------------------
    if User.objects.filter(username__iexact=username).exists():
        messages.error(request, _("Username '%(username)s' tayari inatumika. Tumia username nyingine.") % {'username': str(username)})
        return render(
            request,
            "registration.html",
            registration_context(1),
        )

    if email and User.objects.filter(email__iexact=email).exists():
        messages.error(request, _("Email hiyo tayari imesajiliwa. Tumia email nyingine au ingia kwenye account iliyopo."))
        return render(
            request,
            "registration.html",
            registration_context(1),
        )

    if business_email and User.objects.filter(email__iexact=business_email).exists() and business_email != email:
        # Business email does not have to equal an account email, so this is
        # intentionally NOT a duplicate blocker. Duka.email is independent.
        pass

    # ---------------------------------------------------------
    # CREATE ACCOUNT + STORE ATOMICALLY
    # ---------------------------------------------------------
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )

            # Full name is account/profile identity. Avatar/header can keep
            # using user.username without exposing the full legal name.
            if first_name and last_name:
                user.first_name = " ".join(part for part in (first_name, middle_name) if part)
                user.last_name = last_name
            else:
                name_parts = full_name.split()
                user.first_name = name_parts[0][:150] if name_parts else ""
                user.last_name = " ".join(name_parts[1:])[:150] if len(name_parts) > 1 else ""
            user.save(update_fields=["first_name", "last_name", "email"])

            # The post_save signal normally creates Profile. Get-or-create
            # keeps this safe even if the signal is changed later.
            profile = Profile.objects.get_or_create(user=user)[0]
            profile.ni_admin = True
            profile.ni_cashier = False
            profile.ni_stoo = False
            profile.ruhusa_mauzo = True
            profile.ruhusa_stoo = True
            profile.ruhusa_wateja = True
            profile.ruhusa_matumizi = True
            profile.ruhusa_ripoti = True
            profile.ruhusa_mawasiliano = True
            profile.save(
                update_fields=[
                    "ni_admin",
                    "ni_cashier",
                    "ni_stoo",
                    "ruhusa_mauzo",
                    "ruhusa_stoo",
                    "ruhusa_wateja",
                    "ruhusa_matumizi",
                    "ruhusa_ripoti",
                    "ruhusa_mawasiliano",
                ]
            )

            store_address = location
            if business_address:
                store_address = f"{location}, {business_address}"

            duka = Duka.objects.create(
                mwenye_duka=user,
                jina_la_duka=business_name,
                anwani_au_mahali=store_address,
                business_location=structured_address,
                business_features={},
                feature_setup_pending=True,
                simu=business_phone,
                tin=tin or None,
                email=business_email or None,
                logo=logo,
                tagline=tagline or None,
                receipt_footer=receipt_footer,
                terminal_name=terminal_name,
                currency=currency,
                business_type=business_type,
                inventory_location_mode=True,
            )

            # Owner Profile -> Duka. This is the link used by staff/store
            # resolution in the rest of TradeCore.
            if hasattr(profile, "duka_id"):
                profile.duka = duka
                profile.save(update_fields=["duka"])

            # Prepare categories and the default Store/Shop locations for the
            # new business so the first dashboard/POS visit has a ready setup.
            ensure_business_categories(business_type)
            try:
                ensure_inventory_locations(duka)
            except Exception:
                logger.exception("Default inventory locations could not be prepared for new store id=%s", duka.id)

        # -----------------------------------------------------
        # AUTO-LOGIN + FIRST-WELCOME STATE
        # -----------------------------------------------------
        login(request, user)
        request.session.set_expiry(0)

        LoginHistory.objects.create(
            user=user,
            username_attempt=email or username,
            ip_address=get_client_ip(request),
            user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:255],
            status="SUCCESS",
        )

        create_activity(
            user,
            f"Amefungua TradeCore na kusajili duka: {business_name}",
            "auth",
        )

        request.session["tradecore_store_name"] = business_name
        request.session["tradecore_welcome_user"] = username
        request.session["tradecore_welcome_role"] = "admin"
        request.session["tradecore_welcome_type"] = "trial"

        target = redirect_by_role(user)
        target_url = target.url if hasattr(target, "url") else reverse("dashboard")
        separator = "&" if "?" in target_url else "?"
        return redirect(f"{target_url}{separator}welcome=1")

    except Exception as exc:
        logger.exception("TradeCore registration failed")
        messages.error(
            request,
            _("Account haikuundwa kwa sasa. Tafadhali kagua taarifa zako kisha ujaribu tena."),
        )
        return render(
            request,
            "registration.html",
            registration_context(3),
        )


# 10. LOGIN / LOGOUT
# =========================================================

def login_view(request):
    if request.user.is_authenticated:
        return redirect_by_role(
            request.user
        )

    if request.method == "POST":

        username_input = (
            request.POST.get(
                "username"
            )
            or ""
        ).strip()

        password_input = (
            request.POST.get(
                "password"
            )
            or ""
        )

        remember_me = request.POST.get(
            "remember_me"
        )

        ip_address = get_client_ip(
            request
        )

        user_agent = (
            request.META.get(
                "HTTP_USER_AGENT"
            )
            or ""
        )[:255]

        login_window = timezone.now() - timedelta(minutes=15)
        failed_for_ip = LoginHistory.objects.filter(
            ip_address=ip_address, status="FAILED", timestamp__gte=login_window
        ).count() if ip_address else 0
        failed_for_identity = LoginHistory.objects.filter(
            username_attempt__iexact=username_input, status="FAILED", timestamp__gte=login_window
        ).count() if username_input else 0
        if failed_for_ip >= 10 or failed_for_identity >= 10:
            LoginHistory.objects.create(
                username_attempt=username_input, ip_address=ip_address,
                user_agent=user_agent, status="LOCKED",
            )
            return render(request, "login.html", {"error": True})

        # Login accepts Email OR Username. New registrations use a unique email
        # as the primary login identity while retaining username for the
        # avatar/profile and backward compatibility with existing accounts.
        login_identity = username_input
        matched_email_user = (
            User.objects
            .filter(email__iexact=username_input)
            .order_by("id")
            .first()
        )
        if matched_email_user is not None:
            login_identity = matched_email_user.username

        user = authenticate(
            request,
            username=login_identity,
            password=password_input,
        )

        if user is not None:

            if user.is_active:

                login(
                    request,
                    user,
                )

                if remember_me:
                    request.session.set_expiry(
                        1209600
                    )
                else:
                    request.session.set_expiry(
                        0
                    )

                LoginHistory.objects.create(
                    user=user,
                    username_attempt=username_input,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    status="SUCCESS",
                )

                if hasattr(
                    user,
                    "profile"
                ):

                    user.profile.muda_wa_mwisho = (
                        timezone.now()
                    )

                    user.profile.save(
                        update_fields=[
                            "muda_wa_mwisho"
                        ]
                    )

                create_activity(
                    user,
                    "Ameingia kwenye mfumo",
                    "auth",
                )

                # Per-login UI state: store label + one-time welcome popup.
                role = get_profile_role(user)
                store_name = ""
                try:
                    duka = get_store_profile(request)
                except Exception:
                    duka = None

                if duka is None:
                    profile = getattr(user, "profile", None)
                    profile_duka = getattr(profile, "duka", None) if profile else None
                    if profile_duka is not None:
                        duka = profile_duka

                # Legacy/single-store fallback. With multiple stores we never guess.
                if duka is None:
                    try:
                        if Duka.objects.count() == 1:
                            duka = Duka.objects.first()
                    except Exception:
                        duka = None

                if duka is not None:
                    store_name = str(getattr(duka, "jina_la_duka", "") or "").strip()

                request.session["tradecore_store_name"] = store_name
                request.session["tradecore_welcome_user"] = str(
                    user.get_full_name() or user.username or ""
                ).strip()
                request.session["tradecore_welcome_role"] = role or "staff"
                # Normal login uses the standard welcome message. Registration/payment
                # flows set a more specific welcome type after a successful event.
                request.session["tradecore_welcome_type"] = "login"

                target = redirect_by_role(user)
                target_url = target.url if hasattr(target, "url") else reverse("dashboard")
                separator = "&" if "?" in target_url else "?"
                return redirect(f"{target_url}{separator}welcome=1")

            LoginHistory.objects.create(
                username_attempt=username_input,
                ip_address=ip_address,
                user_agent=user_agent,
                status="LOCKED",
            )

            return render(
                request,
                "login.html",
                {
                    "error": True
                },
            )

        LoginHistory.objects.create(
            username_attempt=username_input,
            ip_address=ip_address,
            user_agent=user_agent,
            status="FAILED",
        )

        return render(
            request,
            "login.html",
            {
                "error": True
            },
        )

    return render(request, "login.html", {"show_auth_launch": True})


@login_required(login_url="login")
@require_POST
def lock_session(request):
    """Persist the browser's idle lock in the authenticated Django session."""
    request.session["is_locked"] = True
    request.session.modified = True
    return JsonResponse({"ok": True, "locked": True})


@login_required(login_url="login")
@require_POST
def unlock_session(request):
    """Re-authenticate the active user without resetting session or page state."""
    window_start = timezone.now() - timedelta(minutes=1)
    failures = LoginHistory.objects.filter(
        user=request.user, status="FAILED", username_attempt__startswith="unlock:",
        timestamp__gte=window_start,
    ).count()
    if failures >= 5:
        return JsonResponse({"ok": False, "message": _("Jaribu tena baada ya dakika chache.")}, status=429)
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    password = payload.get("password", "") if isinstance(payload, dict) else ""
    success = isinstance(password, str) and request.user.check_password(password)
    LoginHistory.objects.create(
        user=request.user, username_attempt=f"unlock:{request.user.username}",
        ip_address=get_client_ip(request), user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:255],
        status="SUCCESS" if success else "FAILED",
    )
    if not success:
        return JsonResponse({"ok": False, "message": _("Nenosiri si sahihi.")}, status=400)
    request.session.pop("is_locked", None)
    request.session.modified = True
    return JsonResponse({"ok": True})


@login_required(login_url="login")
def logout_view(request):
    from .retail_views import open_cash_shift
    if open_cash_shift(request):
        return redirect(f"{reverse('cash_shift')}?signout=1")
    return complete_tradecore_logout(request)


def complete_tradecore_logout(request):
    if hasattr(
        request.user,
        "profile",
    ):

        request.user.profile.muda_wa_mwisho = (
            timezone.now()
        )

        request.user.profile.save(
            update_fields=[
                "muda_wa_mwisho"
            ]
        )

    create_activity(
        request.user,
        "Ametoka kwenye mfumo",
        "auth",
    )

    request.session.pop("tradecore_store_name", None)
    request.session.pop("tradecore_welcome_user", None)
    request.session.pop("tradecore_welcome_role", None)

    logout(request)

    return redirect(
        "login"
    )


# =========================================================
# 11. SALE RETURNS / REFUNDS
# =========================================================

@login_required(login_url="login")
def approve_sale_return(
    request,
    return_id,
):
    if request.method != "POST":
        messages.error(
            request,
            _("Tumia POST kuidhinisha refund."),
        )
        return redirect("ripoti")

    role = get_profile_role(
        request.user
    )

    if role != "admin" and not request.user.is_superuser:
        messages.error(
            request,
            _("Huna mamlaka ya kuidhinisha refund."),
        )
        return redirect("ripoti")

    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("ripoti")

    try:
        with transaction.atomic():

            sale_return = (
                SaleReturn.objects
                .select_for_update()
                .select_related(
                    "sale",
                    "sale__bidhaa",
                )
                .get(pk=return_id, sale__duka=duka)
            )

            if sale_return.status != "PENDING":
                messages.error(
                    request,
                    (
                        _("Refund hii tayari "
                        "imekwisha fanyiwa kazi.")
                    ),
                )

                return redirect(
                    "ripoti"
                )

            sale = (
                Mauzo.objects
                .select_for_update()
                .select_related(
                    "bidhaa"
                )
                .get(
                    pk=sale_return.sale_id,
                    duka=duka,
                )
            )

            if sale.idadi <= 0:
                messages.error(
                    request,
                    (
                        _("Mauzo haya yana quantity "
                        "isiyoweza kurejeshwa.")
                    ),
                )
                return redirect(
                    "ripoti"
                )

            already_returned = (
                SaleReturn.objects
                .filter(
                    sale=sale,
                    status="APPROVED",
                )
                .exclude(
                    pk=sale_return.pk
                )
                .aggregate(
                    total=Sum(
                        "quantity_returned"
                    )
                )["total"]
                or 0
            )

            available_to_return = (
                sale.idadi
                - already_returned
            )

            if (
                sale_return.quantity_returned
                > available_to_return
            ):
                messages.error(
                    request,
                    (
                        _("Idadi ya bidhaa "
                        "inayorejeshwa imezidi "
                        "iliyobaki.")
                    ),
                )

                return redirect(
                    "ripoti"
                )

            unit_refund = (
                sale.jumla_pesa_iliyopokelewa
                / sale.idadi
            )

            refund_amount = (
                unit_refund
                * sale_return.quantity_returned
            )

            sale_return.refund_amount = (
                refund_amount.quantize(
                    Decimal("0.01")
                )
            )

            sale_return.status = "APPROVED"

            sale_return.approved_by = (
                request.user
            )

            sale_return.approved_at = (
                timezone.now()
            )

            sale_return.save(
                update_fields=[
                    "refund_amount",
                    "status",
                    "approved_by",
                    "approved_at",
                ]
            )

            bidhaa = (
                Bidhaa.objects
                .select_for_update()
                .get(
                    pk=sale.bidhaa_id
                )
            )

            from .retail_tracking import restore_tracking
            restore_tracking(sale=sale, quantity=sale_return.quantity_returned,
                             already_returned=already_returned, actor=request.user)
            if sale.stock_location_id and sale.duka_id and getattr(sale.duka, "inventory_location_mode", False):
                add_stock(
                    duka=sale.duka,
                    bidhaa=bidhaa,
                    location=sale.stock_location,
                    quantity=sale_return.quantity_returned,
                    actor=request.user,
                    reference=f"RETURN-{sale_return.id}",
                    reason=sale_return.reason or "Sale Return",
                    movement_type="RETURN",
                )
            else:
                bidhaa.idadi_stoo += (
                    sale_return.quantity_returned
                )

                bidhaa.save(
                    update_fields=[
                        "idadi_stoo"
                    ]
                )

            create_activity(
                request.user,
                (
                    "Return imeidhinishwa: "
                    f"{sale.bidhaa.jina_la_bidhaa} × "
                    f"{sale_return.quantity_returned}, "
                    f"Refund TZS "
                    f"{sale_return.refund_amount:,.2f}"
                ),
                "refund",
            )

    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("ripoti")
    except SaleReturn.DoesNotExist:
        messages.error(
            request,
            _("Return hiyo haikupatikana."),
        )
        return redirect("ripoti")

    except Exception:
        logger.exception(
            "Sale return approval failed: return_id=%s user=%s",
            return_id,
            request.user.username,
        )

        messages.error(
            request,
            (
                _("Refund haijaidhinishwa "
                "kwa sasa. Tafadhali jaribu tena.")
            ),
        )

        return redirect(
            "ripoti"
        )

    messages.success(
        request,
        (
            _("Return imeidhinishwa, "
            "stock imerudishwa na "
            "refund imerekodiwa.")
        ),
    )

    return redirect(
        "ripoti"
    )


@login_required(login_url="login")
def reject_sale_return(
    request,
    return_id,
):
    if request.method != "POST":
        messages.error(
            request,
            _("Tumia POST kukataa refund."),
        )
        return redirect("ripoti")

    role = get_profile_role(
        request.user
    )

    if role != "admin" and not request.user.is_superuser:
        messages.error(
            request,
            _("Huna mamlaka ya kukataa refund."),
        )
        return redirect(
            "ripoti"
        )

    duka = get_store_profile(request)
    if duka is None:
        messages.error(request, _("Biashara ya mtumiaji haijapatikana."))
        return redirect("ripoti")

    sale_return = get_object_or_404(
        SaleReturn,
    SalePayment,
        pk=return_id,
        status="PENDING",
        sale__duka=duka,
    )

    sale_return.status = "REJECTED"

    sale_return.approved_by = (
        request.user
    )

    sale_return.approved_at = (
        timezone.now()
    )

    sale_return.save(
        update_fields=[
            "status",
            "approved_by",
            "approved_at",
        ]
    )

    create_activity(
        request.user,
        (
            f"Refund imekataliwa: "
            f"Return #{sale_return.id}"
        ),
        "refund",
    )

    messages.info(
        request,
        _("Refund imekataliwa."),
    )

    return redirect(
        "ripoti"
    )
    
@login_required(login_url="login")
@require_POST
def upload_profile_picture(request):
    try:
        image_data = (request.POST.get("image_data") or "").strip()
        if not image_data:
            return JsonResponse({
                "status": "error",
                "message": _("Hakuna picha iliyopokelewa"),
            }, status=400)

        # Keep the existing data-URI upload contract, but validate it strictly.
        try:
            header, imgstr = image_data.split(";base64,", 1)
        except ValueError:
            return JsonResponse({
                "status": "error",
                "message": _("Format ya picha si sahihi."),
            }, status=400)

        mime_type = header.removeprefix("data:").strip().lower()
        allowed_types = {
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }
        ext = allowed_types.get(mime_type)
        if not ext:
            return JsonResponse({
                "status": "error",
                "message": _("Tumia JPG, PNG au WEBP."),
            }, status=400)

        try:
            raw = base64.b64decode(imgstr, validate=True)
        except (ValueError, base64.binascii.Error):
            return JsonResponse({
                "status": "error",
                "message": _("Picha iliyotumwa si sahihi."),
            }, status=400)

        max_bytes = 5 * 1024 * 1024
        if not raw or len(raw) > max_bytes:
            return JsonResponse({
                "status": "error",
                "message": _("Picha isiwe kubwa kuliko 5MB."),
            }, status=400)

        profile = getattr(request.user, "profile", None)
        if profile is None:
            profile = Profile.objects.create(user=request.user)

        profile.picha.save(
            f"profile_{request.user.id}.{ext}",
            ContentFile(raw),
            save=True,
        )

        return JsonResponse({"status": "success"})
    except Exception:
        logger.exception(
            "Profile picture upload failed for user=%s",
            getattr(request.user, "id", None),
        )
        return JsonResponse({
            "status": "error",
            "message": _("Imeshindikana kuhifadhi picha."),
        }, status=500)


@login_required(login_url="login")
@require_POST
def delete_profile_picture(request):
    """Delete the authenticated user's stored profile image, not just its preview."""
    profile, _ = Profile.objects.get_or_create(user=request.user)
    image = profile.picha
    if image and image.name:
        # FieldFile.delete removes the old object from the configured storage.
        image.delete(save=False)
    profile.picha = None
    profile.save(update_fields=["picha"])
    return JsonResponse({"ok": True, "removed": True})


@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def user_preferences_api(request):
    """Read or update validated, per-user UI preferences."""
    profile, _unused = Profile.objects.get_or_create(user=request.user)
    current = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}

    if request.method == "GET":
        return JsonResponse({"ok": True, "preferences": current})

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"ok": False, "message": _("Taarifa za mipangilio si sahihi.")}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"ok": False, "message": _("Taarifa za mipangilio si sahihi.")}, status=400)

    updated = dict(current)
    allowed_themes = {"light", "dark", "olive", "olive-dark", "mushroom", "mushroom-dark", "blue-glass", "blue-glass-dark", "graphite-grey", "graphite-grey-dark", "teal-velvet", "teal-velvet-dark", "system"}
    if "theme" in payload:
        theme = str(payload.get("theme") or "system").strip()
        if theme not in allowed_themes:
            return JsonResponse({"ok": False, "message": _("Muonekano uliochaguliwa haupo.")}, status=400)
        updated["theme"] = theme

    if "font_size" in payload:
        try:
            font_size = int(payload.get("font_size"))
        except (TypeError, ValueError):
            return JsonResponse({"ok": False, "message": _("Ukubwa wa maandishi si sahihi.")}, status=400)
        if font_size < 80 or font_size > 120 or font_size % 10:
            return JsonResponse({"ok": False, "message": _("Ukubwa wa maandishi lazima uwe kati ya 80 na 120.")}, status=400)
        updated["font_size"] = font_size

    if "sound_enabled" in payload:
        sound_enabled = payload.get("sound_enabled")
        if not isinstance(sound_enabled, bool):
            return JsonResponse({"ok": False, "message": _("Chaguo la sauti si sahihi.")}, status=400)
        updated["sound_enabled"] = sound_enabled

    if "notifications_muted" in payload:
        notifications_muted = payload.get("notifications_muted")
        if not isinstance(notifications_muted, bool):
            return JsonResponse({"ok": False, "message": _("Chaguo la mute si sahihi.")}, status=400)
        updated["notifications_muted"] = notifications_muted

    profile.ui_preferences = updated
    profile.save(update_fields=["ui_preferences"])
    return JsonResponse({"ok": True, "preferences": updated})


@login_required(login_url="login")
@require_POST
def business_profile_settings_api(request):
    """Update the active business profile from the owner-only Settings popup."""
    if not user_can(request, "admin"):
        return JsonResponse({"ok": False, "message": _("Ni mmiliki au admin wa biashara pekee anayeruhusiwa kuhariri taarifa hizi.")}, status=403)

    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"ok": False, "message": _("Biashara haijapatikana.")}, status=404)

    jina_la_duka = (request.POST.get("jina_la_duka") or "").strip()
    business_type = (request.POST.get("business_type") or "").strip().upper()
    anwani = (request.POST.get("anwani_au_mahali") or "").strip()
    simu = (request.POST.get("simu") or "").strip()
    email = (request.POST.get("email") or "").strip().lower()
    tin = (request.POST.get("tin") or "").strip()
    tagline = (request.POST.get("tagline") or "").strip()
    terminal_name = (request.POST.get("terminal_name") or "").strip()
    receipt_footer = (request.POST.get("receipt_footer") or "").strip()

    if not jina_la_duka or len(jina_la_duka) > 150:
        return JsonResponse({"ok": False, "message": _("Jina la biashara linahitajika na lisizidi herufi 150.")}, status=400)
    if business_type not in dict(BUSINESS_TYPE_CHOICES):
        return JsonResponse({"ok": False, "message": _("Chagua aina sahihi ya biashara.")}, status=400)
    if len(anwani) > 150 or len(simu) > 30 or len(email) > 254 or len(tin) > 50 or len(tagline) > 200 or len(terminal_name) > 50 or len(receipt_footer) > 255:
        return JsonResponse({"ok": False, "message": _("Baadhi ya taarifa zimezidi urefu unaoruhusiwa.")}, status=400)
    if len(re.sub(r"\D+", "", simu)) < 7:
        return JsonResponse({"ok": False, "message": _("Weka namba sahihi ya simu ya biashara.")}, status=400)
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return JsonResponse({"ok": False, "message": _("Email ya biashara si sahihi.")}, status=400)

    logo = request.FILES.get("logo")
    if logo:
        if logo.size > 5 * 1024 * 1024:
            return JsonResponse({"ok": False, "message": _("Logo isiwe kubwa kuliko 5 MB.")}, status=400)
        if (logo.content_type or "").lower() not in {"image/png", "image/jpeg", "image/webp"}:
            return JsonResponse({"ok": False, "message": _("Logo itumie PNG, JPG au WEBP.")}, status=400)
        try:
            image = Image.open(logo)
            if image.format not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError("Unsupported image format")
            image.verify()
            logo.seek(0)
        except Exception:
            return JsonResponse({"ok": False, "message": _("Faili ya logo haionekani kuwa picha sahihi.")}, status=400)

    previous_business_type = duka.business_type
    duka.jina_la_duka = jina_la_duka
    duka.business_type = business_type
    duka.anwani_au_mahali = anwani or None
    duka.simu = simu
    duka.email = email or None
    duka.tin = tin or None
    duka.tagline = tagline or None
    duka.terminal_name = terminal_name or None
    duka.receipt_footer = receipt_footer
    update_fields = [
        "jina_la_duka", "business_type", "anwani_au_mahali", "simu", "email",
        "tin", "tagline", "terminal_name", "receipt_footer",
    ]
    if logo:
        duka.logo = logo
        update_fields.append("logo")
    duka.save(update_fields=update_fields)

    if previous_business_type != business_type:
        ensure_business_categories(business_type)

    return JsonResponse({"ok": True, "business_name": jina_la_duka})


@login_required(login_url="login")
@require_GET
def lock_screensaver_asset(request):
    """Stream only wallpaper files owned by the signed-in user's profile."""
    profile = Profile.objects.filter(user=request.user).only("lock_screensaver", "ui_preferences").first()
    if not profile:
        raise Http404

    wallpaper_id = (request.GET.get("id") or "").strip()
    wallpaper_name = ""
    if wallpaper_id:
        preferences = profile.ui_preferences if isinstance(profile.ui_preferences, dict) else {}
        gallery = preferences.get("lock_screensaver_gallery", [])
        item = next((entry for entry in gallery if isinstance(entry, dict) and entry.get("id") == wallpaper_id), None) if isinstance(gallery, list) else None
        if not item:
            raise Http404
        wallpaper_name = str(item.get("path") or "")
        if not re.fullmatch(rf"screensavers/user_{request.user.pk}/[a-f0-9]{{32}}\.(?:jpg|jpeg|png|webp|mp4)", wallpaper_name):
            raise Http404
        storage = profile.lock_screensaver.storage
        try:
            media_file = storage.open(wallpaper_name, "rb")
        except (OSError, ValueError):
            raise Http404
    else:
        if not profile.lock_screensaver:
            raise Http404
        wallpaper_name = profile.lock_screensaver.name
        try:
            media_file = profile.lock_screensaver.open("rb")
        except (OSError, ValueError):
            raise Http404

    extension = os.path.splitext(wallpaper_name)[1].lower()
    content_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".mp4": "video/mp4",
    }.get(extension, "application/octet-stream")
    response = FileResponse(media_file, content_type=content_type)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = f'inline; filename="{os.path.basename(wallpaper_name)}"'
    return response


def _lock_screensaver_gallery_state(profile):
    """Return a sanitized per-account wallpaper gallery and active item id."""
    preferences = dict(profile.ui_preferences) if isinstance(profile.ui_preferences, dict) else {}
    raw_gallery = preferences.get("lock_screensaver_gallery", [])
    gallery = []
    owned_path_pattern = rf"screensavers/user_{profile.user_id}/[a-f0-9]{{32}}\.(?:jpg|jpeg|png|webp|mp4)"
    allowed_extensions = {".jpg", ".jpeg", ".png", ".webp", ".mp4"}
    if isinstance(raw_gallery, list):
        for item in raw_gallery:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            path = str(item.get("path") or "")
            extension = os.path.splitext(path)[1].lower()
            if not item_id or not re.fullmatch(r"[a-f0-9]{32}", item_id) or not re.fullmatch(owned_path_pattern, path) or extension not in allowed_extensions:
                continue
            media_type = "video" if extension == ".mp4" else "image"
            gallery.append({
                "id": item_id,
                "path": path,
                "name": str(item.get("name") or os.path.basename(path)),
                "type": media_type,
            })

    active_id = str(preferences.get("lock_screensaver_custom_id") or "")
    current_path = profile.lock_screensaver.name if profile.lock_screensaver else ""
    active_item = next((item for item in gallery if item["id"] == active_id and item["path"] == current_path), None)
    if current_path and not active_item:
        active_item = next((item for item in gallery if item["path"] == current_path), None)
        if not active_item:
            extension = os.path.splitext(current_path)[1].lower()
            if re.fullmatch(owned_path_pattern, current_path) and extension in allowed_extensions:
                active_item = {
                    "id": uuid.uuid4().hex,
                    "path": current_path,
                    "name": os.path.basename(current_path),
                    "type": "video" if extension == ".mp4" else "image",
                }
                gallery.append(active_item)
        if active_item:
            active_id = active_item["id"]
    elif active_item:
        active_id = active_item["id"]

    return preferences, gallery, active_id


def _lock_screensaver_gallery_payload(gallery):
    asset_url = reverse("lock_screensaver_asset")
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "type": item["type"],
            "url": f"{asset_url}?id={item['id']}",
        }
        for item in gallery
    ]


@login_required(login_url="login")
@require_POST
def lock_screensaver_api(request):
    """Select a built-in wallpaper or store/remove a validated user image."""
    profile = Profile.objects.get_or_create(user=request.user)[0]
    payload = {}
    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
    action = (request.POST.get("action") or (payload.get("action") if isinstance(payload, dict) else "") or "").strip().lower()
    system_presets = {"aurora", "dawn", "forest", "wallpaper-video"}

    preferences, gallery, active_custom_id = _lock_screensaver_gallery_state(profile)
    active_preset = preferences.get("lock_screensaver_preset")
    fallback_preset = preferences.get("lock_screensaver_fallback")
    if fallback_preset not in system_presets:
        fallback_preset = "aurora"

    if action == "set_timeout":
        raw_minutes = payload.get("minutes") if isinstance(payload, dict) else None
        try:
            minutes = int(raw_minutes)
        except (TypeError, ValueError):
            minutes = 0
        if minutes not in {5, 10, 15, 30, 60}:
            return JsonResponse({"ok": False, "message": _("Chagua muda wa kufunga kati ya dakika 5, 10, 15, 30 au 60.")}, status=400)
        preferences = dict(preferences)
        preferences["lock_timeout_minutes"] = minutes
        profile.ui_preferences = preferences
        profile.save(update_fields=["ui_preferences"])
        return JsonResponse({"ok": True, "minutes": minutes})

    if action == "select":
        preset = payload.get("preset") if isinstance(payload, dict) else ""
        if preset not in system_presets and not (preset == "custom" and profile.lock_screensaver):
            return JsonResponse({"ok": False, "message": _("Chagua wallpaper ya mfumo au picha uliyopakia.")}, status=400)
        preferences = dict(preferences)
        preferences["lock_screensaver_gallery"] = gallery
        if active_custom_id:
            preferences["lock_screensaver_custom_id"] = active_custom_id
        preferences["lock_screensaver_preset"] = preset
        if preset in system_presets:
            fallback_preset = preset
            preferences["lock_screensaver_fallback"] = preset
        profile.ui_preferences = preferences
        profile.save(update_fields=["ui_preferences"])
        custom_url = f"{reverse('lock_screensaver_asset')}?id={active_custom_id}" if profile.lock_screensaver and active_custom_id else (reverse("lock_screensaver_asset") if profile.lock_screensaver else "")
        custom_type = preferences.get("lock_screensaver_type", "image")
        return JsonResponse({"ok": True, "active_preset": preset, "fallback_preset": fallback_preset, "custom_url": custom_url, "custom_type": custom_type, "custom_id": active_custom_id, "gallery": _lock_screensaver_gallery_payload(gallery)})

    if action == "select_custom":
        custom_id = str(payload.get("wallpaper_id") or "") if isinstance(payload, dict) else ""
        if not custom_id:
            custom_id = active_custom_id
        item = next((entry for entry in gallery if entry["id"] == custom_id), None)
        if not item:
            return JsonResponse({"ok": False, "message": _("Wallpaper uliyopakia haipatikani tena. Pakia tena au chagua nyingine.")}, status=404)
        profile.lock_screensaver.name = item["path"]
        preferences["lock_screensaver_gallery"] = gallery
        preferences["lock_screensaver_preset"] = "custom"
        preferences["lock_screensaver_custom_id"] = item["id"]
        preferences["lock_screensaver_type"] = item["type"]
        profile.ui_preferences = preferences
        profile.save(update_fields=["lock_screensaver", "ui_preferences"])
        return JsonResponse({"ok": True, "active_preset": "custom", "fallback_preset": fallback_preset, "custom_id": item["id"], "custom_url": f"{reverse('lock_screensaver_asset')}?id={item['id']}", "custom_type": item["type"], "gallery": _lock_screensaver_gallery_payload(gallery)})

    if action == "remove":
        requested_id = str(payload.get("wallpaper_id") or "") if isinstance(payload, dict) else ""
        requested_item = next((item for item in gallery if item["id"] == requested_id), None)
        current_path = profile.lock_screensaver.name if profile.lock_screensaver else ""
        target_item = requested_item or next((item for item in gallery if item["path"] == current_path), None)
        if not target_item:
            return JsonResponse({"ok": False, "message": _("Chagua wallpaper uliyopakia unayotaka kuondoa.")}, status=400)
        old_name = target_item["path"]
        removes_active = old_name == current_path
        storage = profile.lock_screensaver.storage
        gallery = [item for item in gallery if item["path"] != old_name]
        preferences["lock_screensaver_gallery"] = gallery
        if removes_active:
            next_item = gallery[-1] if gallery else None
            if next_item:
                profile.lock_screensaver.name = next_item["path"]
                preferences["lock_screensaver_custom_id"] = next_item["id"]
                preferences["lock_screensaver_type"] = next_item["type"]
            else:
                profile.lock_screensaver = None
                preferences.pop("lock_screensaver_custom_id", None)
                preferences.pop("lock_screensaver_type", None)
                if active_preset == "custom":
                    active_preset = fallback_preset
                    preferences["lock_screensaver_preset"] = active_preset
        current_path = profile.lock_screensaver.name if profile.lock_screensaver else ""
        active_item = next((item for item in gallery if item["path"] == current_path), None)
        active_custom_id = active_item["id"] if active_item else ""
        if active_custom_id:
            preferences["lock_screensaver_custom_id"] = active_custom_id
            preferences["lock_screensaver_type"] = active_item["type"]
        else:
            preferences.pop("lock_screensaver_custom_id", None)
            preferences.pop("lock_screensaver_type", None)
        profile.ui_preferences = preferences
        profile.save(update_fields=["lock_screensaver", "ui_preferences"])
        if old_name:
            storage.delete(old_name)
        selected_fallback = active_preset if active_preset in system_presets else "aurora"
        custom_url = f"{reverse('lock_screensaver_asset')}?id={active_custom_id}" if active_custom_id else ""
        return JsonResponse({"ok": True, "removed_id": target_item["id"], "active_preset": active_preset, "fallback_preset": selected_fallback, "custom_id": active_custom_id, "custom_url": custom_url, "custom_type": active_item["type"] if active_item else "image", "gallery": _lock_screensaver_gallery_payload(gallery)})

    uploaded = request.FILES.get("screensaver")
    if uploaded is None:
        return JsonResponse({"ok": False, "message": _("Chagua picha au video ya MP4 kwanza.")}, status=400)

    from pathlib import Path

    original_name = os.path.basename(uploaded.name)
    original_extension = Path(uploaded.name).suffix.lower()
    uploaded.seek(0)
    header = uploaded.read(64)
    uploaded.seek(0)
    media_type = "image"
    if original_extension == ".mp4" and b"ftyp" in header[4:32]:
        media_type = "video"
        extension = "mp4"
        if uploaded.size > 25 * 1024 * 1024:
            return JsonResponse({"ok": False, "message": _("Video ya MP4 isizidi MB 25.")}, status=413)
    else:
        if uploaded.size > 8 * 1024 * 1024:
            return JsonResponse({"ok": False, "message": _("Picha ya screensaver isizidi MB 8.")}, status=413)
        try:
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(uploaded) as image_file:
                    image_format = image_file.format
                    width, height = image_file.size
                    image_file.verify()
        except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            return JsonResponse({"ok": False, "message": _("Faili hiyo si picha halali au video ya MP4.")}, status=400)

        extension_by_format = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
        extension = extension_by_format.get(image_format)
        if not extension:
            return JsonResponse({"ok": False, "message": _("Tumia picha ya JPG, PNG, WebP au video ya MP4.")}, status=400)
        if width < 320 or height < 180 or width * height > 30_000_000:
            return JsonResponse({"ok": False, "message": _("Picha lazima iwe angalau 320×180 na isiwe kubwa kupita kiasi.")}, status=400)

    uploaded.name = f"lock-screen.{extension}"
    preferences = dict(preferences)
    if active_preset in system_presets:
        fallback_preset = active_preset
    preferences["lock_screensaver_fallback"] = fallback_preset
    preferences["lock_screensaver_preset"] = "custom"
    preferences["lock_screensaver_type"] = media_type
    uploaded_name = uploaded.name
    uploaded.seek(0)
    profile.lock_screensaver.save(uploaded.name, uploaded, save=False)
    new_item = {
        "id": uuid.uuid4().hex,
        "path": profile.lock_screensaver.name,
        "name": original_name or os.path.basename(uploaded_name),
        "type": media_type,
    }
    gallery = [item for item in gallery if item["path"] != new_item["path"]]
    gallery.append(new_item)
    preferences["lock_screensaver_gallery"] = gallery
    preferences["lock_screensaver_custom_id"] = new_item["id"]
    profile.ui_preferences = preferences
    profile.save(update_fields=["lock_screensaver", "ui_preferences"])
    return JsonResponse({"ok": True, "active_preset": "custom", "fallback_preset": fallback_preset, "custom_id": new_item["id"], "custom_url": f"{reverse('lock_screensaver_asset')}?id={new_item['id']}", "custom_type": media_type, "gallery": _lock_screensaver_gallery_payload(gallery)})


@login_required(login_url="login")
@require_GET
def notifications_feed_api(request):
    """Lightweight tenant-scoped feed; does not execute the full dashboard view."""
    duka = get_store_profile(request)
    tenant_filter = Q(purchase_request__isnull=True)
    if duka is not None:
        tenant_filter |= Q(purchase_request__duka=duka)
    else:
        tenant_filter = Q(pk__in=[])

    # Read notifications stay in the database for audit/history, but are not
    # returned to the active inbox. Marking one as read therefore removes it
    # from the visible list without deleting the underlying business record.
    notified_order_ids = set(
        Notification.objects.filter(
            Q(recipient=request.user) & tenant_filter,
            purchase_request__isnull=False,
        ).values_list("purchase_request_id", flat=True)
    )
    records = list(
        Notification.objects.filter(Q(recipient=request.user) & Q(is_read=False) & tenant_filter)
        .select_related("purchase_request", "purchase_request__requested_by", "purchase_request__reviewed_by")
        .order_by("-created_at")[:50]
    )
    role = get_profile_role(request.user)
    profile = getattr(request.user, "profile", None)
    can_review_orders = role not in {"cashier", "stoo"} or request.user.is_staff or request.user.is_superuser
    can_review_purchase_requests = role == "admin" or request.user.is_staff or request.user.is_superuser
    severity_by_type = {
        "PURCHASE_REQUEST": "order",
        "LOW_STOCK": "warning",
        "SALE": "success",
        "STOCK": "info",
        "SYSTEM": "info",
    }
    alerts = []
    for row in records:
        title = row.title
        message = row.message
        if row.notification_type == "SYSTEM" and row.title == "Cash shift closed" and row.link_url and duka:
            from django.urls import resolve, Resolver404
            from .retail_views import cash_shift_notice
            from .models import CashShift
            try:
                match = resolve(row.link_url)
                shift = (CashShift.objects.select_related("cashier").filter(
                    pk=match.kwargs["shift_id"], duka=duka, closed_at__isnull=False
                ).first() if match.url_name == "cash_shift_report" else None)
            except (Resolver404, KeyError):
                shift = None
            if shift:
                title = _("Zamu imefungwa")
                message = cash_shift_notice(shift)
        elif row.notification_type == "SALE" and row.title == "Mauzo Mapya":
            actor = (row.message or "").split(" ", 1)[0]
            title = _("New sale")
            message = _("%(user)s completed a new sale.") % {"user": actor}
        elif row.notification_type == "PURCHASE_REQUEST" and row.purchase_request_id:
            purchase_request = row.purchase_request
            number = purchase_request.display_number
            if row.title == "Purchase Request Mpya":
                actor = getattr(purchase_request.requested_by, "username", "")
                title = _("New purchase request")
                message = _("%(user)s submitted purchase request %(number)s.") % {
                    "user": actor,
                    "number": number,
                }
            elif row.title == "Smart Reorder Request Mpya":
                actor = getattr(purchase_request.requested_by, "username", "")
                title = _("New smart reorder request")
                message = _("%(user)s created smart reorder request %(number)s.") % {
                    "user": actor,
                    "number": number,
                }
            elif row.title == "Purchase Request Imeidhinishwa":
                actor = getattr(purchase_request.reviewed_by, "username", "")
                title = _("Purchase request approved")
                message = _("Purchase request %(number)s was approved by %(user)s.") % {
                    "user": actor,
                    "number": number,
                }
            elif row.title == "Purchase Request Imekataliwa":
                actor = getattr(purchase_request.reviewed_by, "username", "")
                title = _("Purchase request rejected")
                message = _("Purchase request %(number)s was rejected by %(user)s.") % {
                    "user": actor,
                    "number": number,
                }
        alerts.append({
            "kind": "notification",
            "severity": severity_by_type.get(row.notification_type, "info"),
            "title": title,
            "message": message,
            "created_at": timezone.localtime(row.created_at).isoformat(),
            "is_read": row.is_read,
            "notification_id": row.pk,
            "read_url": reverse("notification_mark_read", args=[row.pk]),
            "delete_url": reverse("notification_delete", args=[row.pk]),
            "action_url": row.link_url or (reverse("dashboard") if row.purchase_request_id else ""),
            "purchase_request_id": (
                row.purchase_request_id
                if row.purchase_request_id and row.purchase_request.supplier_name
                else None
            ),
            "purchase_request_status": row.purchase_request.status if row.purchase_request_id else "",
            "can_review_purchase_request": can_review_purchase_requests,
        })

    # Cashiers and storekeepers use their dedicated workspaces. Purchase
    # request review alerts follow the same management-dashboard boundary.
    if duka is not None and can_review_orders:
        pending_orders = (
            PurchaseRequest.objects.filter(duka=duka, status="PENDING")
            .select_related("requested_by")
            .prefetch_related("items")
            .order_by("-created_at")[:20]
        )
        for order in pending_orders:
            if order.pk in notified_order_ids:
                continue
            requester = (
                order.requested_by.get_full_name().strip()
                if order.requested_by and order.requested_by.get_full_name()
                else (order.requested_by.username if order.requested_by else "TradeCore")
            )
            item_count = len(order.items.all())
            alerts.append({
                "kind": "order",
                "severity": "order",
                "title": _("New order request · %(number)s") % {"number": order.display_number},
                "message": _("%(requester)s submitted a purchase request. Items awaiting review: %(count)s.") % {
                    "requester": requester,
                    "count": item_count,
                },
                "created_at": timezone.localtime(order.created_at).isoformat(),
                "is_read": False,
                "is_live": True,
                "notification_id": None,
                "read_url": "",
                "alert_key": f"order:{order.pk}",
                "action_url": reverse("dashboard"),
                "purchase_request_id": order.pk if order.supplier_name else None,
                "purchase_request_status": order.status,
                "can_review_purchase_request": can_review_purchase_requests,
            })

    # Low-stock information is useful to storekeepers as well as management.
    can_view_stock_alerts = (
        role != "cashier"
        or bool(profile and (getattr(profile, "ruhusa_stoo", False) or getattr(profile, "ni_stoo", False)))
    )
    if duka is not None and can_view_stock_alerts:
        if getattr(duka, "inventory_location_mode", False):
            store_shop_totals = {
                row["bidhaa_id"]: int(row["total"] or 0)
                for row in ProductStock.objects.filter(
                    bidhaa__duka=duka,
                    location__duka=duka,
                    location__code__in=["store", "duka"],
                ).values("bidhaa_id").annotate(total=Sum("quantity"))
            }
            transit_totals = {
                row["bidhaa_id"]: int(row["total"] or 0)
                for row in StockTransferItem.objects.filter(
                    transfer__duka=duka,
                    transfer__completed_at__isnull=True,
                ).values("bidhaa_id").annotate(total=Sum("quantity"))
            }
            products = Bidhaa.objects.filter(duka=duka).only("id", "jina_la_bidhaa").order_by("jina_la_bidhaa")
            for product in products.iterator():
                quantity = store_shop_totals.get(product.pk, 0) + transit_totals.get(product.pk, 0)
                if quantity > 5:
                    continue
                alerts.append({
                    "kind": "stock",
                    "severity": "danger" if quantity == 0 else "warning",
                    "title": (
                        _("Out of stock · %(product)s") % {"product": product.jina_la_bidhaa}
                        if quantity == 0
                        else _("Low stock · %(product)s") % {"product": product.jina_la_bidhaa}
                    ),
                    "message": (
                        _("%(product)s is out of stock and needs replenishment.") % {"product": product.jina_la_bidhaa}
                        if quantity == 0
                        else _("%(count)s units remain. The low-stock threshold is 5 or fewer.") % {"count": quantity}
                    ),
                    "created_at": timezone.localtime(timezone.now()).isoformat(),
                    "is_read": False,
                    "is_live": True,
                    "notification_id": None,
                    "read_url": "",
                    "alert_key": f"stock:{product.pk}:{quantity}",
                    "action_url": reverse("stoo_bidhaa"),
                })
        else:
            products = (
                Bidhaa.objects.filter(duka=duka, idadi_stoo__lte=5)
                .only("id", "jina_la_bidhaa", "idadi_stoo")
                .order_by("idadi_stoo", "jina_la_bidhaa")
            )
            for product in products.iterator():
                quantity = int(product.idadi_stoo or 0)
                alerts.append({
                    "kind": "stock",
                    "severity": "danger" if quantity == 0 else "warning",
                    "title": (
                        _("Out of stock · %(product)s") % {"product": product.jina_la_bidhaa}
                        if quantity == 0
                        else _("Low stock · %(product)s") % {"product": product.jina_la_bidhaa}
                    ),
                    "message": (
                        _("%(product)s is out of stock and needs replenishment.") % {"product": product.jina_la_bidhaa}
                        if quantity == 0
                        else _("%(count)s units remain. The low-stock threshold is 5 or fewer.") % {"count": quantity}
                    ),
                    "created_at": timezone.localtime(timezone.now()).isoformat(),
                    "is_read": False,
                    "is_live": True,
                    "notification_id": None,
                    "read_url": "",
                    "alert_key": f"stock:{product.pk}:{quantity}",
                    "action_url": reverse("stoo_bidhaa"),
                })

    preferences = profile.ui_preferences if profile and isinstance(profile.ui_preferences, dict) else {}
    dismissed_live_alerts = set(str(value) for value in preferences.get("dismissed_live_alerts", []) if value)
    alerts = [item for item in alerts if item.get("kind") == "stock" or not item.get("alert_key") or item.get("alert_key") not in dismissed_live_alerts]
    alerts.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    # Keep actionable order messages above generated stock warnings in the bell.
    alerts.sort(key=lambda item: item.get("kind") == "stock")
    unread_count = Notification.objects.filter(
        Q(recipient=request.user) & Q(is_read=False) & tenant_filter
    ).count()
    live_count = sum(1 for item in alerts if item.get("kind") in {"order", "stock"})
    return JsonResponse({
        "ok": True,
        "alerts": alerts[:500],
        "unread_count": unread_count,
        "live_count": live_count,
        "alert_count": unread_count + live_count,
    }, json_dumps_params={"ensure_ascii": False})


def _set_welcome_state(request, welcome_type, user=None):
    """Prepare the existing TradeCore welcome modal for a one-time success state."""
    request.session["tradecore_welcome_type"] = welcome_type
    if user is not None:
        request.session["tradecore_welcome_user"] = str(
            user.get_full_name() or user.username or ""
        ).strip()
    request.session.modified = True


def _flutterwave_secret_key():
    return (getattr(settings, "FLW_SECRET_KEY", None) or os.getenv("FLW_SECRET_KEY", "")).strip()


def _flutterwave_secret_hash():
    return (getattr(settings, "FLW_SECRET_HASH", None) or os.getenv("FLW_SECRET_HASH", "")).strip()


def _payment_api_headers():
    secret_key = _flutterwave_secret_key()
    if not secret_key:
        raise RuntimeError("FLW_SECRET_KEY haijawekwa kwenye environment.")
    return {
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _normalize_tanzania_phone(value):
    digits = re.sub(r"\D+", "", str(value or ""))
    if digits.startswith("+255"):
        digits = digits[1:]
    if digits.startswith("255"):
        local = digits[3:]
    elif digits.startswith("0"):
        local = digits[1:]
    else:
        local = digits
    if len(local) != 9 or local[0] not in "67":
        return ""
    return f"255{local}"


_FLUTTERWAVE_NETWORKS = {
    "AIRTEL": {"label": "Airtel Money", "api": "Airtel"},
    "TIGO": {"label": "Tigo / Mixx by Yas", "api": "Tigo"},
    "HALOPESA": {"label": "HaloPesa", "api": "Halopesa"},
    "VODAFONE": {"label": "Vodacom M-Pesa", "api": "Vodafone"},
}


def _activate_payment_transaction(payment, gateway_payload, transaction_id=None):
    """Activate Premium exactly once after a verified successful gateway payment."""
    data = gateway_payload.get("data") if isinstance(gateway_payload, dict) else None
    data = data if isinstance(data, dict) else {}

    tx_ref = str(data.get("tx_ref") or payment.tx_ref).strip()
    status = str(data.get("status") or "").strip().lower()
    currency = str(data.get("currency") or payment.currency).upper()
    try:
        paid_amount = Decimal(str(data.get("amount")))
    except (InvalidOperation, TypeError, ValueError):
        paid_amount = Decimal("0.00")

    if tx_ref != payment.tx_ref:
        payment.status = "FAILED"
        payment.failure_reason = "Transaction reference haifanani."
        payment.gateway_payload = gateway_payload
        payment.gateway_status = status
        payment.save(update_fields=["status", "failure_reason", "gateway_payload", "gateway_status", "updated_at"])
        return False

    if status != "successful":
        mapped = "FAILED" if status in {"failed", "cancelled", "cancelled_by_user"} else "PENDING"
        payment.status = mapped
        payment.gateway_status = status
        payment.gateway_payload = gateway_payload
        if mapped == "FAILED":
            payment.failure_reason = str(data.get("processor_response") or "Malipo hayakukamilika.")[:255]
        payment.save(update_fields=["status", "gateway_status", "gateway_payload", "failure_reason", "updated_at"])
        return False

    if currency != payment.currency or paid_amount != payment.amount:
        payment.status = "FAILED"
        payment.failure_reason = "Amount au currency ya malipo haijathibitishwa."
        payment.gateway_payload = gateway_payload
        payment.gateway_status = status
        payment.save(update_fields=["status", "failure_reason", "gateway_payload", "gateway_status", "updated_at"])
        return False

    with transaction.atomic():
        locked = PaymentTransaction.objects.select_for_update().select_related("subscription").get(pk=payment.pk)
        if locked.status == "SUCCESSFUL":
            return True

        stored_meta = (
            locked.gateway_payload.get("_tradecore", {})
            if isinstance(locked.gateway_payload, dict)
            else {}
        )
        try:
            billing_months = int(stored_meta.get("billing_months") or 1)
        except (TypeError, ValueError):
            billing_months = 1

        expected_pricing = calculate_premium_pricing(billing_months)
        if locked.amount != expected_pricing["total"]:
            locked.status = "FAILED"
            locked.failure_reason = "Transaction amount haifanani na duration iliyochaguliwa."
            locked.save(update_fields=["status", "failure_reason", "updated_at"])
            return False

        now = timezone.now()
        merged_gateway_payload = dict(gateway_payload) if isinstance(gateway_payload, dict) else {}
        merged_gateway_payload["_tradecore"] = {
            "billing_months": billing_months,
            "unit_price": str(expected_pricing["unit_price"]),
            "discount": str(expected_pricing["discount"]),
            "standard_total": str(expected_pricing["standard_total"]),
        }

        locked.status = "SUCCESSFUL"
        locked.gateway_transaction_id = str(transaction_id or data.get("id") or "")
        locked.gateway_reference = str(data.get("flw_ref") or "")[:150]
        locked.gateway_status = status
        locked.gateway_payload = merged_gateway_payload
        locked.failure_reason = ""
        locked.completed_at = now
        locked.save(update_fields=[
            "status",
            "gateway_transaction_id",
            "gateway_reference",
            "gateway_status",
            "gateway_payload",
            "failure_reason",
            "completed_at",
            "updated_at",
        ])

        subscription = locked.subscription
        subscription.activate_premium(payment_time=now, months=billing_months)
        subscription.save(update_fields=[
            "plan_type",
            "is_active",
            "premium_start_date",
            "premium_end_date",
            "last_payment_at",
        ])

    return True


def _verify_flutterwave_transaction(transaction_id, expected_tx_ref):
    response = requests.get(
        f"https://api.flutterwave.com/v3/transactions/{int(transaction_id)}/verify",
        headers=_payment_api_headers(),
        timeout=20,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {"status": "error", "message": response.text[:255]}
    if response.status_code >= 400:
        raise RuntimeError(str(payload.get("message") or "Flutterwave verification failed."))

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or str(data.get("tx_ref") or "") != expected_tx_ref:
        raise RuntimeError("Verification reference haifanani na transaction ya TradeCore.")
    return payload


PREMIUM_STANDARD_MONTHLY = Decimal("20000.00")
PREMIUM_LONG_TERM_MONTHLY = Decimal("15000.00")
PREMIUM_LONG_TERM_THRESHOLD = 6
PREMIUM_MAX_MONTHS = 60


def calculate_premium_pricing(months):
    """Server-owned Premium pricing: 1-6 months at 20K/month, 7-60 at 15K/month."""
    try:
        months = int(months)
    except (TypeError, ValueError):
        raise ValueError(_("Idadi ya miezi si sahihi."))
    if months < 1 or months > PREMIUM_MAX_MONTHS:
        raise ValueError(f"Chagua kati ya mwezi 1 na miezi {PREMIUM_MAX_MONTHS}.")
    unit_price = (
        PREMIUM_LONG_TERM_MONTHLY
        if months > PREMIUM_LONG_TERM_THRESHOLD
        else PREMIUM_STANDARD_MONTHLY
    )
    standard_total = PREMIUM_STANDARD_MONTHLY * months
    total = unit_price * months
    return {
        "months": months,
        "unit_price": unit_price,
        "standard_total": standard_total,
        "discount": standard_total - total,
        "total": total,
        "long_term": months > PREMIUM_LONG_TERM_THRESHOLD,
    }


def premium_pricing_options():
    options = []
    for months, label, badge in (
        (1, "1 Mwezi", ""),
        (3, "3 Miezi", ""),
        (6, "6 Miezi", ""),
        (12, "12 Miezi", "Best Value"),
    ):
        pricing = calculate_premium_pricing(months)
        options.append({
            "months": pricing["months"],
            "label": label,
            "badge": badge,
            "unit_price": pricing["unit_price"],
            "standard_total": pricing["standard_total"],
            "discount": pricing["discount"],
            "total": pricing["total"],
            "monthly_display": f"{pricing['unit_price']:,.0f}",
            "total_display": f"{pricing['total']:,.0f}",
            "discount_display": f"{pricing['discount']:,.0f}",
        })
    return options


@login_required(login_url="login")
def billing_page(request):
    """Render the commercial TradeCore billing page."""
    monthly_price = PREMIUM_STANDARD_MONTHLY
    subscription = getattr(request.user, "subscription", None)
    return render(
        request,
        "billing.html",
        {
            "monthly_price": monthly_price,
            "monthly_price_display": f"{monthly_price:,.0f}",
            "subscription": subscription,
            "pricing_options": premium_pricing_options(),
            "premium_long_term_monthly_display": f"{PREMIUM_LONG_TERM_MONTHLY:,.0f}",
            "premium_max_months": PREMIUM_MAX_MONTHS,
            "trial_read_only": bool(
                subscription
                and subscription.plan_type == "TRIAL"
                and subscription.is_trial_expired
            ),
            "bank_name": (
                getattr(settings, "TRADECORE_BANK_NAME", None)
                or os.getenv("TRADECORE_BANK_NAME", "")
            ).strip(),
            "bank_account_name": (
                getattr(settings, "TRADECORE_BANK_ACCOUNT_NAME", None)
                or os.getenv("TRADECORE_BANK_ACCOUNT_NAME", "Meron Tech")
            ).strip(),
            "bank_account_number": (
                getattr(settings, "TRADECORE_BANK_ACCOUNT_NUMBER", None)
                or os.getenv("TRADECORE_BANK_ACCOUNT_NUMBER", "")
            ).strip(),
        },
    )


@login_required(login_url="login")
@require_POST
def initiate_mobile_payment(request):
    """Create a Tanzania mobile-money charge for the selected Premium duration."""
    network = (request.POST.get("network") or "").strip().upper()
    phone = _normalize_tanzania_phone(request.POST.get("phone_number"))
    try:
        pricing = calculate_premium_pricing(request.POST.get("months", "1"))
    except ValueError as exc:
        return JsonResponse({"status": "error", "message": str(exc)}, status=400)
    if network not in _FLUTTERWAVE_NETWORKS:
        return JsonResponse({"status": "error", "message": _("Chagua mtandao sahihi wa simu.")}, status=400)
    if not phone:
        return JsonResponse({"status": "error", "message": _("Weka namba sahihi ya Tanzania (06/07...).")}, status=400)

    subscription, _created = BusinessSubscription.objects.get_or_create(user=request.user)
    if subscription.plan_type == "PREMIUM" and not subscription.is_premium_expired:
        return JsonResponse({"status": "success", "state": "already_active", "message": _("TradeCore Premium yako bado iko active.")})

    recent_pending = (
        PaymentTransaction.objects
        .filter(
            user=request.user,
            method="MOBILE_MONEY",
            status__in=["INITIATED", "PENDING"],
            created_at__gte=timezone.now() - timedelta(minutes=10),
        )
        .order_by("-created_at")
        .first()
    )
    if recent_pending:
        return JsonResponse({
            "status": "success",
            "state": "pending",
            "tx_ref": recent_pending.tx_ref,
            "payment_id": recent_pending.id,
            "message": _("Tayari kuna ombi la malipo linalosubiriwa. Kamilisha prompt ya simu yako."),
        })

    email = (request.user.email or "").strip()
    if not email:
        return JsonResponse({"status": "error", "message": _("Account yako haina email. Ongeza email kabla ya kulipia Premium.")}, status=400)

    tx_ref = f"TC-PREM-{timezone.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:10].upper()}"
    payment = PaymentTransaction.objects.create(
        user=request.user,
        subscription=subscription,
        tx_ref=tx_ref,
        amount=pricing["total"],
        currency="TZS",
        method="MOBILE_MONEY",
        network=network,
        phone_number=phone,
        status="INITIATED",
    )

    payload = {
        "tx_ref": tx_ref,
        "amount": str(payment.amount),
        "currency": "TZS",
        "email": email,
        "phone_number": phone,
        "network": _FLUTTERWAVE_NETWORKS[network]["api"],
        "fullname": (request.user.get_full_name() or request.user.username or "TradeCore Customer").strip(),
        "meta": {
            "tradecore_user_id": str(request.user.id),
            "payment_id": str(payment.id),
            "plan": "PREMIUM",
            "billing_months": pricing["months"],
            "unit_price": str(pricing["unit_price"]),
            "discount": str(pricing["discount"]),
            "standard_total": str(pricing["standard_total"]),
        },
    }

    try:
        response = requests.post(
            "https://api.flutterwave.com/v3/charges?type=mobile_money_tanzania",
            headers=_payment_api_headers(),
            json=payload,
            timeout=20,
        )
        try:
            result = response.json()
        except ValueError:
            result = {"status": "error", "message": response.text[:255]}
    except requests.RequestException:
        logger.exception("Flutterwave mobile-money initiation failed for payment=%s", payment.id)
        payment.status = "FAILED"
        payment.failure_reason = "Huduma ya malipo haikupatikana kwa sasa."
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        return JsonResponse({"status": "error", "message": _("Huduma ya malipo haikupatikana kwa sasa. Jaribu tena.")}, status=502)
    except RuntimeError as exc:
        payment.status = "FAILED"
        payment.failure_reason = str(exc)[:255]
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        return JsonResponse({"status": "error", "message": _("Payment gateway haijawekwa vizuri kwenye server.")}, status=503)

    data = result.get("data") if isinstance(result, dict) else {}
    gateway_status = str(result.get("status") or "").lower()
    payment.gateway_payload = dict(result) if isinstance(result, dict) else {"gateway_result": result}
    payment.gateway_payload["_tradecore"] = {
        "billing_months": pricing["months"],
        "unit_price": str(pricing["unit_price"]),
        "discount": str(pricing["discount"]),
        "standard_total": str(pricing["standard_total"]),
    }
    payment.gateway_transaction_id = str(data.get("id") or "")
    payment.gateway_reference = str(data.get("flw_ref") or "")[:150]
    payment.gateway_status = str(data.get("status") or gateway_status)
    payment.status = "PENDING" if gateway_status == "success" else "FAILED"
    if payment.status == "FAILED":
        payment.failure_reason = str(result.get("message") or data.get("processor_response") or "Malipo hayakuanzishwa.")[:255]
    payment.save(update_fields=[
        "gateway_payload",
        "gateway_transaction_id",
        "gateway_reference",
        "gateway_status",
        "status",
        "failure_reason",
        "updated_at",
    ])

    if payment.status == "FAILED":
        return JsonResponse({"status": "error", "message": payment.failure_reason or "Malipo hayakuanzishwa."}, status=400)

    return JsonResponse({
        "status": "success",
        "state": "pending",
        "tx_ref": payment.tx_ref,
        "payment_id": payment.id,
        "message": _("Ombi la malipo limetumwa kwenye simu yako. Ingiza PIN kwenye prompt ya mtandao wako kukamilisha."),
    })


@login_required(login_url="login")
@require_GET
def mobile_payment_status(request):
    tx_ref = (request.GET.get("tx_ref") or "").strip()
    payment = get_object_or_404(PaymentTransaction, tx_ref=tx_ref, user=request.user)
    return JsonResponse({
        "status": "success",
        "payment_status": payment.status,
        "message": {
            "SUCCESSFUL": "Malipo yamepokelewa. Premium yako imeamilishwa.",
            "PENDING": "Bado tunasubiri uthibitisho wa malipo kutoka kwa mtandao.",
            "FAILED": payment.failure_reason or "Malipo hayajakamilika.",
        }.get(payment.status, "Tunasubiri majibu ya malipo."),
        "redirect_url": reverse("dashboard") if payment.status == "SUCCESSFUL" else "",
    })


@login_required(login_url="login")
@require_POST
def recheck_mobile_payment(request):
    tx_ref = (request.POST.get("tx_ref") or "").strip()
    payment = get_object_or_404(PaymentTransaction, tx_ref=tx_ref, user=request.user)
    if not payment.gateway_transaction_id:
        return JsonResponse({"status": "error", "message": _("Transaction bado haijapata reference ya gateway.")}, status=400)
    if payment.status == "SUCCESSFUL":
        return JsonResponse({"status": "success", "payment_status": "SUCCESSFUL", "redirect_url": reverse("dashboard")})
    try:
        payload = _verify_flutterwave_transaction(payment.gateway_transaction_id, payment.tx_ref)
        verified = _activate_payment_transaction(payment, payload, transaction_id=payment.gateway_transaction_id)
    except (requests.RequestException, RuntimeError, ValueError):
        logger.exception("Flutterwave payment recheck failed for payment=%s", payment.id)
        return JsonResponse({"status": "error", "message": _("Imeshindikana kuhakiki malipo kwa sasa. Jaribu tena.")}, status=502)

    return JsonResponse({
        "status": "success" if verified else "pending",
        "payment_status": payment.status,
        "message": "Malipo yamepokelewa. Premium yako imeamilishwa." if verified else "Bado hatujapata uthibitisho wa malipo.",
        "redirect_url": reverse("dashboard") if verified else "",
    })


@csrf_exempt
@require_POST
def flutterwave_webhook(request):
    """Verify Flutterwave signature, then server-verify and apply a payment exactly once."""
    secret_hash = _flutterwave_secret_hash()
    raw_body = request.body
    legacy_signature = request.headers.get("verif-hash")
    modern_signature = request.headers.get("flutterwave-signature")

    signature_valid = False
    if secret_hash and legacy_signature:
        signature_valid = hmac.compare_digest(str(legacy_signature), secret_hash)
    elif secret_hash and modern_signature:
        expected_signature = hmac.new(
            secret_hash.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).digest()
        expected_signature_b64 = base64.b64encode(expected_signature).decode("utf-8")
        signature_valid = hmac.compare_digest(str(modern_signature), expected_signature_b64)

    if not signature_valid:
        return HttpResponse(status=401)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HttpResponse(status=400)

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return HttpResponse(status=200)

    tx_ref = str(data.get("tx_ref") or "").strip()
    if not tx_ref:
        return HttpResponse(status=200)

    payment = PaymentTransaction.objects.filter(tx_ref=tx_ref).first()
    if payment is None:
        return HttpResponse(status=200)
    if payment.status == "SUCCESSFUL":
        return HttpResponse(status=200)

    transaction_id = data.get("id")
    try:
        if transaction_id:
            verified_payload = _verify_flutterwave_transaction(transaction_id, payment.tx_ref)
        else:
            verified_payload = payload
        _activate_payment_transaction(payment, verified_payload, transaction_id=transaction_id)
    except (requests.RequestException, RuntimeError, ValueError):
        logger.exception("Flutterwave webhook verification failed for tx_ref=%s", tx_ref)
        return HttpResponse(status=500)

    return HttpResponse(status=200)


@login_required(login_url="login")
@require_POST
def submit_bank_payment(request):
    """Record a bank transfer as pending; it never self-activates Premium."""
    try:
        pricing = calculate_premium_pricing(request.POST.get("months", "1"))
    except ValueError as exc:
        return JsonResponse({"status": "error", "message": str(exc)}, status=400)

    subscription, _unused = BusinessSubscription.objects.get_or_create(user=request.user)
    if subscription.plan_type == "PREMIUM" and not subscription.is_premium_expired:
        return JsonResponse({"status": "success", "state": "already_active", "message": _("TradeCore Premium yako bado iko active.")})

    recent_bank = (
        PaymentTransaction.objects
        .filter(
            user=request.user,
            method="BANK_TRANSFER",
            status="PENDING_BANK",
            created_at__gte=timezone.now() - timedelta(days=1),
        )
        .order_by("-created_at")
        .first()
    )
    if recent_bank:
        return JsonResponse({
            "status": "success",
            "state": "pending_bank",
            "reference": recent_bank.tx_ref,
            "message": _("Tayari kuna bank transfer pending yenye reference hii."),
        })

    tx_ref = f"TC-BANK-{timezone.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:10].upper()}"
    payment = PaymentTransaction.objects.create(
        user=request.user,
        subscription=subscription,
        tx_ref=tx_ref,
        amount=pricing["total"],
        currency="TZS",
        method="BANK_TRANSFER",
        status="PENDING_BANK",
        gateway_payload={
            "_tradecore": {
                "billing_months": pricing["months"],
                "unit_price": str(pricing["unit_price"]),
                "discount": str(pricing["discount"]),
                "standard_total": str(pricing["standard_total"]),
            }
        },
    )
    return JsonResponse({
        "status": "success",
        "state": "pending_bank",
        "reference": payment.tx_ref,
        "message": _("Transfer yako imewekwa pending. Premium itaamilishwa baada ya payment kuthibitishwa."),
    })



@login_required(login_url="login")
@require_http_methods(["GET", "POST"])
def daily_report_settings_api(request):
    """Read or persist the tenant's Daily Business Report preferences."""
    disabled_response = _communications_feature_disabled_response(json_response=True)
    if disabled_response is not None:
        return disabled_response
    denied = require_roles(request, "admin")
    if denied:
        return denied

    duka = get_store_profile(request)
    if not duka:
        return JsonResponse(
            {"status": "error", "message": _("Biashara haijapatikana.")},
            status=400,
        )

    report_settings, _unused = DailyReportSettings.objects.get_or_create(duka=duka)

    if request.method == "GET":
        return JsonResponse(
            {
                "status": "success",
                "settings": {
                    "enabled": report_settings.enabled,
                    "report_time": report_settings.report_time.strftime("%H:%M"),
                    "recipient_boss": report_settings.recipient_boss,
                    "recipient_manager": report_settings.recipient_manager,
                    "include_sales_summary": report_settings.include_sales_summary,
                    "include_payment_breakdown": report_settings.include_payment_breakdown,
                    "include_staff_performance": report_settings.include_staff_performance,
                    "include_products_sold": report_settings.include_products_sold,
                    "include_discounts": report_settings.include_discounts,
                    "include_markups": report_settings.include_markups,
                    "include_debts": report_settings.include_debts,
                    "include_transaction_details": report_settings.include_transaction_details,
                },
            }
        )

    raw_time = (request.POST.get("report_time") or "").strip()
    if raw_time:
        try:
            parsed_time = datetime.strptime(raw_time, "%H:%M").time()
        except ValueError:
            return JsonResponse(
                {"status": "error", "message": _("Muda wa ripoti si sahihi. Tumia mfumo wa Saa:Dakika.")},
                status=400,
            )
        report_settings.report_time = parsed_time

    def posted_bool(name):
        return (request.POST.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}

    if "enabled" in request.POST:
        report_settings.enabled = posted_bool("enabled")

    checkbox_fields = (
        "recipient_boss",
        "recipient_manager",
        "include_sales_summary",
        "include_payment_breakdown",
        "include_staff_performance",
        "include_products_sold",
        "include_discounts",
        "include_markups",
        "include_debts",
        "include_transaction_details",
    )
    for field in checkbox_fields:
        if field in request.POST:
            setattr(report_settings, field, posted_bool(field))

    report_settings.save()

    return JsonResponse(
        {
            "status": "success",
            "message": _("Mipangilio ya Daily Business Report imehifadhiwa."),
            "settings": {
                "enabled": report_settings.enabled,
                "report_time": report_settings.report_time.strftime("%H:%M"),
            },
        }
    )


@login_required(login_url="login")
@require_POST
def whatsapp_send_api(request):
    """Send one customer WhatsApp message through Momo Business."""
    disabled_response = _communications_feature_disabled_response(json_response=True)
    if disabled_response is not None:
        return disabled_response
    denied = require_roles(request, "admin")
    if denied:
        return denied

    duka = get_store_profile(request)
    if not duka:
        return JsonResponse(
            {"ok": False, "message": _("Biashara ya mtumiaji haijapatikana.")},
            status=400,
        )

    api_base = (
        getattr(settings, "MOMO_API_BASE_URL", "https://business.momo.tz/api/v3")
        or "https://business.momo.tz/api/v3"
    ).strip().rstrip("/")
    token = (getattr(settings, "MOMO_API_TOKEN", "") or "").strip()
    sender_id = (getattr(settings, "MOMO_WHATSAPP_SENDER_ID", "") or "").strip()

    if not token:
        return JsonResponse(
            {"ok": False, "message": _("Momo WhatsApp haijawekwa: MOMO_API_TOKEN haipo kwenye environment variables.")},
            status=503,
        )

    target = (request.POST.get("recipient") or "").strip()
    message_text = (request.POST.get("message") or "").strip()

    if target in {"", "all", "leo", "deni"}:
        return JsonResponse({"ok": False, "message": _("Chagua mteja mmoja kwa kutuma WhatsApp.")}, status=400)
    if not message_text:
        return JsonResponse({"ok": False, "message": _("Andika ujumbe kwanza.")}, status=400)
    if len(message_text) > 4096:
        return JsonResponse({"ok": False, "message": _("Ujumbe wa WhatsApp haupaswi kuzidi characters 4096.")}, status=400)

    digits = re.sub(r"\D", "", target)
    if digits.startswith("0") and len(digits) >= 10:
        digits = "255" + digits[1:]
    elif digits.startswith("7") and len(digits) >= 9:
        digits = "255" + digits
    if not digits.startswith("255") or len(digits) != 12:
        return JsonResponse({"ok": False, "message": _("Namba ya WhatsApp si sahihi. Tumia namba ya Tanzania.")}, status=400)

    variants = {target, digits, f"+{digits}", f"0{digits[3:]}"}
    customer_q = Q()
    for value in variants:
        customer_q |= Q(namba_ya_simu__iexact=value)
        customer_q |= Q(whatsapp_no__iexact=value)

    customer = Mteja.objects.filter(duka=duka).filter(customer_q).first()
    if not customer:
        return JsonResponse({"ok": False, "message": _("Mteja huyo hayupo kwenye biashara hii.")}, status=404)

    recipient = re.sub(r"\D", "", customer.whatsapp_no or customer.namba_ya_simu or "")
    if recipient.startswith("0") and len(recipient) >= 10:
        recipient = "255" + recipient[1:]
    elif recipient.startswith("7") and len(recipient) >= 9:
        recipient = "255" + recipient
    if not recipient.startswith("255") or len(recipient) != 12:
        return JsonResponse({"ok": False, "message": _("Namba ya WhatsApp ya mteja si sahihi.")}, status=400)

    store_name = (getattr(duka, "jina_la_duka", None) or "TradeCore").strip()
    message_text = (
        message_text.replace("{Jina}", customer.majina_kamili or "")
        .replace("{Duka}", store_name)
        .replace("{Deni}", f"{customer.outstanding_balance or 0:,.0f}")
    )

    payload = {"recipient": recipient, "message": message_text}
    if sender_id:
        payload["sender_id"] = sender_id

    try:
        response = requests.post(
            f"{api_base}/whatsapp/send",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )
        try:
            response_data = response.json()
        except ValueError:
            response_data = {"message": (response.text or "")[:500]}
    except requests.RequestException:
        logger.exception("Momo WhatsApp send failed: customer_id=%s user=%s", customer.id, request.user.username)
        CommunicationLog.objects.create(
            duka=duka, customer=customer, channel="WHATSAPP", message_type="MANUAL",
            recipient=f"+{recipient}", message=message_text, status="FAILED",
            error_message="Imeshindikana kuwasiliana na Momo WhatsApp API.", created_by=request.user,
        )
        return JsonResponse({"ok": False, "message": _("Imeshindikana kuwasiliana na Momo WhatsApp API kwa sasa.")}, status=502)

    messages_data = []
    if isinstance(response_data, dict):
        messages_data = (response_data.get("data") or {}).get("messages") or []
    first = messages_data[0] if messages_data else {}
    provider_id = str(first.get("uid") or first.get("id") or first.get("gateway_message_id") or "")[:255]
    provider_status = str(first.get("status") or "").lower()
    api_success = response.status_code in {200, 201, 202}
    delivery_ok = provider_status not in {"failed", "error"}
    log_status = "SENT" if api_success and delivery_ok else "FAILED"

    CommunicationLog.objects.create(
        duka=duka, customer=customer, channel="WHATSAPP", message_type="MANUAL",
        recipient=f"+{recipient}", message=message_text, status=log_status,
        provider_message_id=provider_id or None,
        provider_response={"status_code": response.status_code, "response": response_data},
        error_message=None if log_status == "SENT" else str(
            first.get("error_message") or (response_data.get("message") if isinstance(response_data, dict) else "") or "Momo WhatsApp imekataa ujumbe."
        ),
        created_by=request.user,
    )

    if log_status == "SENT":
        msg = (
            f"WhatsApp imewekwa kwenye queue kwa {customer.majina_kamili}."
            if provider_status == "queued"
            else f"WhatsApp imetumwa kwa {customer.majina_kamili}."
        )
        return JsonResponse({"ok": True, "message": msg, "customer": customer.majina_kamili})

    provider_message = str(
        first.get("error_message")
        or (response_data.get("message") if isinstance(response_data, dict) else "")
        or "Momo WhatsApp imekataa ujumbe."
    )[:500]
    return JsonResponse({"ok": False, "message": provider_message}, status=400)


@login_required(login_url="login")
@require_POST
def tuma_daily_report_whatsapp(request):
    """Send the approved daily-report WhatsApp template through Momo Business."""
    disabled_response = _communications_feature_disabled_response(json_response=True)
    if disabled_response is not None:
        return disabled_response
    denied = require_roles(request, "admin")
    if denied:
        return denied

    duka = get_store_profile(request)
    if not duka:
        return JsonResponse({"status": "error", "message": _("Biashara haijapatikana.")}, status=400)

    api_base = (
        getattr(settings, "MOMO_API_BASE_URL", "https://business.momo.tz/api/v3")
        or "https://business.momo.tz/api/v3"
    ).strip().rstrip("/")
    token = (getattr(settings, "MOMO_API_TOKEN", "") or "").strip()
    sender_id = (getattr(settings, "MOMO_WHATSAPP_SENDER_ID", "") or "").strip()
    template_name = (getattr(settings, "MOMO_DAILY_REPORT_TEMPLATE_NAME", "tradecore_daily_business_report") or "tradecore_daily_business_report").strip()
    template_language = (getattr(settings, "MOMO_DAILY_REPORT_TEMPLATE_LANGUAGE", "sw") or "sw").strip()

    if not token:
        return JsonResponse({"status": "error", "message": _("Momo WhatsApp haijawekwa: MOMO_API_TOKEN haipo kwenye environment variables.")}, status=503)

    leo = timezone.localdate()
    report = _daily_report_data(duka, leo)
    wateja_count = (
        Mauzo.objects.filter(duka=duka, tarehe_ya_mauzo__date=leo, mteja__isnull=False)
        .values("mteja_id").distinct().count()
    )

    try:
        if getattr(duka, "inventory_location_mode", False):
            ensure_inventory_locations(duka)
            stock_rows = ProductStock.objects.filter(location__duka=duka).select_related("bidhaa")
            stock_iliyopo = sum(
                (row.bidhaa.bei_ya_kuuzia or Decimal("0")) * int(row.quantity or 0)
                for row in stock_rows
            )
        else:
            stock_iliyopo = (
                Bidhaa.objects.filter(duka=duka)
                .aggregate(total=Sum(ExpressionWrapper(F("bei_ya_kuuzia") * F("idadi_stoo"), output_field=DecimalField(max_digits=14, decimal_places=2))))["total"]
                or Decimal("0")
            )
    except Exception:
        logger.exception("Daily report stock valuation failed")
        stock_iliyopo = Decimal("0")

    owner = getattr(duka, "mwenye_duka", None)
    jina_la_mpokeaji = (
        (owner.get_full_name().strip() if owner else "")
        or (owner.first_name.strip() if owner else "")
        or (owner.username if owner else "")
        or "Mteja"
    )
    biashara = (getattr(duka, "jina_la_duka", None) or "TradeCore").strip()
    tarehe_str = leo.strftime("%d %b %Y")
    mauzo_str = f"{report['gross_sales']:,.0f}"
    faida_str = f"{report['profit']:,.0f}"
    wateja_str = str(wateja_count)
    bidhaa_str = str(report["total_items"])
    matumizi_str = f"{report['expenses_total']:,.0f}"
    stock_str = f"{stock_iliyopo:,.0f}"
    report_token = _make_daily_report_token(duka, leo)

    recipient = re.sub(r"\D", "", (getattr(duka, "simu", None) or "").strip())
    if recipient.startswith("0"):
        recipient = "255" + recipient[1:]
    elif recipient.startswith("7"):
        recipient = "255" + recipient
    if not recipient.startswith("255") or len(recipient) != 12:
        return JsonResponse({"status": "error", "message": _("Namba ya WhatsApp ya biashara haijawekwa kwa mfumo sahihi wa Tanzania (+255...).")}, status=400)

    hour = timezone.localtime(timezone.now()).hour
    greeting = "Habari za asubuhi" if 5 <= hour < 12 else ("Habari za mchana" if 12 <= hour < 18 else "Habari za jioni")
    report_link = _tradecore_app_url(
        reverse("daily_report_pdf_public", args=[report_token])
    )

    payload = {
        "recipient": recipient,
        "message_type": "template",
        "template": {
            "name": template_name,
            "language": template_language,
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": f"{greeting} {jina_la_mpokeaji}"},
                        {"type": "text", "text": biashara},
                        {"type": "text", "text": tarehe_str},
                        {"type": "text", "text": mauzo_str},
                        {"type": "text", "text": faida_str},
                        {"type": "text", "text": wateja_str},
                        {"type": "text", "text": bidhaa_str},
                        {"type": "text", "text": matumizi_str},
                        {"type": "text", "text": stock_str},
                    ],
                },
                {
                    "type": "button",
                    "sub_type": "url",
                    "index": "0",
                    "parameters": [{"type": "text", "text": report_token}],
                },
            ],
        },
    }
    if sender_id:
        payload["sender_id"] = sender_id

    try:
        response = requests.post(
            f"{api_base}/whatsapp/send",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"},
            json=payload,
            timeout=30,
        )
        try:
            response_data = response.json()
        except ValueError:
            response_data = {"message": (response.text or "")[:500]}
    except requests.RequestException:
        logger.exception("Momo daily report request failed")
        return JsonResponse({"status": "error", "message": _("Imeshindikana kuwasiliana na Momo WhatsApp API kwa sasa.")}, status=502)

    messages_data = (response_data.get("data") or {}).get("messages") if isinstance(response_data, dict) else []
    messages_data = messages_data or []
    first = messages_data[0] if messages_data else {}
    provider_status = str(first.get("status") or "").lower()
    provider_id = str(first.get("uid") or first.get("id") or first.get("gateway_message_id") or "")[:255]
    api_success = response.status_code in {200, 201, 202}
    delivery_ok = provider_status not in {"failed", "error"}

    if api_success and delivery_ok:
        CommunicationLog.objects.create(
            duka=duka,
            customer=None,
            channel="WHATSAPP",
            message_type="DAILY_REPORT",
            recipient=f"+{recipient}",
            message=f"Daily Business Report — {biashara} — {tarehe_str}",
            status="SENT",
            provider_message_id=provider_id or None,
            provider_response={
                "status_code": response.status_code,
                "response": response_data,
            },
            error_message=None,
            created_by=request.user,
        )
        return JsonResponse({
            "status": "success",
            "message": "Ripoti imewekwa kwenye queue ya Momo WhatsApp." if provider_status == "queued" else "Ripoti imetumwa kupitia Momo WhatsApp.",
            "provider_message_id": provider_id,
            "provider_status": provider_status or "accepted",
            "report_url": report_link,
        })

    provider_message = str(
        first.get("error_message")
        or (response_data.get("message") if isinstance(response_data, dict) else "")
        or "Momo WhatsApp imekataa ripoti."
    )[:500]
    return JsonResponse({"status": "error", "message": provider_message}, status=400)


# =========================================================
# PHONE-AS-SCANNER — SHORT-LIVED DESKTOP/PHONE PAIRING
# Uses Django's existing DB-backed session table as the isolated
# pairing channel. No new model or websocket dependency required.
# =========================================================
_PHONE_SCANNER_SALT="tradecore-phone-scanner-v1"
_PHONE_SCANNER_TTL=300
_PHONE_SCANNER_MAX_SCANS=100


def _phone_scanner_signed_payload(token):
    try:
        payload=signing.loads(token,salt=_PHONE_SCANNER_SALT,max_age=_PHONE_SCANNER_TTL)
    except (BadSignature,SignatureExpired,TypeError,ValueError):
        return None
    if not isinstance(payload,dict):
        return None
    sid=str(payload.get("sid") or "").strip()
    pair_id=str(payload.get("pair_id") or "").strip()
    if not sid or not pair_id:
        return None
    return payload


def _phone_scanner_read(sid):
    row=Session.objects.filter(session_key=sid,expire_date__gt=timezone.now()).first()
    if not row:
        return None
    try:
        return SessionStore(session_key=sid).decode(row.session_data)
    except Exception:
        return None


def _phone_scanner_update(sid,updater):
    with transaction.atomic():
        row=(
            Session.objects
            .select_for_update()
            .filter(session_key=sid,expire_date__gt=timezone.now())
            .first()
        )
        if not row:
            return None
        store=SessionStore(session_key=sid)
        data=store.decode(row.session_data) or {}
        result=updater(data)
        row.session_data=store.encode(data)
        row.save(update_fields=["session_data"])
        return result


@login_required(login_url="login")
@require_POST
def phone_scanner_start(request):
    denied=require_roles(request,"admin","stoo")
    if denied:
        return denied

    duka=get_store_profile(request)
    if not duka:
        return JsonResponse({"ok":False,"message":_("Duka halijatambuliwa.")},status=400)

    pair_id=uuid.uuid4().hex
    store=SessionStore()
    store.create()
    sid=store.session_key

    now=int(time.time())
    store["tradecore_phone_scanner"]={
        "active":True,
        "pair_id":pair_id,
        "owner_id":int(request.user.id),
        "duka_id":int(duka.id),
        "created_at":now,
        "expires_at":now+_PHONE_SCANNER_TTL,
        "phone_last_seen":0,
        "scans":[],
        "next_seq":0,
    }
    store.set_expiry(_PHONE_SCANNER_TTL)
    store.save()

    request.session["tradecore_phone_scanner_sid"]=sid

    token=signing.dumps(
        {"sid":sid,"pair_id":pair_id},
        salt=_PHONE_SCANNER_SALT,
        compress=True,
    )
    phone_url = _tradecore_app_url(
        reverse("phone_scanner_page"), query={"token": token}
    )

    qr=qrcode.QRCode(version=None,box_size=8,border=3)
    qr.add_data(phone_url)
    qr.make(fit=True)
    qr_image=qr.make_image(fill_color="#4c1d95",back_color="#ffffff")
    qr_buffer=BytesIO()
    qr_image.save(qr_buffer,format="PNG")
    qr_data_url="data:image/png;base64,"+base64.b64encode(qr_buffer.getvalue()).decode("ascii")

    return JsonResponse({
        "ok":True,
        "phone_url":phone_url,
        "qr_data_url":qr_data_url,
        "expires_in":_PHONE_SCANNER_TTL,
        "pairing_id":pair_id,
    })


@login_required(login_url="login")
@require_GET
def phone_scanner_poll(request):
    denied=require_roles(request,"admin","stoo")
    if denied:
        return denied

    sid=str(request.session.get("tradecore_phone_scanner_sid") or "").strip()
    if not sid:
        return JsonResponse({"ok":False,"message":_("Hakuna phone scanner session.")},status=404)

    duka=get_store_profile(request)
    data=_phone_scanner_read(sid)
    if not data or not duka:
        return JsonResponse({"ok":False,"message":_("Pairing imekwisha.")},status=410)

    pair=data.get("tradecore_phone_scanner") or {}
    if (
        not pair.get("active")
        or int(pair.get("owner_id") or 0)!=int(request.user.id)
        or int(pair.get("duka_id") or 0)!=int(duka.id)
        or int(pair.get("expires_at") or 0)<=int(time.time())
    ):
        return JsonResponse({"ok":False,"message":_("Pairing imekwisha.")},status=410)

    try:
        cursor=max(0,int(request.GET.get("cursor") or 0))
    except (TypeError,ValueError):
        cursor=0

    scans=[
        item for item in (pair.get("scans") or [])
        if int(item.get("seq") or 0)>cursor
    ]
    last_seen=int(pair.get("phone_last_seen") or 0)

    return JsonResponse({
        "ok":True,
        "phone_online":(int(time.time())-last_seen)<=6,
        "scans":scans,
        "next_seq":int(pair.get("next_seq") or 0),
        "expires_in":max(0,int(pair.get("expires_at") or 0)-int(time.time())),
    })


@login_required(login_url="login")
@require_POST
def phone_scanner_stop(request):
    denied=require_roles(request,"admin","stoo")
    if denied:
        return denied

    sid=str(request.session.get("tradecore_phone_scanner_sid") or "").strip()
    if sid:
        def close_pair(data):
            pair=data.get("tradecore_phone_scanner") or {}
            pair["active"]=False
            data["tradecore_phone_scanner"]=pair
        _phone_scanner_update(sid,close_pair)

    request.session.pop("tradecore_phone_scanner_sid",None)
    return JsonResponse({"ok":True})


@require_GET
def phone_scanner_page(request):
    token=str(request.GET.get("token") or "").strip()
    payload=_phone_scanner_signed_payload(token)
    if not payload:
        response=render(request,"phone_scanner.html",{"valid_pairing":False,"pair_token":""},status=410)
        response["Cache-Control"]="no-store, no-cache, max-age=0"
        response["Pragma"]="no-cache"
        response["X-Robots-Tag"]="noindex, nofollow, noarchive"
        return response

    data=_phone_scanner_read(payload["sid"])
    pair=(data or {}).get("tradecore_phone_scanner") or {}
    valid=(
        bool(pair)
        and bool(pair.get("active"))
        and str(pair.get("pair_id") or "")==payload["pair_id"]
        and int(pair.get("expires_at") or 0)>int(time.time())
    )
    if not valid:
        response=render(request,"phone_scanner.html",{"valid_pairing":False,"pair_token":""},status=410)
        response["Cache-Control"]="no-store, no-cache, max-age=0"
        response["Pragma"]="no-cache"
        response["X-Robots-Tag"]="noindex, nofollow, noarchive"
        return response

    response=render(request,"phone_scanner.html",{"valid_pairing":True,"pair_token":token})
    response["Cache-Control"]="no-store, no-cache, max-age=0"
    response["Pragma"]="no-cache"
    response["X-Robots-Tag"]="noindex, nofollow, noarchive"
    return response


@require_POST
def phone_scanner_heartbeat(request):
    token=str(request.POST.get("token") or "").strip()
    payload=_phone_scanner_signed_payload(token)
    if not payload:
        return JsonResponse({"ok":False,"message":_("Pairing token si sahihi.")},status=410)

    def touch_pair(data):
        pair=data.get("tradecore_phone_scanner") or {}
        if (
            not pair.get("active")
            or str(pair.get("pair_id") or "")!=payload["pair_id"]
            or int(pair.get("expires_at") or 0)<=int(time.time())
        ):
            return False
        pair["phone_last_seen"]=int(time.time())
        data["tradecore_phone_scanner"]=pair
        return True

    ok=_phone_scanner_update(payload["sid"],touch_pair)
    if ok is not True:
        return JsonResponse({"ok":False,"message":_("Pairing imekwisha.")},status=410)
    return JsonResponse({"ok":True})


@require_POST
def phone_scanner_receive(request):
    token=str(request.POST.get("token") or "").strip()
    barcode=str(request.POST.get("barcode") or "").strip()
    payload=_phone_scanner_signed_payload(token)
    if not payload:
        return JsonResponse({"ok":False,"message":_("Pairing token si sahihi.")},status=410)
    if not barcode or len(barcode)>128 or any(ord(ch)<32 for ch in barcode):
        return JsonResponse({"ok":False,"message":_("Barcode si sahihi.")},status=400)

    now_ms=int(time.time()*1000)

    def receive(data):
        pair=data.get("tradecore_phone_scanner") or {}
        if (
            not pair.get("active")
            or str(pair.get("pair_id") or "")!=payload["pair_id"]
            or int(pair.get("expires_at") or 0)<=int(time.time())
        ):
            return None

        pair["phone_last_seen"]=int(time.time())
        scans=list(pair.get("scans") or [])
        last=scans[-1] if scans else {}
        if str(last.get("barcode") or "")==barcode and now_ms-int(last.get("at_ms") or 0)<1000:
            return {"seq":int(last.get("seq") or 0),"duplicate":True}

        seq=int(pair.get("next_seq") or 0)+1
        scans.append({"seq":seq,"barcode":barcode,"at_ms":now_ms})
        pair["next_seq"]=seq
        pair["scans"]=scans[-_PHONE_SCANNER_MAX_SCANS:]
        data["tradecore_phone_scanner"]=pair
        return {"seq":seq,"duplicate":False}

    result=_phone_scanner_update(payload["sid"],receive)
    if result is None:
        return JsonResponse({"ok":False,"message":_("Pairing imekwisha.")},status=410)
    return JsonResponse({"ok":True,**result})


# =========================================================
# TRADECORE CONTROL ROOM — OWNER / PLATFORM MONITORING
# =========================================================
def _control_money(value):
    """Compact TZS display for the private TradeCore owner dashboard."""
    value = Decimal(str(value or "0"))
    absolute = abs(value)
    if absolute >= Decimal("1000000000"):
        text = f"{value / Decimal('1000000000'):.1f}B"
    elif absolute >= Decimal("1000000"):
        text = f"{value / Decimal('1000000'):.1f}M"
    elif absolute >= Decimal("1000"):
        text = f"{value / Decimal('1000'):.1f}K"
    else:
        text = f"{value:.0f}"
    return text.replace(".0B", "B").replace(".0M", "M").replace(".0K", "K")


@require_http_methods(["GET", "POST"])
def control_room_login(request):
    """Sign in to the owner console without changing the POS login session."""
    if getattr(request, "control_room_user", None):
        return redirect("control_room")

    error = ""
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user and user.is_active and user.is_superuser:
            response = redirect("control_room")
            response.set_cookie(
                CONTROL_ROOM_COOKIE_NAME,
                make_control_room_token(user),
                max_age=CONTROL_ROOM_SESSION_MAX_AGE,
                httponly=True,
                secure=not settings.DEBUG,
                samesite="Lax",
                path=CONTROL_ROOM_COOKIE_PATH,
            )
            return response
        error = _("Jina la mtumiaji au nenosiri si sahihi, au akaunti hii haina ruhusa ya msimamizi wa mfumo.")

    return render(request, "control_room_login.html", {"error": error})


@require_POST
def control_room_logout(request):
    """End only the Control Room cookie; leave the POS login untouched."""
    response = redirect("control_room_login")
    response.delete_cookie(
        CONTROL_ROOM_COOKIE_NAME,
        path=CONTROL_ROOM_COOKIE_PATH,
        secure=not settings.DEBUG,
        samesite="Lax",
    )
    return response


@require_POST
def control_room_feedback_reply(request, feedback_id):
    """Save an official public reply from the separately authenticated owner console."""
    control_user = getattr(request, "control_room_user", None)
    if not control_user or not control_user.is_superuser:
        return HttpResponseForbidden("Access denied.")

    feedback = get_object_or_404(DemoFeedback, pk=feedback_id)
    reply = (request.POST.get("official_reply") or "").strip()
    if len(reply) > 2000:
        messages.error(request, _("Jibu lisizidi herufi 2,000."))
        return redirect(f"{reverse('control_room')}#feedback-reviews")

    feedback.official_reply = reply
    feedback.official_reply_by = control_user if reply else None
    feedback.official_reply_at = timezone.now() if reply else None
    feedback.save(update_fields=("official_reply", "official_reply_by", "official_reply_at", "updated_at"))
    messages.success(request, _("Jibu rasmi limehifadhiwa."))
    return redirect(f"{reverse('control_room')}#feedback-reviews")


@require_GET
def control_room(request):
    """Private owner-only operational dashboard for TradeCore."""
    if not getattr(request, "control_room_user", None):
        return HttpResponseForbidden("Access denied.")

    now = timezone.now()
    today = now.date()
    seven_days_ago = now - timedelta(days=7)
    thirty_days_ago = now - timedelta(days=30)
    five_minutes_ago = now - timedelta(minutes=5)

    # Platform-wide owner dashboard; do not change tenant-scoped business modules.
    users_qs = User.objects.filter(is_superuser=False)
    businesses_qs = Duka.objects.select_related("mwenye_duka").filter(mwenye_duka__is_superuser=False)
    subscriptions_qs = BusinessSubscription.objects.select_related("user")
    payments_qs = PaymentTransaction.objects.select_related("user", "subscription")

    q = (request.GET.get("q") or "").strip()
    if q:
        businesses_qs = businesses_qs.filter(
            Q(jina_la_duka__icontains=q)
            | Q(mwenye_duka__username__icontains=q)
            | Q(mwenye_duka__first_name__icontains=q)
            | Q(mwenye_duka__last_name__icontains=q)
            | Q(mwenye_duka__email__icontains=q)
        )

    total_users = users_qs.count()
    total_businesses = businesses_qs.count()
    registrations_today = users_qs.filter(date_joined__date=today).count()
    registrations_7d = users_qs.filter(date_joined__gte=seven_days_ago).count()
    registrations_30d = users_qs.filter(date_joined__gte=thirty_days_ago).count()

    online_users = Profile.objects.filter(
        user__is_superuser=False,
        muda_wa_mwisho__gte=five_minutes_ago,
    ).count()

    active_trial = subscriptions_qs.filter(
        plan_type="TRIAL",
        is_active=True,
        trial_start_date__lte=now,
        trial_start_date__gte=thirty_days_ago,
    ).count()
    active_premium = subscriptions_qs.filter(
        plan_type="PREMIUM",
        is_active=True,
        premium_end_date__gt=now,
    ).count()
    expired_trial = subscriptions_qs.filter(
        plan_type="TRIAL",
        trial_start_date__lt=thirty_days_ago,
    ).count()
    expired_premium = subscriptions_qs.filter(
        plan_type="PREMIUM",
    ).filter(Q(premium_end_date__isnull=True) | Q(premium_end_date__lte=now)).count()

    successful_payments = payments_qs.filter(status="SUCCESSFUL")
    revenue_total = successful_payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    revenue_today = successful_payments.filter(created_at__date=today).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    pending_payments = payments_qs.filter(status__in=["INITIATED", "PENDING", "PENDING_BANK"]).count()
    failed_payments = payments_qs.filter(status__in=["FAILED", "CANCELLED"]).count()

    recent_businesses = list(
        businesses_qs.select_related("mwenye_duka")
        .order_by("-mwenye_duka__date_joined")[:50]
    )
    recent_payments = list(payments_qs.order_by("-created_at")[:20])
    live_users = list(
        Profile.objects.select_related("user")
        .filter(user__is_superuser=False, muda_wa_mwisho__gte=five_minutes_ago)
        .order_by("-muda_wa_mwisho")[:20]
    )
    recent_feedback = list(
        DemoFeedback.objects.select_related("demo_session", "official_reply_by")
        .order_by("-created_at")[:40]
    )

    for business in recent_businesses:
        owner = business.mwenye_duka
        business.owner_name = owner.get_full_name().strip() or owner.username
        business.owner_email = owner.email or "—"
        business.joined_local = timezone.localtime(owner.date_joined)

    for payment in recent_payments:
        payment.display_amount = _control_money(payment.amount)
        payment.created_local = timezone.localtime(payment.created_at)
        payment.customer_name = payment.user.get_full_name().strip() or payment.user.username

    for profile in live_users:
        profile.live_name = profile.user.get_full_name().strip() or profile.user.username
        profile.live_since = timezone.localtime(profile.muda_wa_mwisho)

    context = {
        "title": "TradeCore Control Room",
        "query": q,
        "total_users": total_users,
        "total_businesses": total_businesses,
        "registrations_today": registrations_today,
        "registrations_7d": registrations_7d,
        "registrations_30d": registrations_30d,
        "online_users": online_users,
        "active_trial": active_trial,
        "active_premium": active_premium,
        "expired_trial": expired_trial,
        "expired_premium": expired_premium,
        "revenue_total": _control_money(revenue_total),
        "revenue_today": _control_money(revenue_today),
        "pending_payments": pending_payments,
        "failed_payments": failed_payments,
        "recent_businesses": recent_businesses,
        "recent_payments": recent_payments,
        "live_users": live_users,
        "recent_feedback": recent_feedback,
        "last_refresh": timezone.localtime(now),
    }
    return render(request, "control_room.html", context)
