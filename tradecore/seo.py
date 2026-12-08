"""Public TradeCore marketing and search-crawler endpoints.

Only the public product landing page is listed in the sitemap. Authenticated
application pages remain noindex and are never included here.
"""

from xml.sax.saxutils import escape

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.db.models import Avg, Count
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from pos_app.demo_services import cleanup_expired_demo_sessions
from pos_app.models import DemoFeedback, DemoSession, Duka
from pos_app.tanzania_locations import TANZANIA_LOCATIONS


def _site_origin():
    return getattr(settings, "TRADECORE_PUBLIC_SITE_URL", "https://merontech.co.tz").rstrip("/")


def _public_landing_url():
    return f"{_site_origin()}/tradecore/"


@never_cache
@require_GET
def tradecore_public_home(request):
    """Public, server-rendered page intended for visitors and search engines."""
    cleanup_expired_demo_sessions()
    language_code = "en" if str(getattr(request, "LANGUAGE_CODE", "sw")).lower().startswith("en") else "sw"
    canonical_url = _public_landing_url()
    hero_image_url = f"{_site_origin()}{static('tradecore_market_welcome_banner.png')}"
    active_demo = None
    token = request.session.get("tradecore_demo_token")
    if request.user.is_authenticated and token:
        active_demo = DemoSession.objects.filter(
            token=token,
            user=request.user,
            expires_at__gt=timezone.now(),
        ).first()

    feedback_stats = DemoFeedback.objects.aggregate(
        rating_average=Avg("rating"),
        rating_count=Count("id"),
    )
    business_count = (
        Duka.objects.filter(mwenye_duka__subscription__is_active=True)
        .exclude(mwenye_duka__tradecore_demo_session__isnull=False)
        .count()
    )
    feedback_comments = list(
        DemoFeedback.objects.filter(
            allow_public_display=True,
            language_code=language_code,
        ).exclude(comment="").select_related("demo_session").order_by("-created_at")[:6]
    )
    demo_feedback = DemoFeedback.objects.filter(demo_session=active_demo).first() if active_demo else None
    quick_demo_values = request.session.pop("quick_demo_form_values", {})
    quick_demo_form_open = request.session.pop("quick_demo_form_open", False)
    feedback_form_values = request.session.pop("feedback_form_values", {})
    feedback_form_open = request.session.pop("feedback_form_open", False)
    if not feedback_form_values:
        pending_feedback = request.session.get("pending_demo_feedback_values")
        if pending_feedback:
            feedback_form_values = pending_feedback
            feedback_form_open = True
    if not feedback_form_values and demo_feedback:
        feedback_form_values = {
            "display_name": demo_feedback.display_name or active_demo.username,
            "business_name": demo_feedback.business_name or active_demo.business_name,
            "rating": str(demo_feedback.rating),
            "region": demo_feedback.region,
            "district": demo_feedback.district,
            "comment": demo_feedback.comment,
            "allow_public_display": demo_feedback.allow_public_display,
        }
    return render(request, "public/tradecore_landing.html", {
        "canonical_url": canonical_url,
        "site_origin": _site_origin(),
        "hero_image_url": hero_image_url,
        "google_site_verification": getattr(settings, "GOOGLE_SITE_VERIFICATION", ""),
        "business_count": business_count,
        "rating_average": feedback_stats["rating_average"],
        "rating_count": feedback_stats["rating_count"],
        "feedback_comments": feedback_comments,
        "active_demo": active_demo,
        "demo_username": request.session.get("demo_username", ""),
        "demo_business_name": request.session.get("demo_business_name", ""),
        "demo_has_feedback": bool(demo_feedback),
        "quick_demo_values": quick_demo_values,
        "quick_demo_form_open": quick_demo_form_open,
        "feedback_form_values": feedback_form_values,
        "feedback_form_open": feedback_form_open,
        "tanzania_locations": TANZANIA_LOCATIONS,
    })


@require_GET
def robots_txt(request):
    """Allow the public product page and static assets; avoid crawler noise on APIs."""
    body = "\n".join([
        "User-agent: *",
        "Allow: /tradecore/",
        "Allow: /static/",
        "Disallow: /admin/",
        "Disallow: /api/",
        "Disallow: /notifications/",
        "Disallow: /purchase-requests/",
        "Disallow: /returns/",
        "Disallow: /billing/mobile/",
        "Disallow: /upload_profile_picture/",
        "Disallow: /delete_profile_picture/",
        "Disallow: /ujumbe/whatsapp/send/",
        f"Sitemap: {_site_origin()}/sitemap.xml",
        "",
    ])
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


@require_GET
def sitemap_xml(request):
    """A focused sitemap containing only the public, indexable TradeCore page."""
    location = escape(_public_landing_url())
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{location}</loc></url>\n"
        '</urlset>\n'
    )
    return HttpResponse(body, content_type="application/xml; charset=utf-8")
