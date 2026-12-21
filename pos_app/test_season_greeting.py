from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import translation

from .context_processors import tradecore_feature_flags


class SeasonGreetingTests(SimpleTestCase):
    def flags(self, day):
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        with patch("pos_app.context_processors.timezone.localdate", return_value=day):
            return tradecore_feature_flags(request)

    @override_settings(TRADECORE_SEASON_GREETING_ENABLED=True)
    def test_window_and_translations(self):
        self.assertFalse(self.flags(date(2026, 11, 30))["season_greeting_enabled"])
        self.assertTrue(self.flags(date(2026, 12, 21))["season_greeting_enabled"])
        self.assertTrue(self.flags(date(2027, 1, 7))["season_greeting_enabled"])
        self.assertFalse(self.flags(date(2027, 1, 8))["season_greeting_enabled"])
        for language, greeting in (
            ("en", "Merry Christmas and Happy New Year"),
            ("sw", "Krismasi Njema na Heri ya Mwaka Mpya"),
            ("fr", "Joyeux Noël et bonne année"),
            ("es", "Feliz Navidad y próspero Año Nuevo"),
            ("ar", "عيد ميلاد مجيد وعام جديد سعيد"),
        ):
            with self.subTest(language=language), translation.override(language):
                html = render_to_string("partials/season_greeting.html", {"season_greeting_enabled": True})
                self.assertIn(greeting, html)

    @override_settings(TRADECORE_SEASON_GREETING_ENABLED=False)
    def test_disabled(self):
        self.assertFalse(self.flags(date(2026, 12, 21))["season_greeting_enabled"])
        html = render_to_string("partials/season_greeting.html", {"season_greeting_enabled": False})
        self.assertNotIn("tc-season", html)

    def test_snowfall_and_loading_follow_season_flag(self):
        context = {"season_greeting_enabled": True}
        greeting = render_to_string("partials/season_greeting.html", context)
        snowfall = render_to_string("partials/season_snowfall.html", context)
        loading = render_to_string("partials/tradecore_auth_launch_screen.html", context)
        self.assertIn("tc-festive-tree", greeting)
        self.assertIn("tc-falling-flake", snowfall)
        self.assertIn("tc-snow-impact", snowfall)
        self.assertNotIn("tc-season-garland", loading)
        context["season_greeting_enabled"] = False
        self.assertNotIn("tc-snowfall", render_to_string("partials/season_snowfall.html", context))
