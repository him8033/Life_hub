"""Django management command to download TravelSpot images into travelhub/travelspots/<travelspot_id>/spot_images/."""

from __future__ import annotations

import json
import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import groupby
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from locations.models import State
from travelhub.models.travel_spot import TravelSpot
from travelhub.services.image_fetcher import SpotImageDownloader


class Command(BaseCommand):
    help = "Download TravelSpot images locally organized by <output_dir>/travelhub/travelspots/<travelspot_id>/spot_images/."

    def add_arguments(self, parser):
        parser.add_argument(
            "--place-id",
            type=int,
            help="Numeric TravelSpot primary key (id) to download (e.g. 2 for Qutub Minar).",
        )
        parser.add_argument(
            "--travelspot-id",
            type=str,
            help="TravelSpot ULID (travelspot_id) to download.",
        )
        parser.add_argument(
            "--place-name",
            type=str,
            help="Case-insensitive TravelSpot name filter (exact match first, then substring).",
        )
        parser.add_argument(
            "--state-id",
            type=int,
            help="Numeric State ID (LGD state code, e.g. 1 for Jammu And Kashmir).",
        )
        parser.add_argument(
            "--min-state-id",
            type=int,
            help="Minimum State ID inclusive (e.g. 3 to run from Punjab onwards in DB order).",
        )
        parser.add_argument(
            "--max-state-id",
            type=int,
            help="Maximum State ID inclusive.",
        )
        parser.add_argument(
            "--state",
            type=str,
            help="State name or slug filter (e.g. Delhi).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=5,
            help="Maximum number of images to download per place (default: 5).",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=1,
            help="Number of concurrent spot workers per state (1-4, default: 1).",
        )
        parser.add_argument(
            "--output-dir",
            type=str,
            default="downloads/travelspot_images",
            help="Base output directory relative to BASE_DIR or absolute path.",
        )
        parser.add_argument(
            "--max-width",
            type=int,
            default=1280,
            help="Maximum image width in pixels for saved JPEGs (default: 1280).",
        )
        parser.add_argument(
            "--quality",
            type=int,
            default=86,
            help="JPEG quality 1-95 (default: 86).",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=0.25,
            help="Polite delay in seconds between downloads/API requests (default: 0.25).",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Re-download images even if the target travelhub/travelspots/<travelspot_id>/spot_images/ folder already has them.",
        )
        parser.add_argument(
            "--rebuild-reports",
            action="store_true",
            help="Rebuild all_states_summary.json, last_run_report.json, and per-state reports from local downloads without fetching.",
        )
        parser.add_argument(
            "--migrate-layout",
            action="store_true",
            help="Move existing <state_id>/<travelspot_id>/ folders into travelhub/travelspots/<travelspot_id>/spot_images/ and update manifests.",
        )

    def _resolve_output_dir(self, raw_dir: str) -> Path:
        path = Path(raw_dir)
        if path.is_absolute():
            return path
        return Path(settings.BASE_DIR) / path

    def _build_queryset(self, options):
        qs = TravelSpot.objects.select_related("state").filter(
            deleted_at__isnull=True,
            is_active=True,
        )

        if options.get("state_id") is not None:
            qs = qs.filter(state_id=options["state_id"])

        if options.get("min_state_id") is not None:
            qs = qs.filter(state_id__gte=options["min_state_id"])

        if options.get("max_state_id") is not None:
            qs = qs.filter(state_id__lte=options["max_state_id"])

        if options.get("state"):
            state_val = options["state"].strip()
            qs = qs.filter(
                Q(state__name__iexact=state_val) | Q(state__slug__iexact=state_val)
            )

        if options.get("place_id") is not None:
            qs = qs.filter(id=options["place_id"])

        if options.get("travelspot_id"):
            qs = qs.filter(travelspot_id=options["travelspot_id"].strip())

        if options.get("place_name"):
            name_val = options["place_name"].strip()
            exact_qs = qs.filter(name__iexact=name_val)
            qs = exact_qs if exact_qs.exists() else qs.filter(name__icontains=name_val)

        return qs.order_by("state_id", "id")

    def _process_state_batch(
        self,
        downloader: SpotImageDownloader,
        spots: list[TravelSpot],
        limit: int,
        overwrite: bool,
        workers: int,
        global_offset: int,
        total_places: int,
    ) -> list[dict]:
        """Process all TravelSpots within a single state, preserving DB id order in returned results."""
        if workers <= 1 or len(spots) <= 1:
            results = []
            for idx, spot in enumerate(spots, start=1):
                res = downloader.download_spot(spot, limit=limit, overwrite=overwrite)
                self._log_spot_result(global_offset + idx, total_places, res, limit)
                results.append(res)
            return results

        ordered_results: dict[int, dict] = {}
        completed = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(downloader.download_spot, spot, limit, overwrite): spot
                for spot in spots
            }
            for future in as_completed(future_map):
                spot = future_map[future]
                completed += 1
                res = future.result()
                ordered_results[spot.id] = res
                self._log_spot_result(global_offset + completed, total_places, res, limit)

        return [ordered_results[spot.id] for spot in spots]

    def _log_spot_result(self, current_idx: int, total: int, result: dict, limit: int) -> None:
        count = result["downloaded"]
        state_label = result["state_name"] or result["state_id"]
        if result["skipped"]:
            self.stdout.write(
                f"[{current_idx}/{total}] SKIP {result['name']} ({state_label}) -> {result['folder']} ({count} files)"
            )
        else:
            status_fn = self.style.SUCCESS if count >= limit else self.style.WARNING
            self.stdout.write(
                status_fn(
                    f"[{current_idx}/{total}] SAVED {count}/{limit} for {result['name']} ({state_label}) -> {result['folder']}"
                )
            )
        self.stdout.flush()

    def _migrate_legacy_layout(self, output_root: Path) -> int:
        """Move legacy <state_id>/<travelspot_id>/ folders to travelhub/travelspots/<travelspot_id>/spot_images/."""
        if not output_root.is_dir():
            return 0

        moved = 0
        travelspots_root = output_root / "travelhub" / "travelspots"
        travelspots_root.mkdir(parents=True, exist_ok=True)

        state_dirs = sorted(
            [p for p in output_root.iterdir() if p.is_dir() and p.name.isdigit()],
            key=lambda p: int(p.name),
        )
        for state_dir in state_dirs:
            for place_dir in list(state_dir.iterdir()):
                if not place_dir.is_dir():
                    continue
                travelspot_id = place_dir.name
                target_dir = travelspots_root / travelspot_id / "spot_images"
                target_dir.parent.mkdir(parents=True, exist_ok=True)

                if not target_dir.exists():
                    shutil.move(str(place_dir), str(target_dir))
                else:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    for item in list(place_dir.iterdir()):
                        dest = target_dir / item.name
                        if not dest.exists():
                            shutil.move(str(item), str(dest))
                    if not any(place_dir.iterdir()):
                        place_dir.rmdir()

                meta_path = target_dir / "metadata.json"
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    meta["folder"] = f"travelhub/travelspots/{travelspot_id}/spot_images"
                    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

                moved += 1

            if state_dir.is_dir() and not any(state_dir.iterdir()):
                state_dir.rmdir()

        return moved

    def _collect_disk_places_by_state(self, output_root: Path) -> dict[int, list[tuple]]:
        """Collect all place image directories grouped by state_id (preferring constant spot_images layout)."""
        db_spots = {
            row["travelspot_id"]: row
            for row in TravelSpot.objects.select_related("state").values(
                "travelspot_id", "id", "name", "state_id", "state__name"
            )
        }
        grouped: dict[int, list[tuple]] = {}
        seen_ids: set[str] = set()

        def register_place_dir(place_dir: Path, travelspot_id: str, fallback_state_id: int | None = None) -> None:
            if travelspot_id in seen_ids:
                return
            seen_ids.add(travelspot_id)
            jpgs = sorted(f.name for f in place_dir.iterdir() if f.is_file() and f.suffix.lower() == ".jpg")
            meta_path = place_dir / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
            db_info = db_spots.get(travelspot_id) or {}
            sid = meta.get("state_id") or db_info.get("state_id") or fallback_state_id or 0
            place_id = meta.get("place_id") or db_info.get("id") or 0
            if not meta.get("name") and db_info.get("name"):
                meta["name"] = db_info["name"]
            if not meta.get("state_name") and db_info.get("state__name"):
                meta["state_name"] = db_info["state__name"]
            grouped.setdefault(int(sid), []).append((place_id, travelspot_id, place_dir, jpgs, meta))

        constant_root = output_root / "travelhub" / "travelspots"
        if constant_root.is_dir():
            for spot_parent in constant_root.iterdir():
                if not spot_parent.is_dir():
                    continue
                spot_images_dir = spot_parent / "spot_images"
                if spot_images_dir.is_dir():
                    register_place_dir(spot_images_dir, spot_parent.name)

        for state_dir in output_root.iterdir():
            if not state_dir.is_dir() or not state_dir.name.isdigit():
                continue
            sid = int(state_dir.name)
            for place_dir in state_dir.iterdir():
                if place_dir.is_dir():
                    register_place_dir(place_dir, place_dir.name, fallback_state_id=sid)

        return grouped

    def _rebuild_master_reports(self, output_root: Path, limit: int, workers: int = 1, update_last_run: bool = False) -> dict:
        """Rebuild all_states_summary.json (and optionally per-state & last_run_report.json) from disk."""
        output_root.mkdir(parents=True, exist_ok=True)
        reports_dir = output_root / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)

        db_states = {s.id: s.name for s in State.objects.order_by("id")}
        grouped_places = self._collect_disk_places_by_state(output_root)
        all_state_ids = sorted(set(db_states.keys()) | set(grouped_places.keys()))

        hist: Counter[int] = Counter()
        total_places = 0
        total_images = 0
        states_with_places = 0
        zero_image_places = []
        all_low_places = []
        all_places = []
        completed_states = []
        states_summary = []

        for sid in all_state_ids:
            loaded = grouped_places.get(sid, [])
            loaded.sort(key=lambda item: (item[0], item[1]))
            state_name = db_states.get(sid) or (loaded[0][4].get("state_name", "") if loaded else str(sid))

            if loaded:
                states_with_places += 1

            s_places_full = []
            s_places_compact = []
            s_low = []
            s_images = 0
            s_five = 0
            s_zero = 0

            for place_id, travelspot_id, place_dir, jpgs, meta in loaded:
                cnt = len(jpgs)
                total_places += 1
                total_images += cnt
                s_images += cnt
                hist[cnt] += 1
                if cnt >= limit:
                    s_five += 1
                if cnt == 0:
                    s_zero += 1
                    zero_image_places.append(
                        {
                            "state_id": sid,
                            "state_name": state_name,
                            "place_id": place_id,
                            "travelspot_id": travelspot_id,
                            "name": meta.get("name"),
                        }
                    )

                rel_folder = f"travelhub/travelspots/{travelspot_id}/spot_images"
                full_entry = {
                    "place_id": place_id,
                    "travelspot_id": travelspot_id,
                    "name": meta.get("name"),
                    "state_id": sid,
                    "state_name": state_name,
                    "folder": str(place_dir),
                    "storage_folder": rel_folder,
                    "downloaded": cnt,
                    "skipped": False,
                }
                s_places_full.append(full_entry)
                all_places.append(full_entry)
                s_places_compact.append(
                    {
                        "place_id": place_id,
                        "travelspot_id": travelspot_id,
                        "name": meta.get("name"),
                        "folder": rel_folder,
                        "downloaded": cnt,
                    }
                )

                if cnt < limit:
                    low_item = {
                        "place_id": place_id,
                        "travelspot_id": travelspot_id,
                        "name": meta.get("name"),
                        "state_id": sid,
                        "state_name": state_name,
                        "count": cnt,
                    }
                    s_low.append(low_item)
                    all_low_places.append(low_item)

            if loaded:
                state_report = {
                    "state_id": sid,
                    "state_name": state_name,
                    "total_places": len(s_places_full),
                    "limit_per_place": limit,
                    "downloaded_total": s_images,
                    "skipped_places": 0,
                    "low_count_places": s_low,
                    "places": s_places_full,
                }
                (reports_dir / f"state_{sid}.json").write_text(
                    json.dumps(state_report, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                completed_states.append(
                    {
                        "state_id": sid,
                        "state_name": state_name,
                        "total_places": len(s_places_full),
                        "downloaded_total": s_images,
                        "skipped_places": 0,
                        "low_count": len(s_low),
                    }
                )

            states_summary.append(
                {
                    "state_id": sid,
                    "state_name": state_name,
                    "total_places": len(s_places_compact),
                    "total_images": s_images,
                    "five_image_places": s_five,
                    "low_count": len(s_low),
                    "zero_count": s_zero,
                    "low_count_places": s_low,
                    "places": s_places_compact,
                }
            )

        summary_payload = {
            "total_states_in_db": len(all_state_ids),
            "states_with_places": states_with_places,
            "total_places": total_places,
            "total_images": total_images,
            "limit_per_place": limit,
            "histogram": {str(k): v for k, v in sorted(hist.items())},
            "low_count_places_count": len(all_low_places),
            "zero_image_places_count": len(zero_image_places),
            "zero_image_places": zero_image_places,
            "low_count_places": all_low_places,
            "states": states_summary,
        }
        (output_root / "all_states_summary.json").write_text(
            json.dumps(summary_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        if update_last_run:
            last_run_payload = {
                "total_places": total_places,
                "limit_per_place": limit,
                "workers": workers,
                "output_root": str(output_root),
                "downloaded_total": total_images,
                "skipped_places": 0,
                "completed_states": completed_states,
                "low_count_places": all_low_places,
                "places": all_places,
            }
            (output_root / "last_run_report.json").write_text(
                json.dumps(last_run_payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

        return summary_payload

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be at least 1.")

        workers = max(1, min(options["workers"], 4))
        output_root = self._resolve_output_dir(options["output_dir"])

        if options.get("migrate_layout"):
            moved = self._migrate_legacy_layout(output_root)
            summary = self._rebuild_master_reports(
                output_root=output_root,
                limit=limit,
                workers=workers,
                update_last_run=True,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Migrated {moved} place folder(s) to travelhub/travelspots/<travelspot_id>/spot_images/. "
                    f"Reports updated: {summary['total_places']} place(s), {summary['total_images']} image(s)."
                )
            )
            return

        if options.get("rebuild_reports"):
            summary = self._rebuild_master_reports(
                output_root=output_root,
                limit=limit,
                workers=workers,
                update_last_run=True,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Rebuilt reports: {summary['states_with_places']} state(s) with places "
                    f"({summary['total_states_in_db']} total DB states), "
                    f"{summary['total_places']} place(s), {summary['total_images']} image(s)."
                )
            )
            return

        spots = list(self._build_queryset(options))
        total = len(spots)

        if total == 0:
            raise CommandError("No matching active TravelSpot records found.")

        downloader = SpotImageDownloader(
            output_root=output_root,
            max_width=options["max_width"],
            jpeg_quality=options["quality"],
            delay_seconds=options["delay"],
        )

        self.stdout.write(
            f"Downloading up to {limit} images per place for {total} place(s) into {output_root} (workers={workers})..."
        )
        self.stdout.flush()

        output_root.mkdir(parents=True, exist_ok=True)
        reports_dir = output_root / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        summary_path = output_root / "last_run_report.json"

        report = {
            "total_places": total,
            "limit_per_place": limit,
            "workers": workers,
            "output_root": str(output_root),
            "downloaded_total": 0,
            "skipped_places": 0,
            "completed_states": [],
            "low_count_places": [],
            "places": [],
        }

        processed_offset = 0
        for state_id, group in groupby(spots, key=lambda s: s.state_id):
            state_spots = list(group)
            state_name = state_spots[0].state.name if state_spots[0].state else str(state_id)
            self.stdout.write(
                f"=== State {state_id}: {state_name} ({len(state_spots)} place(s)) ==="
            )
            self.stdout.flush()

            state_results = self._process_state_batch(
                downloader=downloader,
                spots=state_spots,
                limit=limit,
                overwrite=options["overwrite"],
                workers=workers,
                global_offset=processed_offset,
                total_places=total,
            )
            processed_offset += len(state_spots)

            state_downloaded = 0
            state_skipped = 0
            state_low = []
            state_entries = []
            for res in state_results:
                count = res["downloaded"]
                if res["skipped"]:
                    state_skipped += 1
                    report["skipped_places"] += 1
                else:
                    state_downloaded += count
                    report["downloaded_total"] += count

                if count < limit:
                    low_entry = {
                        "place_id": res["place_id"],
                        "travelspot_id": res["travelspot_id"],
                        "name": res["name"],
                        "state_id": res["state_id"],
                        "state_name": res["state_name"],
                        "count": count,
                    }
                    state_low.append(low_entry)
                    report["low_count_places"].append(low_entry)

                place_entry = {
                    "place_id": res["place_id"],
                    "travelspot_id": res["travelspot_id"],
                    "name": res["name"],
                    "state_id": res["state_id"],
                    "state_name": res["state_name"],
                    "folder": res["folder"],
                    "downloaded": count,
                    "skipped": res["skipped"],
                }
                state_entries.append(place_entry)
                report["places"].append(place_entry)

            state_report = {
                "state_id": state_id,
                "state_name": state_name,
                "total_places": len(state_spots),
                "limit_per_place": limit,
                "downloaded_total": state_downloaded,
                "skipped_places": state_skipped,
                "low_count_places": state_low,
                "places": state_entries,
            }
            state_report_path = reports_dir / f"state_{state_id}.json"
            state_report_path.write_text(
                json.dumps(state_report, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            report["completed_states"].append(
                {
                    "state_id": state_id,
                    "state_name": state_name,
                    "total_places": len(state_spots),
                    "downloaded_total": state_downloaded,
                    "skipped_places": state_skipped,
                    "low_count": len(state_low),
                }
            )
            summary_path.write_text(
                json.dumps(report, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

        self._rebuild_master_reports(
            output_root=output_root,
            limit=limit,
            workers=workers,
            update_last_run=False,
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. Downloaded {report['downloaded_total']} image(s), "
                f"skipped {report['skipped_places']} place(s). Report: {summary_path}"
            )
        )
        self.stdout.flush()
