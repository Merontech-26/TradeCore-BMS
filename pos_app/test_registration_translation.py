from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Duka, Mteja


class RegistrationTranslationTests(TestCase):
    def test_invalid_account_registration_shows_validation(self):
        response = self.client.post(reverse("register"), {})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Jaza jina lako kamili.")

    def test_customer_registration_and_empty_sales_request(self):
        user = get_user_model().objects.create_user(
            username="local_owner", password="LocalTestPassword123!"
        )
        store = Duka.objects.create(
            mwenye_duka=user, jina_la_duka="Local Test Store",
            inventory_location_mode=False,
        )
        profile = user.profile
        profile.ni_admin = True
        profile.duka = store
        profile.save(update_fields=["ni_admin", "duka"])
        self.client.force_login(user)

        response = self.client.post(
            reverse("sajili_mteja_haraka"),
            {"majina_kamili": "Local Customer", "namba_ya_simu": "0712345678"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Mteja.all_objects.filter(duka=store, majina_kamili="Local Customer").exists())

        response = self.client.post(reverse("mauzo"), {})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("mauzo"))
