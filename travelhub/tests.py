import json
import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from PIL import Image

from locations.models import Country, State
from travelhub.models.travel_spot import TravelSpot
from travelhub.services.image_fetcher import (
    ImageCandidate,
    SpotImageDownloader,
    SpotImageFinder,
    clean_caption,
)


def _make_jpeg_bytes(width: int = 800, height: int = 600) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(180, 120, 80)).save(buf, format="JPEG", quality=90)
    # Pad image payload slightly if needed to exceed minimum 5KB size check
    data = buf.getvalue()
    if len(data) < 6000:
        img = Image.effect_noise((width, height), 40).convert("RGB")
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=92)
        data = buf.getvalue()
    return data


class SpotImageFetcherTests(TestCase):
    def setUp(self):
        self.country = Country.objects.create(id=1, name="India", iso_code="IN", slug="india")
        self.delhi = State.objects.create(id=7, country=self.country, name="Delhi", type="UT", slug="delhi")
        self.qutub = TravelSpot.objects.create(
            id=2,
            name="Qutub Minar",
            slug="qutub-minar",
            state=self.delhi,
            country=self.country,
            latitude="28.52450000",
            longitude="77.18550000",
            is_active=True,
        )

    def test_clean_caption_removes_camera_noise(self):
        cleaned = clean_caption("20191203 Naubat Khana, Red Fort DxO IMG_1234", "Red Fort")
        self.assertEqual(cleaned, "Naubat Khana, Red Fort")

    def test_is_valid_image_meta_filters_maps_and_small_images(self):
        finder = SpotImageFinder(delay_seconds=0)
        self.assertFalse(
            finder._is_valid_image_meta(
                "File:Delhi_locator_map.svg",
                {"mime": "image/svg+xml", "width": 1200, "height": 900},
            )
        )
        self.assertFalse(
            finder._is_valid_image_meta(
                "File:Small_photo.jpg",
                {"mime": "image/jpeg", "width": 320, "height": 240},
            )
        )
        self.assertTrue(
            finder._is_valid_image_meta(
                "File:Qutub_Minar_view.jpg",
                {"mime": "image/jpeg", "width": 1600, "height": 1066},
            )
        )

    def test_score_candidate_prefers_full_views_and_penalizes_other_cities(self):
        finder = SpotImageFinder(delay_seconds=0)
        delhi_view = finder._score_candidate(
            "File:Jantar_Mantar_Delhi_view.jpg",
            {"width": 1600, "height": 1000},
            "Jantar Mantar",
            "Delhi",
            1.5,
        )
        jaipur_view = finder._score_candidate(
            "File:Jantar_Mantar_Jaipur.jpg",
            {"width": 1600, "height": 1000},
            "Jantar Mantar",
            "Delhi",
            1.5,
        )
        detail_shot = finder._score_candidate(
            "File:Architecture_details_in_Qutub_minar_complex.jpg",
            {"width": 1600, "height": 1200},
            "Qutub Minar",
            "Delhi",
            2.0,
        )
        full_shot = finder._score_candidate(
            "File:Qutub_Minar_illuminated_at_night.jpg",
            {"width": 1600, "height": 1200},
            "Qutub Minar",
            "Delhi",
            1.5,
        )
        self.assertGreater(delhi_view, jaipur_view)
        self.assertGreater(full_shot, detail_shot)

    def test_download_spot_creates_state_travelspot_id_folder_structure(self):
        fake_jpeg = _make_jpeg_bytes(1600, 900)
        candidates = [
            ImageCandidate(
                file_title=f"File:Qutub_{idx}.jpg",
                url=f"https://example.org/qutub_{idx}.jpg",
                width=1600,
                height=900,
                license="CC BY-SA 4.0",
                caption=f"Qutub Minar view {idx}",
                source="wikipedia:Qutb Minar",
                score=10.0 - idx,
            )
            for idx in range(1, 6)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(SpotImageFinder, "find_images", return_value=candidates), patch.object(
                SpotImageDownloader, "_download_bytes", return_value=fake_jpeg
            ):
                call_command(
                    "download_spot_images",
                    place_name="Qutub Minar",
                    state="Delhi",
                    limit=5,
                    output_dir=tmpdir,
                    delay=0,
                )

            place_dir = Path(tmpdir) / "7" / self.qutub.travelspot_id
            self.assertTrue(place_dir.is_dir())
            for idx in range(1, 6):
                self.assertTrue((place_dir / f"{idx}.jpg").is_file())

            meta = json.loads((place_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["state_id"], 7)
            self.assertEqual(meta["place_id"], 2)
            self.assertEqual(meta["travelspot_id"], self.qutub.travelspot_id)
            self.assertEqual(meta["folder"], f"7/{self.qutub.travelspot_id}")
            self.assertEqual(meta["image_count"], 5)
            self.assertTrue(meta["images"][0]["is_primary"])
            self.assertFalse(meta["images"][1]["is_primary"])

    def test_score_candidate_allows_jk_region_tokens_and_penalizes_other_cities(self):
        finder = SpotImageFinder(delay_seconds=0)
        srinagar_score = finder._score_candidate(
            "File:Shalimar_Bagh_Srinagar_Kashmir.jpg",
            {"width": 1600, "height": 1000},
            "Shalimar Bagh",
            "Jammu And Kashmir",
            1.5,
        )
        delhi_score = finder._score_candidate(
            "File:Shalimar_Bagh_Delhi.jpg",
            {"width": 1600, "height": 1000},
            "Shalimar Bagh",
            "Jammu And Kashmir",
            1.5,
        )
        self.assertGreater(srinagar_score, delhi_score)

    def test_score_candidate_disambiguates_dal_lake_dharamshala_from_srinagar(self):
        finder = SpotImageFinder(delay_seconds=0)
        hp_score = finder._score_candidate(
            "File:Dal_Lake_Dharamshala_Himachal.jpg",
            {"width": 1600, "height": 1000},
            "Dal Lake, Dharamshala",
            "Himachal Pradesh",
            1.5,
        )
        jk_score = finder._score_candidate(
            "File:Dal_Lake_Hazratbal_Srinagar_Kashmir.jpg",
            {"width": 1600, "height": 1000},
            "Dal Lake, Dharamshala",
            "Himachal Pradesh",
            1.5,
        )
        self.assertGreater(hp_score, jk_score)

    def test_min_state_id_and_workers_create_per_state_reports(self):
        punjab = State.objects.create(id=3, country=self.country, name="Punjab", type="S", slug="punjab")
        TravelSpot.objects.create(
            id=626,
            name="Golden Temple",
            slug="golden-temple",
            state=punjab,
            country=self.country,
            latitude="31.62000000",
            longitude="74.87650000",
            is_active=True,
        )
        fake_jpeg = _make_jpeg_bytes(1600, 900)
        candidates = [
            ImageCandidate(
                file_title=f"File:Golden_Temple_{idx}.jpg",
                url=f"https://example.org/gt_{idx}.jpg",
                width=1600,
                height=900,
                license="CC BY-SA 4.0",
                caption=f"Golden Temple {idx}",
                source="commons_cat:Category:Golden Temple",
                score=10.0 - idx,
            )
            for idx in range(1, 6)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(SpotImageFinder, "find_images", return_value=candidates), patch.object(
                SpotImageDownloader, "_download_bytes", return_value=fake_jpeg
            ):
                call_command(
                    "download_spot_images",
                    min_state_id=3,
                    max_state_id=3,
                    limit=5,
                    workers=2,
                    output_dir=tmpdir,
                    delay=0,
                )

            reports_dir = Path(tmpdir) / "reports"
            self.assertTrue((reports_dir / "state_3.json").is_file())
            self.assertFalse((reports_dir / "state_7.json").exists())
            state_report = json.loads((reports_dir / "state_3.json").read_text(encoding="utf-8"))
            self.assertEqual(state_report["state_id"], 3)
            self.assertEqual(state_report["downloaded_total"], 5)
            self.assertEqual(state_report["places"][0]["name"], "Golden Temple")

    def test_rebuild_reports_includes_all_states_and_places(self):
        jk = State.objects.create(id=1, country=self.country, name="Jammu And Kashmir", type="U", slug="jk")
        chd = State.objects.create(id=4, country=self.country, name="Chandigarh", type="U", slug="chandigarh")
        srinagar = TravelSpot.objects.create(
            id=1146,
            name="Srinagar",
            slug="srinagar",
            state=jk,
            country=self.country,
            latitude="34.08370000",
            longitude="74.79730000",
            is_active=True,
        )
        fake_jpeg = _make_jpeg_bytes(1280, 720)
        candidates = [
            ImageCandidate(
                file_title=f"File:Srinagar_{idx}.jpg",
                url=f"https://example.org/sgr_{idx}.jpg",
                width=1280,
                height=720,
                license="CC BY-SA 4.0",
                caption=f"Srinagar {idx}",
                source="wikipedia:Srinagar",
                score=10.0 - idx,
            )
            for idx in range(1, 6)
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(SpotImageFinder, "find_images", return_value=candidates), patch.object(
                SpotImageDownloader, "_download_bytes", return_value=fake_jpeg
            ):
                call_command(
                    "download_spot_images",
                    state_id=1,
                    limit=5,
                    output_dir=tmpdir,
                    delay=0,
                )

            # Now run --rebuild-reports (zero network calls) and verify states 1, 4, 7 appear in summary
            call_command(
                "download_spot_images",
                rebuild_reports=True,
                limit=5,
                output_dir=tmpdir,
            )
            summary = json.loads((Path(tmpdir) / "all_states_summary.json").read_text(encoding="utf-8"))
            state_ids = [s["state_id"] for s in summary["states"]]
            self.assertIn(1, state_ids)
            self.assertIn(chd.id, state_ids)
            jk_entry = next(s for s in summary["states"] if s["state_id"] == 1)
            self.assertEqual(jk_entry["total_places"], 1)
            self.assertEqual(jk_entry["total_images"], 5)
            self.assertEqual(jk_entry["places"][0]["travelspot_id"], srinagar.travelspot_id)


class TravelSpotDetailAuthTests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        from account.models import Role, User, UserRole

        self.client = APIClient()
        self.role_admin, _ = Role.objects.get_or_create(slug="admin", defaults={"name": "Admin", "is_active": True})
        self.admin = User.objects.create_superuser(
            email="ts_admin@example.com",
            password="StrongPassword123!",
            first_name="Spot",
            last_name="Admin",
            tc=True,
        )
        self.creator = User.objects.create_user(
            email="ts_creator@example.com",
            password="StrongPassword123!",
            first_name="Spot",
            last_name="Creator",
            tc=True,
        )
        self.viewer = User.objects.create_user(
            email="ts_viewer@example.com",
            password="StrongPassword123!",
            first_name="Spot",
            last_name="Viewer",
            tc=True,
        )
        self.role_admin_user = User.objects.create_user(
            email="ts_role_admin@example.com",
            password="StrongPassword123!",
            first_name="Role",
            last_name="Admin",
            tc=True,
        )
        UserRole.objects.get_or_create(user=self.role_admin_user, role=self.role_admin)

        self.spot = TravelSpot.objects.create(
            name="Red Fort",
            slug="red-fort",
            is_active=True,
            created_by=self.creator,
        )

    def test_detail_view_works_for_authenticated_users_and_skips_admin_and_creator_view_counts(self):
        # 1. Admin (superuser) does not crash with AttributeError and does not increment view_count
        self.client.force_authenticate(user=self.admin)
        r_admin = self.client.get("/api/v1/travel-spots/red-fort/", REMOTE_ADDR="10.0.0.1")
        self.assertEqual(r_admin.status_code, 200)
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.view_count, 0)

        # 2. Role-based admin does not increment view_count
        self.client.force_authenticate(user=self.role_admin_user)
        r_role_admin = self.client.get("/api/v1/travel-spots/red-fort/", REMOTE_ADDR="10.0.0.2")
        self.assertEqual(r_role_admin.status_code, 200)
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.view_count, 0)

        # 3. Creator does not increment view_count
        self.client.force_authenticate(user=self.creator)
        r_creator = self.client.get("/api/v1/travel-spots/red-fort/", REMOTE_ADDR="10.0.0.3")
        self.assertEqual(r_creator.status_code, 200)
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.view_count, 0)

        # 4. Regular authenticated user increments view_count
        self.client.force_authenticate(user=self.viewer)
        r_viewer = self.client.get("/api/v1/travel-spots/red-fort/", REMOTE_ADDR="10.0.0.4")
        self.assertEqual(r_viewer.status_code, 200)
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.view_count, 1)

        # 5. Anonymous user increments view_count
        self.client.force_authenticate(user=None)
        r_anon = self.client.get("/api/v1/travel-spots/red-fort/", REMOTE_ADDR="10.0.0.5")
        self.assertEqual(r_anon.status_code, 200)
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.view_count, 2)


