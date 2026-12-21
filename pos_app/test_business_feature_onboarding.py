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
        response = self.client.post(reverse("business_features"), {"packs": "on"})
        self.assertEqual(response.status_code, 200)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"packs": True})
        response = self.client.get(reverse("business_features"))
        self.assertContains(response, 'name="packs" checked')

    def test_other_user_cannot_change_owner_setup(self):
        other = User.objects.create_user(username="other", password="test-password")
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.setup_url, {"hold": "on"}).status_code, 403)
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.feature_setup_pending)
