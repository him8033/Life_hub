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

    def test_download_spot_creates_constant_spot_images_folder_structure(self):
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

            place_dir = Path(tmpdir) / "travelhub" / "travelspots" / self.qutub.travelspot_id / "spot_images"
            self.assertTrue(place_dir.is_dir())
            for idx in range(1, 6):
                self.assertTrue((place_dir / f"{idx}.jpg").is_file())

            meta = json.loads((place_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["state_id"], 7)
            self.assertEqual(meta["place_id"], 2)
            self.assertEqual(meta["travelspot_id"], self.qutub.travelspot_id)
            self.assertEqual(meta["folder"], f"travelhub/travelspots/{self.qutub.travelspot_id}/spot_images")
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

    def test_migrate_legacy_layout_moves_state_folders_and_updates_reports(self):
        fake_jpeg = _make_jpeg_bytes(1280, 720)
        with tempfile.TemporaryDirectory() as tmpdir:
            legacy_dir = Path(tmpdir) / "7" / self.qutub.travelspot_id
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / "1.jpg").write_bytes(fake_jpeg)
            (legacy_dir / "metadata.json").write_text(
                json.dumps(
                    {
                        "place_id": 2,
                        "travelspot_id": self.qutub.travelspot_id,
                        "name": "Qutub Minar",
                        "state_id": 7,
                        "state_name": "Delhi",
                        "folder": f"7/{self.qutub.travelspot_id}",
                        "image_count": 1,
                        "images": [{"filename": "1.jpg"}],
                    }
                ),
                encoding="utf-8",
            )

            call_command(
                "download_spot_images",
                migrate_layout=True,
                limit=5,
                output_dir=tmpdir,
            )

            target_dir = Path(tmpdir) / "travelhub" / "travelspots" / self.qutub.travelspot_id / "spot_images"
            self.assertTrue((target_dir / "1.jpg").is_file())
            self.assertFalse((Path(tmpdir) / "7").exists())
            migrated_meta = json.loads((target_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(
                migrated_meta["folder"],
                f"travelhub/travelspots/{self.qutub.travelspot_id}/spot_images",
            )
            summary = json.loads((Path(tmpdir) / "all_states_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["total_places"], 1)
            self.assertEqual(summary["total_images"], 1)
            self.assertEqual(
                summary["states"][0]["places"][0]["folder"],
                f"travelhub/travelspots/{self.qutub.travelspot_id}/spot_images",
            )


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


class TravelSpotDefaultCloudinaryImageTests(TestCase):
    """Verify TravelSpot image CRUD uses default Cloudinary storage without Storage Hub."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        from travelhub.models import TravelSpot

        self.client = APIClient()
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(
            email="travel_img_admin@example.com",
            first_name="Img",
            last_name="Admin",
            tc=True,
            password="StrongPassword123!",
        )
        self.client.force_authenticate(user=self.admin)
        self.spot = TravelSpot.objects.create(
            name="Amer Fort",
            slug="amer-fort-cloudinary-test",
            is_active=True,
            created_by=self.admin,
            updated_by=self.admin,
        )

    @staticmethod
    def _make_png(name="spot.png"):
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile

        buf = io.BytesIO()
        Image.new("RGB", (8, 8), color=(30, 120, 200)).save(buf, format="PNG")
        return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")

    def test_upload_replace_and_delete_use_default_cloudinary(self):
        import json
        from unittest.mock import patch
        from travelhub.models.spot_image import SpotImage

        upload_returns = [
            {"public_id": "travelhub/spots/test_img_1", "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/travelhub/spots/test_img_1.png"},
            {"public_id": "travelhub/spots/test_img_2", "secure_url": "https://res.cloudinary.com/demo/image/upload/v2/travelhub/spots/test_img_2.png"},
        ]

        with patch("cloudinary.uploader.upload", side_effect=upload_returns) as mock_upload:
            res_create = self.client.post(
                f"/api/v1/admin/travel-spots/{self.spot.travelspot_id}/images/",
                {"image": self._make_png("first.png"), "caption": "Main gate", "is_primary": True},
                format="multipart",
            )

        self.assertIn(res_create.status_code, (200, 201), res_create.content.decode("utf-8"))
        mock_upload.assert_called_once()
        spot_image = SpotImage.objects.get(travelspot=self.spot)
        self.assertEqual(spot_image.public_id, "travelhub/spots/test_img_1")
        self.assertFalse(hasattr(spot_image, "storage_asset"))
        self.assertFalse(hasattr(spot_image, "file_path"))

        with (
            patch("cloudinary.uploader.upload", return_value=upload_returns[1]) as mock_replace_upload,
            patch("cloudinary.uploader.destroy") as mock_destroy_old,
        ):
            res_replace = self.client.put(
                f"/api/v1/admin/travel-spots/images/{spot_image.spotimage_id}/replace/",
                {"image": self._make_png("second.png"), "caption": "Updated gate"},
                format="multipart",
            )

        self.assertEqual(res_replace.status_code, 200, res_replace.content.decode("utf-8"))
        mock_replace_upload.assert_called_once()
        mock_destroy_old.assert_called_once_with("travelhub/spots/test_img_1")
        spot_image.refresh_from_db()
        self.assertEqual(spot_image.public_id, "travelhub/spots/test_img_2")

        with patch("cloudinary.uploader.upload", return_value={"public_id": "travelhub/spots/test_img_3", "secure_url": "https://res.cloudinary.com/demo/image/upload/v3/travelhub/spots/test_img_3.png"}) as mock_upload_extra:
            res_extra = self.client.post(
                f"/api/v1/admin/travel-spots/{self.spot.travelspot_id}/images/",
                {"image": self._make_png("extra.png"), "caption": "Courtyard", "is_primary": False},
                format="multipart",
            )

        self.assertIn(res_extra.status_code, (200, 201), res_extra.content.decode("utf-8"))
        mock_upload_extra.assert_called_once()
        extra_image = SpotImage.objects.get(travelspot=self.spot, public_id="travelhub/spots/test_img_3")

        with patch("cloudinary.uploader.destroy") as mock_delete_destroy:
            res_delete = self.client.delete(
                f"/api/v1/admin/travel-spots/images/{extra_image.spotimage_id}/delete/"
            )

        self.assertIn(res_delete.status_code, (200, 204), res_delete.content.decode("utf-8"))
        payload = json.loads(res_delete.content.decode("utf-8")) if res_delete.content else {}
        if payload:
            self.assertTrue(payload.get("success", True))
        mock_delete_destroy.assert_called_once_with("travelhub/spots/test_img_3")
        self.assertFalse(SpotImage.objects.filter(spotimage_id=extra_image.spotimage_id).exists())

        with patch("cloudinary.uploader.destroy") as mock_last_destroy:
            res_last_delete = self.client.delete(
                f"/api/v1/admin/travel-spots/images/{spot_image.spotimage_id}/delete/"
            )
        self.assertEqual(res_last_delete.status_code, 400)
        mock_last_destroy.assert_not_called()

    def test_draft_spot_allows_deleting_last_image_and_resets_completion_status(self):
        from unittest.mock import patch
        from travelhub.models import TravelSpot
        from travelhub.models.spot_image import SpotImage

        draft_spot = TravelSpot.objects.create(
            name="Draft Fort",
            slug="draft-fort-cloudinary-test",
            is_active=False,
            completion_status="details",
            created_by=self.admin,
            updated_by=self.admin,
        )

        with patch(
            "cloudinary.uploader.upload",
            return_value={
                "public_id": "travelhub/spots/draft_img_1",
                "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/travelhub/spots/draft_img_1.png",
            },
        ) as mock_upload:
            res_create = self.client.post(
                f"/api/v1/admin/travel-spots/{draft_spot.travelspot_id}/images/",
                {"image": self._make_png("draft.png"), "caption": "Draft photo"},
                format="multipart",
            )

        self.assertEqual(res_create.status_code, 201, res_create.content.decode("utf-8"))
        mock_upload.assert_called_once()
        draft_spot.refresh_from_db()
        self.assertEqual(draft_spot.completion_status, "images")
        draft_img = SpotImage.objects.get(travelspot=draft_spot)

        with patch("cloudinary.uploader.destroy") as mock_destroy:
            res_delete = self.client.delete(
                f"/api/v1/admin/travel-spots/images/{draft_img.spotimage_id}/delete/"
            )

        self.assertEqual(res_delete.status_code, 200, res_delete.content.decode("utf-8"))
        mock_destroy.assert_called_once_with("travelhub/spots/draft_img_1")
        self.assertFalse(SpotImage.objects.filter(spotimage_id=draft_img.spotimage_id).exists())
        draft_spot.refresh_from_db()
        self.assertEqual(draft_spot.completion_status, "details")

    def test_hardcoded_external_urls_preserved_across_serializers_and_api(self):
        import json
        from unittest.mock import patch
        from public.services.home_summary_service import PublicHomeService
        from travelhub.models import TravelSpot
        from travelhub.models.spot_image import SpotImage
        from travelhub.serializers.nearby_spot import NearbySpotSerializer
        from travelhub.serializers.spot_image import SpotImageSerializer
        from travelhub.serializers.travel_spot import TravelSpotSerializer

        hardcoded_url = "https://cdn.example.com/travelhub/spots/cover.jpg?v=2"
        spot_ext = TravelSpot.objects.create(
            name="Manual URL Fort",
            slug="manual-url-fort-test",
            is_active=True,
            completion_status="details",
            view_count=999999,
            created_by=self.admin,
            updated_by=self.admin,
        )

        # Simulate direct DB/CSV insert with hardcoded URL and empty public_id
        ext_img = SpotImage.objects.create(
            travelspot=spot_ext,
            image=hardcoded_url,
            public_id="",
            caption="Supabase / CDN image",
            created_by=self.admin,
            updated_by=self.admin,
        )
        ext_img.refresh_from_db()
        self.assertEqual(ext_img.get_image_url(), hardcoded_url)
        self.assertEqual(str(ext_img.image), hardcoded_url)
        self.assertEqual(ext_img.image.url, hardcoded_url)
        self.assertEqual(SpotImageSerializer(ext_img).data["image_url"], hardcoded_url)
        self.assertEqual(TravelSpotSerializer(spot_ext).data["primary_image"]["image"], hardcoded_url)
        setattr(spot_ext, "distance_km", 1.2)
        self.assertEqual(NearbySpotSerializer(spot_ext).data["primary_image"], hardcoded_url)

        summary = PublicHomeService.get_home_summary()
        matched_featured = [
            item for item in summary["featured_spots"] if item["travelspot_id"] == spot_ext.travelspot_id
        ]
        self.assertEqual(len(matched_featured), 1)
        self.assertEqual(matched_featured[0]["primary_image"]["image"], hardcoded_url)

        # Legacy cld/ prefixed image value resolves through Cloudinary without error
        cld_prefixed = SpotImage.objects.create(
            travelspot=spot_ext,
            image="cld/travelhub/spots/legacy_prefixed",
            public_id="",
            caption="Legacy prefixed",
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.assertIn("travelhub/spots/legacy_prefixed", cld_prefixed.get_image_url())

        # API manual URL creation skips Cloudinary upload and preserves URL verbatim
        api_url = "https://cdn.example.com/manual/gallery.png"
        draft_spot = TravelSpot.objects.create(
            name="Draft Manual URL Spot",
            slug="draft-manual-url-spot",
            is_active=False,
            completion_status="details",
            created_by=self.admin,
            updated_by=self.admin,
        )
        with patch("cloudinary.uploader.upload") as mock_upload:
            res_invalid = self.client.post(
                f"/api/v1/admin/travel-spots/{draft_spot.travelspot_id}/images/",
                {"image_url": "ftp://invalid.example.com/img.png"},
                format="json",
            )
            self.assertEqual(res_invalid.status_code, 400)

            res_create = self.client.post(
                f"/api/v1/admin/travel-spots/{draft_spot.travelspot_id}/images/",
                {"image_url": api_url, "caption": "Manual URL photo"},
                format="json",
            )

        self.assertEqual(res_create.status_code, 201, res_create.content.decode("utf-8"))
        mock_upload.assert_not_called()
        draft_spot.refresh_from_db()
        self.assertEqual(draft_spot.completion_status, "images")
        created_data = json.loads(res_create.content.decode("utf-8"))["data"]
        self.assertEqual(created_data["image_url"], api_url)

        # Replacing hardcoded URL with another hardcoded URL and then deleting skips Cloudinary destroy
        new_api_url = "https://cdn.example.com/manual/replaced.webp"
        with patch("cloudinary.uploader.destroy") as mock_destroy:
            res_replace = self.client.put(
                f"/api/v1/admin/travel-spots/images/{created_data['spotimage_id']}/replace/",
                {"image_url": new_api_url, "caption": "Updated external link"},
                format="json",
            )
            self.assertEqual(res_replace.status_code, 200, res_replace.content.decode("utf-8"))
            replaced_img = SpotImage.objects.get(spotimage_id=created_data["spotimage_id"])
            self.assertEqual(replaced_img.get_image_url(), new_api_url)
            self.assertEqual(replaced_img.public_id, "")

            res_delete = self.client.delete(
                f"/api/v1/admin/travel-spots/images/{created_data['spotimage_id']}/delete/"
            )
            self.assertEqual(res_delete.status_code, 200, res_delete.content.decode("utf-8"))
            mock_destroy.assert_not_called()

    def test_main_listing_delete_performs_hard_delete_and_cleans_cloudinary_only(self):
        from unittest.mock import patch
        from travelhub.models import TravelSpot
        from travelhub.models.spot_image import SpotImage
        from travelhub.models.travelspot_view import TravelSpotView

        spot = TravelSpot.objects.create(
            name="Disposable Spot",
            slug="disposable-spot-hard-delete",
            is_active=True,
            created_by=self.admin,
            updated_by=self.admin,
        )
        SpotImage.objects.create(
            travelspot=spot,
            image="travelhub/spots/hard_delete_cld_1",
            public_id="travelhub/spots/hard_delete_cld_1",
            caption="Cloudinary photo",
            created_by=self.admin,
            updated_by=self.admin,
        )
        SpotImage.objects.create(
            travelspot=spot,
            image="https://cdn.example.com/spots/hard_delete_ext.jpg",
            public_id="",
            caption="Hardcoded URL photo",
            created_by=self.admin,
            updated_by=self.admin,
        )
        TravelSpotView.objects.create(travelspot=spot, ip_address="127.0.0.1")

        with patch("cloudinary.uploader.destroy") as mock_destroy:
            res = self.client.delete(f"/api/v1/admin/travel-spots/{spot.travelspot_id}/")

        self.assertEqual(res.status_code, 204)
        self.assertFalse(TravelSpot.objects.filter(travelspot_id=spot.travelspot_id).exists())
        self.assertEqual(SpotImage.objects.filter(travelspot_id=spot.id).count(), 0)
        self.assertEqual(TravelSpotView.objects.filter(travelspot_id=spot.id).count(), 0)
        mock_destroy.assert_called_once_with("travelhub/spots/hard_delete_cld_1")

    def test_bucket_path_variable_urls_resolve_dynamically_from_system_settings(self):
        import json
        from unittest.mock import patch
        from public.services.home_summary_service import PublicHomeService
        from system_settings.models import GlobalSystemSetting
        from travelhub.models import TravelSpot
        from travelhub.models.spot_image import SpotImage
        from travelhub.serializers.nearby_spot import NearbySpotSerializer
        from travelhub.serializers.spot_image import SpotImageSerializer
        from travelhub.serializers.travel_spot import TravelSpotSerializer

        cfg = GlobalSystemSetting.get_solo()
        cfg.common_bucket_path = "https://supabase-a.example.co/storage/v1/object/public/LifeHub"
        cfg.save()

        spot_var = TravelSpot.objects.create(
            name="Bucket Variable Spot",
            slug="bucket-var-spot-test",
            is_active=True,
            completion_status="details",
            view_count=999998,
            created_by=self.admin,
            updated_by=self.admin,
        )

        # Validation rejects traversal, missing relative path, or non-token prefixes
        with patch("cloudinary.uploader.upload") as mock_upload:
            res_bad_empty = self.client.post(
                f"/api/v1/admin/travel-spots/{spot_var.travelspot_id}/images/",
                {"image_url": "$bucket_path/"},
                format="json",
            )
            self.assertEqual(res_bad_empty.status_code, 400)

            res_bad_trav = self.client.post(
                f"/api/v1/admin/travel-spots/{spot_var.travelspot_id}/images/",
                {"image_url": "$bucket_path/../secrets.jpg"},
                format="json",
            )
            self.assertEqual(res_bad_trav.status_code, 400)

            res_create = self.client.post(
                f"/api/v1/admin/travel-spots/{spot_var.travelspot_id}/images/",
                {
                    "image_url": "${bucket_path}///travelhub/spots/sample_1.jpg",
                    "caption": "Bucket variable photo",
                },
                format="json",
            )
            mock_upload.assert_not_called()

        self.assertEqual(res_create.status_code, 201, res_create.content.decode("utf-8"))
        created = json.loads(res_create.content.decode("utf-8"))["data"]
        self.assertEqual(created["image"], "$bucket_path/travelhub/spots/sample_1.jpg")
        expected_a = "https://supabase-a.example.co/storage/v1/object/public/LifeHub/travelhub/spots/sample_1.jpg"
        self.assertEqual(created["image_url"], expected_a)

        # Updating common_bucket_path in System Settings dynamically updates all serializers & PublicHomeService
        cfg.common_bucket_path = "https://cdn-b.example.com/media/"
        cfg.save()

        expected_b = "https://cdn-b.example.com/media/travelhub/spots/sample_1.jpg"
        img_obj = SpotImage.objects.get(spotimage_id=created["spotimage_id"])
        self.assertEqual(img_obj.get_image_url(), expected_b)
        self.assertEqual(SpotImageSerializer(img_obj).data["image_url"], expected_b)
        self.assertEqual(TravelSpotSerializer(spot_var).data["primary_image"]["image"], expected_b)
        setattr(spot_var, "distance_km", 2.4)
        self.assertEqual(NearbySpotSerializer(spot_var).data["primary_image"], expected_b)

        summary = PublicHomeService.get_home_summary()
        matched = [item for item in summary["featured_spots"] if item["travelspot_id"] == spot_var.travelspot_id]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["primary_image"]["image"], expected_b)

        # Replace with a $bucket_path value and hard delete spot: never calls Cloudinary destroy
        with patch("cloudinary.uploader.destroy") as mock_destroy:
            res_replace = self.client.put(
                f"/api/v1/admin/travel-spots/images/{created['spotimage_id']}/replace/",
                {"image_url": "$bucket_path/travelhub/spots/sample_2.webp"},
                format="json",
            )
            self.assertEqual(res_replace.status_code, 200)
            img_obj.refresh_from_db()
            self.assertEqual(img_obj.get_image_url(), "https://cdn-b.example.com/media/travelhub/spots/sample_2.webp")

            res_spot_delete = self.client.delete(f"/api/v1/admin/travel-spots/{spot_var.travelspot_id}/")
            self.assertEqual(res_spot_delete.status_code, 204)
            mock_destroy.assert_not_called()


