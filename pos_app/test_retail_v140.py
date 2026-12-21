import json
from decimal import Decimal
from datetime import date, timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from .business_locations import validate_location, locations
from .inventory_services import ensure_inventory_locations, add_stock
from .models import (Bidhaa, Duka, Kategoria, ProductProfile, ProductStock, ProductBatch,
                     DeviceRecord, HeldCart, CashShift, Mauzo)
from .retail_catalog import sale_units, ProductProfileForm
from .retail_tracking import register_batch, register_device
from .tenant import tenant_scope


class RetailVersionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="retail_owner", password="test-password")
        self.shop = Duka.objects.create(mwenye_duka=self.owner, jina_la_duka="Retail Test",
            inventory_location_mode=True, business_features={k: True for k in
            ("packs", "wholesale", "batches", "devices", "warranty", "hold", "shift", "variants", "parts", "quick_keys")})
        self.owner.profile.duka = self.shop
        self.owner.profile.ni_admin = True
        self.owner.profile.save()
        self.category = Kategoria.objects.create(jina="Retail Test Category", business_type="GENERAL")
        self.product = Bidhaa.objects.create(duka=self.shop, kategoria=self.category, jina_la_bidhaa="Pens",
            bei_ya_kununulia=Decimal("50"), bei_ya_kuuzia=Decimal("100"), idadi_stoo=0)
        with tenant_scope(self.shop.pk):
            self.store, self.location = ensure_inventory_locations(self.shop)
            add_stock(duka=self.shop, bidhaa=self.product, location=self.location, quantity=20,
                      actor=self.owner, reference="RETAIL-TEST")
        self.client.force_login(self.owner)

    def test_address_cascade_and_manual_street(self):
        self.assertTrue(validate_location("Dodoma", "Dodoma City", "Ihumwa", "Mtaa mpya"))
        self.assertFalse(validate_location("Dodoma", "Dodoma City", "Invalid ward", ""))
        result = self.client.get(reverse("address_options"), {"region": "Dodoma", "district": "Dodoma City", "ward": "Ihumwa"})
        self.assertIn("Dodoma City", result.json()["districts"])
        self.assertIn("Ihumwa", result.json()["wards"])
        self.assertTrue(result.json()["streets"])
        self.assertGreater(len(locations()), 25)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("register")).status_code, 200)

    def test_pack_and_wholesale_server_prices(self):
        ProductProfile.objects.create(product=self.product, packs=[{"name":"Box", "factor": 5, "price":"450"}],
                                       wholesale_tiers=[{"qty":10, "price":"80"}])
        self.assertEqual(sale_units(self.product, 2, "Box", self.shop)[:2], (10, Decimal("900")))
        self.assertEqual(sale_units(self.product, 10, "", self.shop)[:2], (10, Decimal("800")))
        response = self.client.post(reverse("mauzo"), {
            "cart_data": json.dumps([{"id":self.product.pk,"qty":2,"pack_name":"Box","price":1}]),
            "payment_kind":"FULL", "njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS", "aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(ProductStock.objects.get(bidhaa=self.product, location=self.location).quantity, 10)
        self.assertEqual(Mauzo.all_objects.get(bidhaa=self.product).jumla_pesa_iliyopokelewa, Decimal("900"))

    def test_held_cart_is_private_and_shift_closes(self):
        response = self.client.post(reverse("held_carts_api"), json.dumps({"cart":[{"id":self.product.pk,"qty":1}]}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        other = get_user_model().objects.create_user(username="other")
        other.profile.duka = self.shop
        other.profile.ni_admin = True
        other.profile.save()
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("held_carts_api")).json()["carts"], [])
        self.assertEqual(self.client.delete(reverse("held_cart_detail", args=[response.json()["id"]])).status_code, 404)
        self.client.force_login(self.owner)
        self.client.post(reverse("cash_shift"), {"action":"open", "opening":"100"})
        self.client.post(reverse("cash_shift"), {"action":"close", "counted":"100", "adjustment":"0"})
        shift = CashShift.objects.get(duka=self.shop, cashier=self.owner)
        self.assertEqual(shift.difference, Decimal("0"))

    def test_batch_and_device_checkout(self):
        ProductProfile.objects.create(product=self.product, track_batches=True, track_devices=True)
        with tenant_scope(self.shop.pk):
            register_batch(product=self.product, location=self.location, lot="L1", expiry=date.today()+timedelta(days=3),
                           quantity=20, actor=self.owner)
            for i in range(20):
                register_device(product=self.product, location=self.location, serial=f"S{i}", imei1="", imei2="",
                                actor=self.owner, warranty_months=12)
        response = self.client.post(reverse("mauzo"), {
            "cart_data":json.dumps([{"id":self.product.pk,"qty":1,"device_codes":["S0"]}]),
            "payment_kind":"FULL", "njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS", "aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(ProductBatch.objects.get(product=self.product).quantity, 19)
        self.assertIsNotNone(DeviceRecord.objects.get(serial="S0").sale_id)

    def test_render_and_feature_settings(self):
        for name, args in [("mauzo", []), ("business_features", []),
                           ("retail_product_profile", [self.product.pk]), ("retail_tracking", [self.product.pk]),
                           ("cash_shift", [])]:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, name)
        self.shop.business_type = "FASHION"
        self.shop.business_features = {}
        self.shop.save(update_fields=["business_type", "business_features"])
        response = self.client.post(reverse("business_features"), {"hold":"on"})
        self.assertEqual(response.status_code, 200)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.business_features, {"hold":True})

    def test_disabled_pack_preserved(self):
        profile = ProductProfile.objects.create(product=self.product, packs=[{"name":"Box","factor":5,"price":"450"}])
        self.shop.business_features = {}
        form = ProductProfileForm({}, instance=profile, duka=self.shop)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().packs[0]["name"], "Box")

    def test_registration_persists_address_and_opens_feature_setup(self):
        self.client.logout()
        response = self.client.post(reverse("register"), {
            "full_name":"Juma Said", "phone":"0712345678", "email":"juma@example.test",
            "username":"juma_shop", "password":"TestPassword123!", "confirm_password":"TestPassword123!",
            "business_name":"Juma Stationery", "business_type":"STATIONERY", "business_phone":"0712345678",
            "address_region":"Dodoma", "address_district":"Dodoma City", "address_ward":"Ihumwa",
            "address_street":"Mtaa mpya", "feature_packs":"on", "feature_hold":"on", "agree":"on",
        })
        self.assertEqual(response.status_code, 302, response.content[:500])
        shop = Duka.objects.get(jina_la_duka="Juma Stationery")
        self.assertEqual(shop.business_location["district"], "Dodoma City")
        self.assertTrue(shop.feature_setup_pending)
        self.assertEqual(shop.business_features, {})
        self.assertTrue(response.url.startswith(reverse("business_features_onboarding")))
        response = self.client.post(reverse("business_features_onboarding"), {"packs":"on", "hold":"on"})
        self.assertEqual(response.status_code, 302)
        shop.refresh_from_db()
        self.assertFalse(shop.feature_setup_pending)
        self.assertEqual(shop.business_features, {"packs":True})

    def test_search_part_number_and_exact_pack_total(self):
        ProductProfile.objects.create(product=self.product, part_number="PART-77", shelf="A4",
            packs=[{"name":"Three","factor":3,"price":"1.01"}])
        result = self.client.get(reverse("product_search_api"), {"q":"PART-77", "location":"shop"})
        self.assertEqual(result.json()["results"][0]["id"], self.product.pk)
        response = self.client.post(reverse("mauzo"), {
            "cart_data":json.dumps([{"id":self.product.pk,"qty":2,"pack_name":"Three"}]),
            "payment_kind":"FULL", "njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS", "aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        sale = Mauzo.all_objects.get(bidhaa=self.product)
        self.assertEqual(sale.subtotal, Decimal("2.02"))
        self.assertEqual(sale.jumla_pesa_iliyopokelewa, Decimal("2.02"))

    def test_restore_full_tracked_sale(self):
        from .retail_tracking import restore_tracking
        ProductProfile.objects.create(product=self.product, track_batches=True, track_devices=True)
        with tenant_scope(self.shop.pk):
            register_batch(product=self.product, location=self.location, lot="L1", expiry=None, quantity=20, actor=self.owner)
            for i in range(20):
                register_device(product=self.product, location=self.location, serial=f"S{i}", imei1="", imei2="",
                                actor=self.owner, warranty_months=12)
        response = self.client.post(reverse("mauzo"), {
            "cart_data":json.dumps([{"id":self.product.pk,"qty":1,"device_codes":["S0"]}]),
            "payment_kind":"FULL", "njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS", "aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        sale = Mauzo.all_objects.get(bidhaa=self.product)
        restore_tracking(sale=sale, quantity=1, already_returned=0, actor=self.owner)
        self.assertEqual(ProductBatch.objects.get(product=self.product).quantity, 20)
        self.assertIsNone(DeviceRecord.objects.get(serial="S0").sale_id)

    def test_multiple_lines_keep_individual_gross(self):
        second = Bidhaa.objects.create(duka=self.shop, kategoria=self.category, jina_la_bidhaa="Books",
            bei_ya_kununulia=Decimal("100"), bei_ya_kuuzia=Decimal("250"), idadi_stoo=0)
        with tenant_scope(self.shop.pk):
            add_stock(duka=self.shop, bidhaa=second, location=self.location, quantity=5,
                      actor=self.owner, reference="RETAIL-SECOND")
        response = self.client.post(reverse("mauzo"), {
            "cart_data":json.dumps([{"id":self.product.pk,"qty":2},{"id":second.pk,"qty":1}]),
            "payment_kind":"FULL","njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS","aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Mauzo.all_objects.get(bidhaa=self.product).subtotal, Decimal("200"))
        self.assertEqual(Mauzo.all_objects.get(bidhaa=second).subtotal, Decimal("250"))

    def test_fractional_pack_uses_whole_base_stock_units(self):
        ProductProfile.objects.create(product=self.product, base_unit="ml",
            packs=[{"name":"Litre","factor":1000,"price":"4000"}])
        with tenant_scope(self.shop.pk):
            add_stock(duka=self.shop, bidhaa=self.product, location=self.location, quantity=1000,
                      actor=self.owner, reference="RETAIL-LITRE")
        response = self.client.post(reverse("mauzo"), {
            "cart_data":json.dumps([{"id":self.product.pk,"qty":0.75,"pack_name":"Litre"}]),
            "payment_kind":"FULL","njia_ya_malipo":"CASH",
            "aina_ya_punguzo":"TZS","aina_ya_ongezeko":"TZS"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 201, response.content)
        sale = Mauzo.all_objects.get(bidhaa=self.product)
        self.assertEqual(sale.idadi, 750)
        self.assertEqual(sale.subtotal, Decimal("3000"))
        self.assertEqual(ProductStock.objects.get(bidhaa=self.product, location=self.location).quantity, 270)
