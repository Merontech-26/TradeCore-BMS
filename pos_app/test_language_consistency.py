from datetime import date
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.translation import override, gettext
from .models import Duka
from .retail_catalog import sale_quantity
from .views import _daily_whatsapp_message, _build_daily_report_pdf


class LanguageConsistencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="language_owner", password="test-password")
        cls.shop = Duka.objects.create(mwenye_duka=cls.owner, jina_la_duka="Language Test", business_features={"shift": True})
        cls.owner.profile.duka = cls.shop
        cls.owner.profile.ni_admin = True
        cls.owner.profile.save()

    def test_switch_and_javascript_catalog(self):
        self.client.force_login(self.owner)
        for code, expected in (("en", "Set discount"), ("sw", "Weka punguzo")):
            with self.subTest(language=code):
                response = self.client.post(reverse("set_language"), {"language": code, "next": reverse("mauzo")})
                self.assertEqual(response.status_code, 302)
                page = self.client.get(reverse("mauzo"))
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.wsgi_request.LANGUAGE_CODE, code)
                catalog = self.client.get(reverse("tradecore_jsi18n"))
                self.assertEqual(catalog.status_code, 200)
                with override(code):
                    self.assertEqual(gettext("Weka punguzo"), expected)
                if code == "en":
                    self.assertTrue('"Weka punguzo": "Set discount"' in catalog.content.decode())
                self.assertIn("no-store", catalog.headers["Cache-Control"])
                self.assertContains(page, 'gettext("Weka punguzo")')

    def test_validation_uses_active_language(self):
        for code, expected in (("en", "Invalid quantity."), ("sw", "Kiasi si sahihi.")):
            with self.subTest(language=code), override(code):
                with self.assertRaises(ValueError) as exc:
                    sale_quantity("not a number")
                self.assertEqual(str(exc.exception), expected)

    @override_settings(TRADECORE_COMMUNICATIONS_ENABLED=True)
    def test_pages_render_in_both_languages(self):
        self.client.force_login(self.owner)
        for code in ("en", "sw"):
            self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = code
            for name in ("dashboard", "mauzo", "stoo_bidhaa", "wateja", "wafanyakazi", "ujumbe", "ripoti",
                         "business_features", "cash_shift"):
                with self.subTest(language=code, page=name):
                    response = self.client.get(reverse(name))
                    self.assertEqual(response.status_code, 200)

    def test_report_language(self):
        report = {
            "date": date(2026, 12, 20), "total_items": 0, "gross_sales": 0, "cogs": 0,
            "profit": 0, "expenses_total": 0, "balance": 0, "product_rows": [],
            "sales_rows": [], "stock_in_rows": [], "transfer_rows": [], "movements": [],
            "expense_rows": [], "closing_stock_rows": [], "stock_in_count": 0,
            "transfer_count": 0, "adjustment_count": 0,
        }
        with override("en"):
            self.assertIn("FINANCIAL SUMMARY", _daily_whatsapp_message(report, "Shop"))
            self.assertNotIn("MUHTASARI WA FEDHA", _daily_whatsapp_message(report, "Shop"))
            self.assertTrue(_build_daily_report_pdf(self.shop, report["date"]).startswith(b"%PDF"))
        with override("sw"):
            self.assertIn("MUHTASARI WA FEDHA", _daily_whatsapp_message(report, "Shop"))
            self.assertTrue(_build_daily_report_pdf(self.shop, report["date"]).startswith(b"%PDF"))
