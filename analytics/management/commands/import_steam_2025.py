"""Import catalogue metadata from the Steam Game Dataset 2025 archive."""

import csv
import hashlib
import zipfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from analytics.models import Game, ImportRun


DATASET_DIR = "Steam Game Dataseet 2025"
APPLICATIONS = f"{DATASET_DIR}/applications.csv"
APPLICATION_GENRES = f"{DATASET_DIR}/application_genres.csv"
GENRES = f"{DATASET_DIR}/genres.csv"
APPLICATION_CATEGORIES = f"{DATASET_DIR}/application_categories.csv"
CATEGORIES = f"{DATASET_DIR}/categories.csv"
REQUIRED_MEMBERS = (
    APPLICATIONS,
    APPLICATION_GENRES,
    GENRES,
    APPLICATION_CATEGORIES,
    CATEGORIES,
)


class Command(BaseCommand):
    """Refresh only shared game-catalogue fields from the catalogue archive."""

    help = (
        "Import Steam catalogue metadata only. Player review histories are intentionally "
        "not imported; system-user analysis uses local or generated interactions."
    )

    def add_arguments(self, parser):
        default_zip = Path(settings.BASE_DIR).parent / "data" / "Steam Game Dataseet 2025.zip"
        parser.add_argument("--dataset-zip", default=str(default_zip))
        parser.add_argument(
            "--max-games",
            type=int,
            default=0,
            help="Maximum game rows to import; 0 imports every valid game.",
        )

    def handle(self, *args, **options):
        dataset_zip = Path(options["dataset_zip"])
        max_games = options["max_games"]
        if max_games < 0:
            raise CommandError("--max-games cannot be negative.")

        run = ImportRun.objects.create(
            source_name=f"Steam Game Dataset 2025 catalogue: {dataset_zip}",
            parameters={
                "max_games": max_games,
                "scope": "catalogue_metadata_only",
                "player_reviews_imported": False,
            },
        )
        try:
            if not dataset_zip.exists():
                raise CommandError(f"Dataset zip not found: {dataset_zip}")
            run.source_checksum = self.file_checksum(dataset_zip)
            with zipfile.ZipFile(dataset_zip) as archive:
                self.validate_members(archive)
                genres = self.load_lookup(archive, GENRES)
                categories = self.load_lookup(archive, CATEGORIES)
                app_genres = self.load_application_lookup(
                    archive, APPLICATION_GENRES, "genre_id", genres
                )
                app_categories = self.load_application_lookup(
                    archive, APPLICATION_CATEGORIES, "category_id", categories
                )
                rows, skipped = self.load_game_rows(archive)

            valid_rows = len(rows)
            run.rows_read = valid_rows + skipped
            if max_games:
                rows = sorted(
                    rows,
                    key=lambda row: self.safe_int(row.get("recommendations_total")),
                    reverse=True,
                )[:max_games]

            with transaction.atomic():
                accepted = self.upsert_games(rows, app_genres, app_categories)

            run.rows_accepted = accepted
            run.rows_skipped = skipped + max(0, valid_rows - len(rows))
            run.status = "succeeded"
            run.quality_summary = {
                "valid_game_rows": valid_rows,
                "catalogue_records_upserted": accepted,
                "player_review_rows_imported": 0,
                "genre_links": sum(len(values) for values in app_genres.values()),
                "category_links": sum(len(values) for values in app_categories.values()),
            }
        except Exception as exc:
            run.status = "failed"
            run.rows_failed = 1
            run.quality_summary = {"error": str(exc), "player_review_rows_imported": 0}
            raise
        finally:
            run.completed_at = timezone.now()
            run.save()

        self.stdout.write(
            self.style.SUCCESS(
                f"Catalogue import complete: {run.rows_accepted} games updated, "
                f"{run.rows_skipped} rows skipped. No player reviews were imported."
            )
        )

    @staticmethod
    def file_checksum(path):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def validate_members(archive):
        missing = [member for member in REQUIRED_MEMBERS if member not in archive.namelist()]
        if missing:
            raise CommandError(f"Dataset archive is missing: {', '.join(missing)}")

    @staticmethod
    def iter_csv(archive, member):
        with archive.open(member) as raw:
            lines = (line.decode("utf-8-sig", errors="replace") for line in raw)
            yield from csv.DictReader(lines)

    def load_lookup(self, archive, member):
        return {
            self.clean(row.get("id")): self.clean(row.get("name"))
            for row in self.iter_csv(archive, member)
            if self.clean(row.get("id")) and self.clean(row.get("name"))
        }

    def load_application_lookup(self, archive, member, id_column, labels):
        values = defaultdict(list)
        for row in self.iter_csv(archive, member):
            appid = self.clean(row.get("appid"))
            label = labels.get(self.clean(row.get(id_column)))
            if appid and label and label not in values[appid]:
                values[appid].append(label)
        return dict(values)

    def load_game_rows(self, archive):
        rows = []
        skipped = 0
        seen_appids = set()
        for row in self.iter_csv(archive, APPLICATIONS):
            appid = self.clean(row.get("appid"))
            title = self.clean(row.get("name"))
            if (
                not appid
                or not title
                or not appid.isdigit()
                or self.clean(row.get("type")).lower() != "game"
                or appid in seen_appids
            ):
                skipped += 1
                continue
            seen_appids.add(appid)
            rows.append(row)
        return rows, skipped

    def upsert_games(self, rows, app_genres, app_categories):
        for row in rows:
            appid = self.clean(row.get("appid"))
            Game.objects.update_or_create(
                steam_app_id=int(appid),
                defaults={
                    "title": self.clean(row.get("name"))[:255],
                    "app_type": self.clean(row.get("type"))[:32] or "game",
                    "cover_image_url": self.clean(row.get("header_image"))[:500],
                    "developer": self.clean(row.get("developer"))[:255],
                    "genres": app_genres.get(appid, []),
                    "categories": app_categories.get(appid, []),
                    "release_date": self.parse_date(row.get("release_date")),
                    "is_free": self.parse_bool(row.get("is_free")),
                    "supports_windows": self.parse_bool(row.get("mat_supports_windows")),
                    "supports_mac": self.parse_bool(row.get("mat_supports_mac")),
                    "supports_linux": self.parse_bool(row.get("mat_supports_linux")),
                    "price": self.price_from_cents(row.get("mat_final_price")),
                    "average_rating": self.decimal_or_zero(row.get("metacritic_score")),
                    "popularity_score": self.popularity_score(
                        row.get("recommendations_total")
                    ),
                    "recommendations_total": self.safe_int(
                        row.get("recommendations_total")
                    ),
                },
            )
        return len(rows)

    @staticmethod
    def clean(value):
        return "" if value is None else str(value).strip()

    def safe_int(self, value):
        try:
            return max(0, int(float(self.clean(value) or 0)))
        except (TypeError, ValueError, OverflowError):
            return 0

    def decimal_or_zero(self, value):
        try:
            return Decimal(self.clean(value) or "0").quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            return Decimal("0.00")

    def parse_bool(self, value):
        return self.clean(value).lower() in {"true", "1", "yes", "y"}

    def parse_date(self, value):
        text = self.clean(value)
        if not text:
            return None
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
        return parsed if 1970 <= parsed.year <= 2035 else None

    def price_from_cents(self, value):
        return (Decimal(self.safe_int(value)) / Decimal("100")).quantize(Decimal("0.01"))

    def popularity_score(self, value):
        recommendations = self.safe_int(value)
        if not recommendations:
            return Decimal("0.00")
        return Decimal(str(min(100, 10 + recommendations**0.5))).quantize(Decimal("0.01"))
