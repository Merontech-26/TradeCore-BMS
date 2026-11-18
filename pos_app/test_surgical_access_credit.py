import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from .inventory_services import add_stock, ensure_inventory_locations
from .models import Bidhaa, Duka, Kategoria, Mauzo, Mteja, Profile, SalePayment
from .tenant import tenant_scope
from .views import get_client_ip


class TradeCoreAccessCreditRepairTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser(
            username="surgical_owner", email="owner@example.test", password="test-password"
        )
        self.duka = Duka.objects.create(
            mwenye_duka=self.owner, jina_la_duka="Surgical Test Shop", inventory_location_mode=True
        )
        self.category = Kategoria.objects.create(jina="Test Electronics", business_type="GENERAL")
        self.product = Bidhaa.objects.create(
            duka=self.duka,
            kategoria=self.category,
            jina_la_bidhaa="Test Adapter",
            bei_ya_kununulia=Decimal("75.00"),
            bei_ya_kuuzia=Decimal("150.00"),
            idadi_stoo=0,
        )
        with tenant_scope(self.duka.pk):
            self.store_location, self.shop_location = ensure_inventory_locations(self.duka)
            add_stock(
                duka=self.duka, bidhaa=self.product, location=self.shop_location,
                quantity=10, actor=self.owner, reference="SURGICAL-CREDIT-SEED",
            )
        self.customer = Mteja.objects.create(
            duka=self.duka, majina_kamili="Test Customer", namba_ya_simu="0712345678"
        )
        self.cashier = User.objects.create_user(username="surgical_cashier", password="test-password")
        profile = self.cashier.profile
        profile.duka = self.duka
        profile.ni_cashier = True
        profile.ruhusa_mauzo = True
        profile.ruhusa_wateja = True
        profile.save(update_fields=["duka", "ni_cashier", "ruhusa_mauzo", "ruhusa_wateja"])
        self.cashier_client = Client()
        self.cashier_client.force_login(self.cashier)

    def test_cashier_customer_permission_opens_page_without_aggregate_financial_metrics(self):
        response = self.cashier_client.get(reverse("wateja"))

        self.assertEqual(response.status_code, 200)
        context = response.context[-1]
        for key in ("total_customers_today", "new_customers", "vip_customers", "outstanding_balance"):
            self.assertNotIn(key, context)
        self.assertFalse(context["can_view_customer_metrics"])
        self.assertNotContains(response, 'href="/wafanyakazi/"')

    def test_partial_sale_and_idempotent_repayment_update_customer_ledger(self):
        response = self.cashier_client.post(
            reverse("mauzo"),
            {
                "cart_data": json.dumps([{"id": self.product.pk, "qty": 1}]),
                "mteja_id": str(self.customer.pk),
                "payment_kind": "PARTIAL",
                "amount_paid": "50.00",
                "njia_ya_malipo": "CASH",
                "aina_ya_punguzo": "TZS",
                "aina_ya_ongezeko": "TZS",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 201, response.content.decode("utf-8"))
        sale = Mauzo.all_objects.get(mteja=self.customer)
        initial = SalePayment.all_objects.get(invoice_number=sale.namba_ya_invoice)
        self.assertEqual(initial.amount, Decimal("50.00"))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, Decimal("100.00"))

        repayment_url = reverse(
            "record_invoice_payment", args=[self.customer.pk, sale.namba_ya_invoice]
        )
        payload = {"amount": "40.00", "payment_method": "CASH", "idempotency_key": "repayment-test-key-001"}
        paid = self.cashier_client.post(repayment_url, payload)
        self.assertEqual(paid.status_code, 200, paid.content.decode("utf-8"))
        self.assertEqual(paid.json()["amount_paid"], "90.00")
        self.assertEqual(paid.json()["remaining_balance"], "60.00")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, Decimal("60.00"))

        retry = self.cashier_client.post(repayment_url, payload)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json()["duplicate"])
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.outstanding_balance, Decimal("60.00"))

    def test_customer_permission_without_sales_permission_cannot_record_repayment(self):
        limited = User.objects.create_user(username="customers_only", password="test-password")
        profile = limited.profile
        profile.duka = self.duka
        profile.ruhusa_wateja = True
        profile.save(update_fields=["duka", "ruhusa_wateja"])
        client = Client()
        client.force_login(limited)

        response = client.post(
            reverse("record_invoice_payment", args=[self.customer.pk, "UNKNOWN-INVOICE"]),
            {"amount": "1", "payment_method": "CASH", "idempotency_key": "repayment-auth-key-001"},
        )

        self.assertEqual(response.status_code, 403)

    def test_repayment_endpoint_rejects_another_tenants_customer(self):
        other_owner = User.objects.create_user(username="other_surgical_owner", password="test-password")
        other_duka = Duka.objects.create(mwenye_duka=other_owner, jina_la_duka="Other Shop")
        other_cashier = User.objects.create_user(username="other_surgical_cashier", password="test-password")
        profile = other_cashier.profile
        profile.duka = other_duka
        profile.ruhusa_mauzo = True
        profile.ruhusa_wateja = True
        profile.save(update_fields=["duka", "ruhusa_mauzo", "ruhusa_wateja"])
        client = Client()
        client.force_login(other_cashier)

        response = client.post(
            reverse("record_invoice_payment", args=[self.customer.pk, "FOREIGN-INVOICE"]),
            {"amount": "1", "payment_method": "CASH", "idempotency_key": "repayment-foreign-key-001"},
        )

        self.assertEqual(response.status_code, 404)

    def test_admin_can_edit_staff_identity_branch_permissions_and_password(self):
        target = User.objects.create_user(
            username="staff_before", email="before@example.test", password="old-password"
        )
        profile = target.profile
        profile.duka = self.duka
        profile.save(update_fields=["duka"])
        client = Client()
        client.force_login(self.owner)

        response = client.post(
            reverse("hariri_mfanyakazi", args=[target.pk]),
            {
                "username": "staff_after", "first_name": "Asha", "last_name": "Test",
                "email": "asha@example.test", "phone_number": "+255700000000",
                "jukumu": "cashier", "assigned_location": str(self.shop_location.pk),
                "new_password": "new-password-123", "is_active": "on",
                "ruhusa_mauzo": "on", "ruhusa_wateja": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        target.refresh_from_db()
        target.profile.refresh_from_db()
        self.assertEqual(target.username, "staff_after")
        self.assertEqual(target.get_full_name(), "Asha Test")
        self.assertEqual(target.email, "asha@example.test")
        self.assertTrue(target.check_password("new-password-123"))
        self.assertTrue(target.is_active)
        self.assertEqual(target.profile.phone_number, "+255700000000")
        self.assertEqual(target.profile.assigned_location_id, self.shop_location.pk)
        self.assertTrue(target.profile.ruhusa_wateja)

    def test_idle_unlock_checks_password_and_sets_security_headers(self):
        owner_client = Client()
        owner_client.force_login(self.owner)
        bad = owner_client.post(
            reverse("unlock_session"), data=json.dumps({"password": "wrong"}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)
        good = owner_client.post(
            reverse("unlock_session"), data=json.dumps({"password": "test-password"}),
            content_type="application/json",
        )
        self.assertEqual(good.status_code, 200)
        self.assertTrue(good.json()["ok"])
        self.assertIn("Content-Security-Policy", good.headers)
        self.assertEqual(good.headers["X-Frame-Options"], "DENY")

    def test_idle_unlock_endpoint_enforces_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post(
            reverse("unlock_session"), data=json.dumps({"password": "test-password"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_lock_session_persists_until_password_unlock(self):
        owner_client = Client()
        owner_client.force_login(self.owner)

        locked = owner_client.post(reverse("lock_session"), data="{}", content_type="application/json")
        self.assertEqual(locked.status_code, 200)
        self.assertTrue(locked.json()["locked"])
        self.assertTrue(owner_client.session.get("is_locked"))

        unlocked = owner_client.post(
            reverse("auth_unlock_session"), data=json.dumps({"password": "test-password"}),
            content_type="application/json",
        )
        self.assertEqual(unlocked.status_code, 200)
        self.assertNotIn("is_locked", owner_client.session)

    def test_unlock_is_limited_to_five_failed_attempts_per_minute(self):
        owner_client = Client()
        owner_client.force_login(self.owner)
        for _ in range(5):
            response = owner_client.post(
                reverse("auth_unlock_session"), data=json.dumps({"password": "wrong"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)

        limited = owner_client.post(
            reverse("auth_unlock_session"), data=json.dumps({"password": "test-password"}),
            content_type="application/json",
        )
        self.assertEqual(limited.status_code, 429)

    def test_idle_lock_template_uses_compact_footer_cluster_and_preserves_overlay_background(self):
        from pathlib import Path

        template_root = Path(__file__).resolve().parent / "templates"
        for template in (template_root / "base.html", template_root / "registration" / "base.html"):
            source = template.read_text()
            self.assertIn("bottom:calc(48px + env(safe-area-inset-bottom,0px))", source)
            self.assertIn("width:46px;height:46px", source)
            self.assertIn("width:205px", source)
            self.assertIn("backdrop-filter:blur(16px)", source)
            self.assertIn("{opacity:1;transform:scale(1);pointer-events:auto}", source)
            self.assertIn("tradecore-lock-shake", source)
            self.assertIn("background:#0f172a", source)
            self.assertIn("data-server-locked=", source)
            self.assertIn("tradecoreManualLockButton", source)
            self.assertIn("window.addEventListener('keydown',activity,{passive:false})", source)
            self.assertIn("event.preventDefault();lock(true)", source)
            self.assertIn("!event.altKey&&!event.ctrlKey&&!event.metaKey", source)
            self.assertIn("!editing", source)
            self.assertIn("tradecore-lock-wallpaper-video", source)

    def test_lock_wallpaper_presets_upload_and_fallback_are_saved_per_user(self):
        from io import BytesIO
        from tempfile import TemporaryDirectory

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from PIL import Image

        image_bytes = BytesIO()
        Image.new("RGB", (640, 360), color=(40, 90, 150)).save(image_bytes, format="PNG")
        image_bytes.seek(0)

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            initial_page = self.cashier_client.get(reverse("mauzo"))
            self.assertEqual(initial_page.status_code, 200)
            self.assertContains(initial_page, 'data-wallpaper-preset="aurora"')
            self.assertContains(initial_page, 'data-wallpaper-aurora="/static/wallpapers/aurora.svg"')
            self.assertContains(initial_page, 'data-wallpaper-video="/static/wallpapers/wallpaper-video.mp4"')
            self.assertContains(initial_page, 'id="tradecoreOpenLockWallpaperSettings"')
            self.assertContains(initial_page, 'id="tradecoreLockWallpaperModal"')
            self.assertContains(initial_page, 'id="tradecoreLockWallpaperPreviewVideo"')
            self.assertContains(initial_page, 'accept="image/jpeg,image/png,image/webp,video/mp4,.jpg,.jpeg,.png,.webp,.mp4"')
            self.assertContains(initial_page, 'data-wallpaper-preset-choice="wallpaper-video"')
            self.assertContains(initial_page, 'id="tradecoreManualLockButton"')

            selected = self.cashier_client.post(
                reverse("lock_screensaver_api"),
                data=json.dumps({"action": "select", "preset": "forest"}),
                content_type="application/json",
            )
            self.assertEqual(selected.status_code, 200, selected.content.decode())
            self.assertEqual(selected.json()["active_preset"], "forest")

            uploaded = self.cashier_client.post(
                reverse("lock_screensaver_api"),
                {"screensaver": SimpleUploadedFile("wallpaper.png", image_bytes.read(), content_type="image/png")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.content.decode())
            self.assertTrue(uploaded.json()["custom_url"].startswith("/media/screensavers/user_"))
            self.assertEqual(uploaded.json()["fallback_preset"], "forest")
            self.cashier.profile.refresh_from_db()
            saved_name = self.cashier.profile.lock_screensaver.name
            self.assertTrue(saved_name.endswith(".png"))
            self.assertEqual(self.cashier.profile.ui_preferences["lock_screensaver_preset"], "custom")
            self.assertEqual(self.cashier.profile.ui_preferences["lock_screensaver_fallback"], "forest")
            self.owner.profile.refresh_from_db()
            self.assertFalse(self.owner.profile.lock_screensaver)

            rendered = self.cashier_client.get(reverse("mauzo"))
            self.assertEqual(rendered.status_code, 200)
            self.assertContains(rendered, 'data-wallpaper-preset="custom"')
            self.assertContains(rendered, 'data-wallpaper-fallback="forest"')
            self.assertContains(rendered, 'data-wallpaper-custom-url="/media/screensavers/user_')
            self.assertContains(rendered, 'id="tradecoreLockWallpaperPreview"')
            self.assertContains(rendered, 'data-wallpaper-preset-choice="aurora"')
            self.assertContains(rendered, 'data-wallpaper-preset-choice="dawn"')
            self.assertContains(rendered, 'data-wallpaper-preset-choice="forest"')
            self.assertContains(rendered, 'data-wallpaper-preset-choice="wallpaper-video"')
            self.assertContains(rendered, "has-wallpaper")

            removed = self.cashier_client.post(
                reverse("lock_screensaver_api"),
                data=json.dumps({"action": "remove"}),
                content_type="application/json",
            )
            self.assertEqual(removed.status_code, 200)
            self.assertEqual(removed.json()["active_preset"], "forest")
            self.cashier.profile.refresh_from_db()
            self.assertFalse(self.cashier.profile.lock_screensaver)
            self.assertEqual(self.cashier.profile.ui_preferences["lock_screensaver_preset"], "forest")
            self.assertFalse(self.cashier.profile.lock_screensaver.storage.exists(saved_name))

    def test_lock_screensaver_accepts_mp4_and_keeps_builtin_video_available(self):
        from tempfile import TemporaryDirectory

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        mp4_header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            built_in = self.cashier_client.post(
                reverse("lock_screensaver_api"),
                data=json.dumps({"action": "select", "preset": "wallpaper-video"}),
                content_type="application/json",
            )
            self.assertEqual(built_in.status_code, 200, built_in.content.decode())
            self.assertEqual(built_in.json()["active_preset"], "wallpaper-video")

            uploaded = self.cashier_client.post(
                reverse("lock_screensaver_api"),
                {"screensaver": SimpleUploadedFile("loop.mp4", mp4_header, content_type="video/mp4")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.content.decode())
            self.assertEqual(uploaded.json()["custom_type"], "video")
            self.assertTrue(uploaded.json()["custom_url"].endswith(".mp4"))
            self.cashier.profile.refresh_from_db()
            self.assertEqual(self.cashier.profile.ui_preferences["lock_screensaver_type"], "video")

            rendered = self.cashier_client.get(reverse("mauzo"))
            self.assertContains(rendered, 'data-wallpaper-custom-type="video"')
            self.assertContains(rendered, 'data-wallpaper-preset="custom"')

    def test_lock_screensaver_rejects_non_image_upload(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        response = self.cashier_client.post(
            reverse("lock_screensaver_api"),
            {"screensaver": SimpleUploadedFile("not-an-image.png", b"not an image", content_type="image/png")},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.cashier.profile.lock_screensaver)

    def test_lock_screensaver_endpoint_enforces_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.cashier)
        response = client.post(
            reverse("lock_screensaver_api"),
            data=json.dumps({"action": "remove"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_printer_preferences_are_per_user_and_keep_browser_device_fallbacks_explicit(self):
        from pathlib import Path

        base = (Path(__file__).resolve().parent / "templates" / "base.html").read_text()
        printer_js = (Path(__file__).resolve().parent / "static" / "tradecore_hardware_settings.js").read_text()
        self.assertIn("tradecore_default_printer_${userScope}_v2", printer_js)
        self.assertIn("tradecore_printer_device_${userScope}_v2", printer_js)
        self.assertIn("tradecore_default_printer_v1", printer_js)
        self.assertIn("navigator.bluetooth.requestDevice", printer_js)
        self.assertIn("local print queue", printer_js)
        self.assertIn('id="tradecorePrinterSettingsModal"', base)
        self.assertIn('id="tradecoreOpenPrinterSettings"', base)

    def test_customer_delete_route_is_not_exposed(self):
        response = self.cashier_client.post(f"/wateja/{self.customer.pk}/delete/")
        self.assertEqual(response.status_code, 404)

    def test_login_rate_limit_ignores_untrusted_forwarded_ip_and_can_trust_configured_hops(self):
        request = RequestFactory().get(
            "/login/", REMOTE_ADDR="10.0.0.4",
            HTTP_X_FORWARDED_FOR="203.0.113.99, 198.51.100.27",
        )
        self.assertEqual(get_client_ip(request), "10.0.0.4")
        with override_settings(TRADECORE_X_FORWARDED_FOR_HOPS=1):
            self.assertEqual(get_client_ip(request), "198.51.100.27")
