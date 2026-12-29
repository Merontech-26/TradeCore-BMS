import json
from pathlib import Path

from django.test import TestCase
from django.urls import reverse


class PwaLaunchTests(TestCase):
    def test_manifest_launches_existing_dashboard_and_keeps_installed_identity(self):
        manifest = json.loads((Path(__file__).parent / "static" / "manifest.webmanifest").read_text())
        self.assertEqual(manifest["id"], "/dashboard/")
        self.assertEqual(manifest["start_url"], reverse("dashboard"))
        self.assertEqual(manifest["scope"], "/")

    def test_older_installed_apps_redirect_to_dashboard_with_query(self):
        response = self.client.get("/dashboard/?source=pwa")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("dashboard") + "?source=pwa")

    def test_legacy_launch_reaches_authentication_when_logged_out(self):
        response = self.client.get("/dashboard/", follow=True)
        self.assertNotIn(response.status_code, (404, 500))
        self.assertEqual(response.redirect_chain[0][0], reverse("dashboard"))

    def test_collected_manifest_matches_source(self):
        import gzip
        root = Path(__file__).resolve().parents[1]
        source = (root / "pos_app/static/manifest.webmanifest").read_bytes()
        collected = root / "staticfiles/manifest.webmanifest"
        self.assertEqual(collected.read_bytes(), source)
        self.assertEqual(gzip.decompress(collected.with_suffix(".webmanifest.gz").read_bytes()), source)
