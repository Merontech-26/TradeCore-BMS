import re
from io import BytesIO
from decimal import Decimal

from PIL import Image

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from .models import Bidhaa, Duka, Kategoria
from .pwa import APP_VERSION


class BarcodeExportRepairTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser(
            username="barcode_repair_owner",
            email="owner@example.test",
            password="test-password",
        )
        self.duka = Duka.objects.create(
            mwenye_duka=self.owner,
            jina_la_duka="Barcode Repair Shop",
            inventory_location_mode=True,
        )
        category = Kategoria.objects.create(jina="Repair Category", business_type="GENERAL")
        self.product = Bidhaa.objects.create(
            duka=self.duka,
            kategoria=category,
            jina_la_bidhaa="Repair Barcode Product",
            barcode="4006381333931",
            bei_ya_kununulia=Decimal("100.00"),
            bei_ya_kuuzia=Decimal("150.00"),
        )
        self.client = Client()
        self.client.force_login(self.owner)
        self.url = reverse("print_product_barcode", args=[self.product.pk])

    def test_pdf_is_one_page_at_requested_physical_size(self):
        response = self.client.get(self.url, {"format": "pdf", "width": "50", "height": "30"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment;", response["Content-Disposition"])
        page_sizes = re.findall(
            rb"/MediaBox\s*\[\s*0(?:\.0+)?\s+0(?:\.0+)?\s+([\d.]+)\s+([\d.]+)\s*\]",
            response.content,
        )
        self.assertEqual(len(page_sizes), 1)
        self.assertAlmostEqual(float(page_sizes[0][0]), 50 * 72 / 25.4, places=3)
        self.assertAlmostEqual(float(page_sizes[0][1]), 30 * 72 / 25.4, places=3)

    def test_png_is_one_label_at_300_dpi_and_selected_dimensions(self):
        response = self.client.get(self.url, {"format": "png", "width": "40", "height": "20"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["X-Image-DPI"], "300")
        with Image.open(BytesIO(response.content)) as exported:
            self.assertEqual(exported.size, (round(40 * 300 / 25.4), round(20 * 300 / 25.4)))
            self.assertAlmostEqual(exported.info["dpi"][0], 300, delta=0.5)
            self.assertAlmostEqual(exported.info["dpi"][1], 300, delta=0.5)

    def test_svg_is_a_single_physically_sized_label(self):
        response = self.client.get(self.url, {"format": "label-svg", "width": "40", "height": "20"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/svg+xml; charset=utf-8")
        self.assertIn('width="40mm"', response.content.decode("utf-8"))
        self.assertIn('height="20mm"', response.content.decode("utf-8"))
        self.assertIn("Repair Barcode Product", response.content.decode("utf-8"))

    def test_print_studio_keeps_presets_and_leaves_copy_count_to_phone_app(self):
        response = self.client.get(self.url)
        studio = response.content.decode("utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertIn("40x20", studio)
        self.assertIn("50x30", studio)
        self.assertIn("customWidth", studio)
        self.assertIn("tspl bridge", studio.lower())
        self.assertIn("print label", studio.lower())
        self.assertIn(f'data-tradecore-user="{self.owner.pk}"', studio)
        self.assertIn("tradecore_default_printer_${printerUserScope}_v2", studio)
        self.assertNotIn('id="quantity"', studio)

    def test_exports_reject_out_of_range_dimensions(self):
        for export_format in ("pdf", "png", "label-svg"):
            with self.subTest(export_format=export_format):
                response = self.client.get(
                    self.url,
                    {"format": export_format, "width": "101", "height": "30"},
                )
                self.assertEqual(response.status_code, 400)

    def test_barcode_studio_remains_restricted_to_inventory_roles(self):
        cashier = User.objects.create_user(username="barcode_repair_cashier", password="test-password")
        denied_client = Client()
        denied_client.force_login(cashier)

        response = denied_client.get(self.url, {"format": "pdf"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("mauzo"))


class PwaRepairRegressionTests(TestCase):
    def test_worker_version_and_static_cache_update_preserve_offline_sales(self):
        response = self.client.get(reverse("service_worker"))
        worker = response.content.decode("utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-TradeCore-App-Version"], APP_VERSION)
        self.assertEqual(APP_VERSION, "1.3.9")
        self.assertIn("no-cache", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn('const CACHE_NAME = "tradecore-static-v1.3.9-', worker)
        self.assertIn('"/static/wallpapers/wallpaper-video.mp4"', worker)
        self.assertIn('url.pathname.startsWith("/static/")', worker)
        self.assertIn('key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME', worker)
        self.assertIn('const DB_NAME = "tradecore-pwa-v2"', worker)
        self.assertNotIn("indexedDB.deleteDatabase", worker)
        from pathlib import Path

        manifest = (Path(__file__).resolve().parent / "static" / "manifest.webmanifest").read_text()
        self.assertIn('"fullscreen"', manifest)
        self.assertIn('"standalone"', manifest)

    def test_mobile_inventory_rules_constrain_kpis_and_leave_vertical_scroll_to_page(self):
        from pathlib import Path

        css = (Path(__file__).resolve().parents[1] / "static" / "tradecore_pwa.css").read_text()
        template = (Path(__file__).resolve().parent / "templates" / "inventory.html").read_text()

        self.assertIn('id="inventorySummaryCards"', template)
        self.assertIn("body:has(#inventoryPageRoot) #inventoryPageRoot #inventorySummaryCards", css)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr)) !important", css)
        self.assertIn("min-height: 64px !important", css)
        self.assertIn("width: calc(100% - 24px) !important", css)
        self.assertIn("#inventoryPageRoot #inventoryInlineSearch", css)
        self.assertIn("overflow-y: visible !important", css)
        self.assertIn("scroll-behavior: auto !important", css)
