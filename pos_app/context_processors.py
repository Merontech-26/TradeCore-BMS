from django.conf import settings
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
    return {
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
