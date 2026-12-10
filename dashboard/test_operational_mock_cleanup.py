from pathlib import Path

from django.test import SimpleTestCase


ROOT = Path(__file__).resolve().parent.parent


class OperationalMockCleanupTests(SimpleTestCase):
    def test_mock_api_is_not_shipped_or_referenced_by_operational_pages(self):
        self.assertFalse((ROOT / "static/js/mock_nightowl_api.js").exists())
        files = (
            "static/js/nightowl_operational.js",
            "static/js/endpoint_detail.js",
            "static/js/endpoint_list.js",
            "static/js/jobs.js",
            "static/js/alerts.js",
            "static/js/events.js",
            "static/js/noc.js",
            "templates/dashboard/endpoint_detail.html",
            "templates/dashboard/endpoint_list.html",
            "templates/dashboard/jobs.html",
            "templates/dashboard/alerts.html",
            "templates/dashboard/events.html",
        )
        for relative in files:
            with self.subTest(path=relative):
                source = (ROOT / relative).read_text(encoding="utf-8")
                self.assertNotIn("MockNightowlApi", source)
                self.assertNotIn("runAction(", source)
                self.assertNotIn("applyMockAlertState", source)

    def test_operational_controls_do_not_fake_endpoint_or_alert_mutations(self):
        endpoint_list = (ROOT / "templates/dashboard/endpoint_list.html").read_text(encoding="utf-8")
        endpoint_list_js = (ROOT / "static/js/endpoint_list.js").read_text(encoding="utf-8")
        alerts = (ROOT / "templates/dashboard/alerts.html").read_text(encoding="utf-8")
        jobs = (ROOT / "static/js/jobs.js").read_text(encoding="utf-8")
        common = (ROOT / "static/js/nightowl_operational.js").read_text(encoding="utf-8")

        self.assertNotIn("data-bulk-endpoint-action", endpoint_list)
        self.assertNotIn("data-endpoint-action", endpoint_list_js)
        self.assertNotIn("data-mock-alert-id", alerts)
        self.assertNotIn("data-bulk-action", alerts)
        self.assertNotIn("data-drawer-action", alerts)
        self.assertNotIn("nightowl-operational-jobs", common)
        self.assertNotIn("nightowl-operational-events", common)
        self.assertNotIn("taskTemplates", jobs)
        self.assertNotIn("allTasks", jobs)

    def test_alert_mutations_remain_real_server_forms(self):
        alerts = (ROOT / "templates/dashboard/alerts.html").read_text(encoding="utf-8")
        for route in ("alert-acknowledge", "alert-resolve", "alert-mute", "alert-comment"):
            with self.subTest(route=route):
                self.assertIn(route, alerts)
