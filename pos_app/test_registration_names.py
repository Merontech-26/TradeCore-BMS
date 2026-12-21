from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Duka


class RegistrationNameFieldsTests(TestCase):
    def test_register_without_emails_and_preserve_all_names(self):
        data = {
            "first_name": "Juma", "middle_name": "Said", "last_name": "Hassan",
            "phone": "0712345678", "username": "juma_shop",
            "password": "ExamplePassword123!", "confirm_password": "ExamplePassword123!",
            "business_name": "Juma Shop", "business_type": "GENERAL",
            "business_phone": "0712345678", "location": "Dodoma", "agree": "on",
        }
        for index in range(2):
            data.update(username=f"juma_shop_{index}", business_name=f"Juma Shop {index}")
            response = self.client.post(reverse("register"), data)
            self.assertEqual(response.status_code, 302, response.content[:500])
            user = get_user_model().objects.get(username=data["username"])
            self.assertEqual(user.get_full_name(), "Juma Said Hassan")
            self.assertEqual(user.email, "")
            self.assertIsNone(Duka.objects.get(mwenye_duka=user).email)
            self.client.logout()

    def test_form_uses_separate_names_and_no_email_fields(self):
        response = self.client.get(reverse("register"))
        for field in ("first_name", "middle_name", "last_name"):
            self.assertContains(response, f'name="{field}"')
        self.assertNotContains(response, 'name="email"')
        self.assertNotContains(response, 'name="business_email"')
        self.assertContains(response, 'class="tc-hero"')
