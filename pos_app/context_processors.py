from datetime import date

from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ObjectDoesNotExist


def tradecore_feature_flags(request):
    """Expose small, deployment-controlled feature flags to templates."""
    user = getattr(request, "user", None)
    profile = None
    if user and getattr(user, "is_authenticated", False):
        try:
            profile = user.profile
        except ObjectDoesNotExist:
            profile = None

    is_admin = bool(
        user
        and getattr(user, "is_authenticated", False)
        and (user.is_superuser or getattr(profile, "ni_admin", False))
    )
    role = getattr(profile, "jukumu", None)
    shift_available = False
    shift_open = False
    if user and user.is_authenticated and profile:
        duka = getattr(user, "duka", None) or getattr(profile, "duka", None)
        if duka:
            from .models import CashShift
            from .retail_features import enabled
            shift_open = CashShift.objects.filter(duka=duka, cashier=user, closed_at__isnull=True).exists()
            shift_available = shift_open or (enabled(duka, "shift") and
                (is_admin or bool(profile.ruhusa_mauzo or profile.ni_cashier)))
    return {
        "season_greeting_enabled": bool(
            getattr(settings, "TRADECORE_SEASON_GREETING_ENABLED", False)
            and date(2026, 12, 1) <= timezone.localdate() <= date(2027, 1, 7)
        ),
        "cash_shift_available": shift_available,
        "cash_shift_open": shift_open,
        "communications_enabled": bool(
            getattr(settings, "TRADECORE_COMMUNICATIONS_ENABLED", False)
        ),
        "pwa_can_dashboard": is_admin,
        "pwa_can_staff": is_admin,
        "pwa_can_sales": is_admin or bool(profile and (profile.ruhusa_mauzo or role == "cashier")),
        "pwa_can_stock": is_admin or bool(profile and (profile.ruhusa_stoo or role == "stoo")),
        "pwa_can_expenses": is_admin or bool(profile and profile.ruhusa_matumizi),
        "pwa_can_customers": is_admin or bool(profile and profile.ruhusa_wateja),
        "pwa_can_reports": is_admin,
        "pwa_can_communications": is_admin or bool(profile and profile.ruhusa_mawasiliano),
    }