class TravelSpotListPaginationTests(TestCase):
    def setUp(self):
        from rest_framework.test import APIClient
        from travelhub.models import SpotCategory

        self.client = APIClient()
        self.cat_fort = SpotCategory.objects.create(name="Fort", slug="fort", is_active=True)

        # Create 24 active spots and 1 inactive spot (default page_size is 18)
        for idx in range(1, 25):
            spot = TravelSpot.objects.create(
                name=f"Heritage Place {idx}",
                slug=f"heritage-place-{idx}",
                is_active=True,
                view_count=idx * 10,
            )
            if idx <= 4:
                spot.categories.add(self.cat_fort)

        TravelSpot.objects.create(
            name="Inactive Spot",
            slug="inactive-spot",
            is_active=False,
        )

    def test_public_list_returns_full_total_count_across_cursor_pages(self):
        res_p1 = self.client.get("/api/v1/travel-spots/")
        self.assertEqual(res_p1.status_code, 200)
        data_p1 = json.loads(res_p1.content.decode("utf-8"))["data"]
        self.assertEqual(len(data_p1["results"]), 18)
        self.assertEqual(data_p1["total_count"], 24)
        self.assertEqual(data_p1["count"], 24)
        self.assertIsNotNone(data_p1["next"])

        # Follow cursor to page 2
        from urllib.parse import urlparse, parse_qs
        cursor = parse_qs(urlparse(data_p1["next"]).query)["cursor"][0]
        res_p2 = self.client.get(f"/api/v1/travel-spots/?cursor={cursor}")
        self.assertEqual(res_p2.status_code, 200)
        data_p2 = json.loads(res_p2.content.decode("utf-8"))["data"]
        self.assertEqual(len(data_p2["results"]), 6)
        self.assertEqual(data_p2["total_count"], 24)
        self.assertEqual(data_p2["count"], 24)
        self.assertIsNone(data_p2["next"])

        # Filtered count returns exact matching subset count
        res_filtered = self.client.get(f"/api/v1/travel-spots/?category={self.cat_fort.id}")
        self.assertEqual(res_filtered.status_code, 200)
        data_filtered = json.loads(res_filtered.content.decode("utf-8"))["data"]
        self.assertEqual(data_filtered["total_count"], 4)
        self.assertEqual(len(data_filtered["results"]), 4)
