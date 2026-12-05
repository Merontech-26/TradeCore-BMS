"""Independent authentication boundary for the owner-only Control Room."""

import hmac
import logging

from django.contrib.auth.views import redirect_to_login
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.signing import BadSignature, SignatureExpired
from django.http import HttpResponseForbidden

logger = logging.getLogger("tradecore.control_room_security")

CONTROL_ROOM_COOKIE_NAME = "tradecore_control_room"
CONTROL_ROOM_COOKIE_PATH = "/control/"
CONTROL_ROOM_COOKIE_SALT = "tradecore.control-room.auth.v1"
CONTROL_ROOM_SESSION_MAX_AGE = 8 * 60 * 60


def make_control_room_token(user):
    """Create a signed, password-reset-invalidated token for the separate console."""
    return signing.dumps(
        {"uid": user.pk, "auth_hash": user.get_session_auth_hash()},
        salt=CONTROL_ROOM_COOKIE_SALT,
    )


def _control_room_user_from_request(request):
    token = request.COOKIES.get(CONTROL_ROOM_COOKIE_NAME)
    if not token:
        return None
    user_model = get_user_model()
    try:
        payload = signing.loads(
            token,
            salt=CONTROL_ROOM_COOKIE_SALT,
            max_age=CONTROL_ROOM_SESSION_MAX_AGE,
        )
        user = user_model.objects.get(
            pk=payload["uid"],
            is_superuser=True,
            is_active=True,
        )
        token_auth_hash = str(payload.get("auth_hash") or "")
        if not hmac.compare_digest(token_auth_hash, user.get_session_auth_hash()):
            return None
        return user
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError, user_model.DoesNotExist):
        return None


class ControlRoomSecurityMiddleware:
    CONTROL_PREFIX = "/control/"
    LOGIN_PATH = "/control/login/"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith(self.CONTROL_PREFIX):
            return self.get_response(request)

        if request.path_info == self.LOGIN_PATH:
            request.control_room_user = _control_room_user_from_request(request)
            return self._harden_response(self.get_response(request))

        control_user = _control_room_user_from_request(request)
        if control_user is None:
            response = redirect_to_login(request.get_full_path(), login_url=self.LOGIN_PATH)
            if request.COOKIES.get(CONTROL_ROOM_COOKIE_NAME):
                response.delete_cookie(CONTROL_ROOM_COOKIE_NAME, path=CONTROL_ROOM_COOKIE_PATH)
            return self._harden_response(response)

        request.control_room_user = control_user
        if not getattr(control_user, "is_superuser", False):
            logger.warning(
                "CONTROL_ROOM_DENIED user=%s path=%s method=%s ip=%s",
                getattr(control_user, "username", ""),
                request.path,
                request.method,
                self._client_ip(request),
            )
            return self._harden_response(HttpResponseForbidden("Access denied."))

        logger.info(
            "CONTROL_ROOM_ACCESS user=%s path=%s method=%s ip=%s",
            getattr(control_user, "username", ""),
            request.path,
            request.method,
            self._client_ip(request),
        )
        response = self.get_response(request)
        return self._harden_response(response)

    @staticmethod
    def _client_ip(request):
        # Forwarded IP is used for audit context only, never for authorization.
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.META.get("REMOTE_ADDR", "")

    @staticmethod
    def _harden_response(response):
        response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response["Pragma"] = "no-cache"
        response["Expires"] = "0"
        response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Content-Type-Options"] = "nosniff"
        # Control Room's JavaScript is served as a same-origin static asset.
        # No inline script or inline event handlers are required by its template.
        response["Content-Security-Policy"] = (
            "default-src 'none'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "form-action 'self'; "
            "base-uri 'none'; "
            "object-src 'none'; "
            "frame-ancestors 'none'"
        )
        return response
