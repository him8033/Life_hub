import json

from django.test import TestCase
from rest_framework.test import APIClient

from travelhub.models import SpotCategory, TravelSpot


class PublicHomeSummaryTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_public_home_summary_endpoint(self):
        cat = SpotCategory.objects.create(
            name="Historical Fort",
            slug="historical-fort",
            is_active=True,
        )
        spot = TravelSpot.objects.create(
            name="Amer Fort",
            slug="amer-fort",
            short_description="Hilltop fort in Jaipur",
            view_count=42,
            is_active=True,
        )
        spot.categories.add(cat)

        res = self.client.get("/api/v1/public/home-summary/")
        self.assertEqual(res.status_code, 200)
        payload = json.loads(res.content.decode("utf-8"))
        self.assertTrue(payload["success"])
        data = payload["data"]
        self.assertGreaterEqual(data["stats"]["total_spots"], 1)
        self.assertGreaterEqual(data["stats"]["total_categories"], 1)
        self.assertEqual(data["featured_spots"][0]["slug"], "amer-fort")
        self.assertEqual(data["featured_spots"][0]["view_count"], 42)
        self.assertEqual(data["popular_categories"][0]["slug"], "historical-fort")
