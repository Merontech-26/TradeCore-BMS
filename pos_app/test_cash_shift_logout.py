from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from .models import Duka, CashShift, Notification, Bidhaa, Kategoria, Mauzo, Mteja, SalePayment


class CashShiftLogoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(username="boss")
        cls.cashier = users.create_user(username="cashier")
        cls.other = users.create_user(username="other_boss")
        cls.shop = Duka.objects.create(mwenye_duka=cls.owner, jina_la_duka="Shop", business_features={"shift": True})
        cls.other_shop = Duka.objects.create(mwenye_duka=cls.other, jina_la_duka="Other")
        for user, shop, admin in [(cls.owner, cls.shop, True), (cls.cashier, cls.shop, False), (cls.other, cls.other_shop, True)]:
            user.profile.duka = shop
            user.profile.ni_admin = admin
            user.profile.save()
        cls.category = Kategoria.objects.create(jina="Test", business_type="GENERAL")
        cls.product = Bidhaa.objects.create(duka=cls.shop, kategoria=cls.category, jina_la_bidhaa="Pen",
            bei_ya_kununulia=50, bei_ya_kuuzia=100, idadi_stoo=0)
        cls.customer = Mteja.all_objects.create(duka=cls.shop, majina_kamili="Customer")

    def test_close_on_signout_and_notify_only_business_admin(self):
        self.client.force_login(self.cashier)
        self.client.post(reverse("cash_shift"), {"action": "open", "opening": "1000"})
        shift = CashShift.objects.get(cashier=self.cashier)
        Mauzo.all_objects.bulk_create([Mauzo(duka=self.shop, bidhaa=self.product, muuzaji=self.cashier,
            njia_ya_malipo="CASH", jumla_pesa_iliyopokelewa=Decimal("2000"))])
        Mauzo.all_objects.bulk_create([Mauzo(duka=self.shop, bidhaa=self.product, muuzaji=self.cashier,
            mteja=self.customer, namba_ya_invoice="TEST", njia_ya_malipo="CASH",
            jumla_pesa_iliyopokelewa=Decimal("500"))])
        SalePayment.all_objects.create(duka=self.shop, mteja=self.customer, recorded_by=self.cashier,
            invoice_number="TEST", amount=Decimal("500"), payment_method="CASH")
        response = self.client.post(reverse("logout"))
        self.assertRedirects(response, reverse("cash_shift") + "?signout=1", fetch_redirect_response=False)
        self.assertIn("_auth_user_id", self.client.session)
        self.assertContains(self.client.get(response.url), "Funga zamu na utoke")
        response = self.client.post(reverse("cash_shift"), {"action": "close", "counted": "3400",
            "adjustment": "0", "signout": "1"})
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        shift.refresh_from_db()
        self.assertEqual(shift.expected_cash, Decimal("3500"))
        self.assertEqual(shift.difference, Decimal("-100"))
        notice = Notification.objects.get(recipient=self.owner, link_url=reverse("cash_shift_report", args=[shift.pk]))
        self.assertIn("100.00", notice.message)
        self.assertFalse(Notification.objects.filter(recipient=self.other).exists())
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(notice.link_url), "Fedha zimepungua")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(notice.link_url).status_code, 404)

    def test_surplus_balanced_and_invalid_count(self):
        self.client.force_login(self.cashier)
        for counted, difference in [("1100", "100"), ("1000", "0")]:
            self.client.post(reverse("cash_shift"), {"action": "open", "opening": "1000"})
            response = self.client.post(reverse("cash_shift"), {"action": "close", "counted": "", "signout": "1"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("_auth_user_id", self.client.session)
            self.client.post(reverse("cash_shift"), {"action": "close", "counted": counted})
            shift = CashShift.objects.filter(cashier=self.cashier, closed_at__isnull=False).latest("pk")
            self.assertEqual(shift.difference, Decimal(difference))
        self.assertEqual(Notification.objects.filter(recipient=self.owner).count(), 2)

    def test_no_shift_logout_and_disabled_feature(self):
        self.client.force_login(self.other)
        self.assertRedirects(self.client.post(reverse("logout")), reverse("login"), fetch_redirect_response=False)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("cash_shift")).status_code, 403)

    def test_cashier_cannot_read_another_cashiers_report(self):
        other_cashier = get_user_model().objects.create_user(username="second_cashier")
        other_cashier.profile.duka = self.shop
        other_cashier.profile.save()
        shift = CashShift.objects.create(duka=self.shop, cashier=other_cashier, opening_cash=1000,
            expected_cash=1000, counted_cash=1000, closed_at=timezone.now())
        self.cashier.profile.ruhusa_mauzo = True
        self.cashier.profile.save()
        self.client.force_login(self.cashier)
        self.assertEqual(self.client.get(reverse("cash_shift_report", args=[shift.pk])).status_code, 404)

    def test_close_with_adjustment_and_feature_disabled_after_open(self):
        self.client.force_login(self.cashier)
        self.client.post(reverse("cash_shift"), {"action": "open", "opening": "1000"})
        self.shop.business_features = {}
        self.shop.save(update_fields=["business_features"])
        response = self.client.post(reverse("cash_shift"), {"action": "close", "counted": "950",
            "adjustment": "-50", "note": "Cash refund"})
        shift = CashShift.objects.get(cashier=self.cashier)
        self.assertEqual(shift.expected_cash, Decimal("950"))
        self.assertEqual(shift.difference, Decimal("0"))
        self.assertRedirects(response, reverse("cash_shift_report", args=[shift.pk]), fetch_redirect_response=False)
