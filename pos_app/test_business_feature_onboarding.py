from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Duka


class BusinessFeatureOnboardingTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password="test-password")
        self.shop = Duka.objects.create(
            mwenye_duka=self.owner, jina_la_duka="Test Shop",
            business_type="PHONES", feature_setup_pending=True,
        )
        profile = self.owner.profile
        profile.ni_admin = True
        profile.duka = self.shop
        profile.save()
        self.client.force_login(self.owner)
        self.setup_url = reverse("business_features_onboarding")

    def test_setup_is_separate_and_resumes_until_finished(self):
        response = self.client.get(self.setup_url)
        self.assertContains(response, 'name="devices"')
        self.assertContains(response, 'name="hold"')
        self.assertRedirects(self.client.get(reverse("dashboard")), self.setup_url, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(self.setup_url, {"devices": "on", "unknown": "on"}), "/?welcome=1", fetch_redirect_response=False)
        self.shop.refresh_from_db()
        self.assertFalse(self.shop.feature_setup_pending)
        self.assertEqual(self.shop.business_features, {"devices": True})
        self.assertRedirects(self.client.get(self.setup_url), reverse("dashboard"))

    def test_optional_features_can_be_skipped(self):
        self.client.post(self.setup_url, {"skip": "1", "devices": "on"})
        self.shop.refresh_from_db()
        self.assertFalse(self.shop.feature_setup_pending)
        self.assertEqual(self.shop.business_features, {})

    def test_settings_can_change_choices_after_setup(self):
        self.client.post(self.setup_url, {"hold": "on"})
        response = self.client.post(reverse("business_features"), {"devices": "on", "packs": "on"})
        self.assertEqual(response.status_code, 200)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"devices": True})
        response = self.client.get(reverse("business_features"))
        self.assertContains(response, 'name="devices" checked')
        self.assertContains(response, 'name="packs" disabled')

    def test_other_user_cannot_change_owner_setup(self):
        other = User.objects.create_user(username="other", password="test-password")
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.setup_url, {"hold": "on"}).status_code, 403)
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.feature_setup_pending)

    def test_settings_modal_loads_and_saves_for_owner(self):
        self.shop.feature_setup_pending = False
        self.shop.save(update_fields=["feature_setup_pending"])
        headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        response = self.client.get(reverse("business_features"), **headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="hold"', response.json()["html"])
        response = self.client.post(reverse("business_features"), {"hold": "on"}, **headers)
        self.assertTrue(response.json()["ok"])
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"hold": True})

    def test_legacy_owner_can_manage_features(self):
        self.shop.feature_setup_pending = False
        self.shop.save(update_fields=["feature_setup_pending"])
        profile = self.owner.profile
        profile.ni_admin = False
        profile.save()
        response = self.client.get(reverse("business_features"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)

    def test_staff_cannot_change_features(self):
        staff = User.objects.create_user(username="staff", password="test-password")
        staff.profile.duka = self.shop
        staff.profile.save()
        self.client.force_login(staff)
        response = self.client.post(reverse("business_features"), {"hold": "on"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 403)

    def test_onboarding_blocks_unrecommended_choices(self):
        self.client.post(self.setup_url, {"devices": "on", "packs": "on"})
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"devices": True})

    def test_settings_preserve_legacy_unavailable_choices(self):
        self.shop.feature_setup_pending = False
        self.shop.business_features = {"packs": True}
        self.shop.save()
        self.client.post(reverse("business_features"), {"devices": "on", "shift": "on"})
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"packs": True, "devices": True})
