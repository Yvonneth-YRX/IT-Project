"""Synchronise current Steam review aggregates into the local evidence cache."""

import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Q
from django.utils import timezone

from analytics.models import Game, ImportRun
from analytics.steam_reviews import (
    SteamReviewFetchError,
    fetch_review_aggregate,
    review_summary_is_fresh,
    store_review_aggregate,
)


class Command(BaseCommand):
    """Refresh a bounded set of games while recording provenance and failures."""

    help = "Fetch current aggregate recommendations from Steam's official review endpoint."

    def add_arguments(self, parser):
        parser.add_argument("--appid", action="append", type=int, help="Steam App ID; repeat as needed.")
        parser.add_argument("--limit", type=int, default=100, help="Maximum games per run; default 100.")
        parser.add_argument("--all", action="store_true", help="Process every matching catalogue game.")
        parser.add_argument("--stale-hours", type=int, default=24, help="Skip fresher cached summaries.")
        parser.add_argument("--delay-ms", type=int, default=250, help="Delay between requests.")
        parser.add_argument(
            "--purchase-type",
            choices=["all", "steam"],
            default="all",
            help="Review purchase scope stored with the evidence.",
        )
        parser.add_argument(
            "--include-offtopic",
            action="store_true",
            help="Include activity Steam normally filters as off-topic.",
        )
        parser.add_argument("--force", action="store_true", help="Refresh even when the cache is fresh.")
        parser.add_argument("--fail-fast", action="store_true", help="Stop after the first failed request.")

    def handle(self, *args, **options):
        if options["limit"] < 1 or options["delay_ms"] < 0 or options["stale_hours"] < 0:
            raise CommandError("limit must be positive; delay and stale-hours cannot be negative.")

        games = (
            Game.objects.filter(steam_app_id__isnull=False)
            .select_related("steam_review_summary")
            .order_by(
                F("steam_review_summary__fetched_at").asc(nulls_first=True),
                "steam_app_id",
            )
        )
        if options["appid"]:
            games = games.filter(steam_app_id__in=options["appid"])
        elif not options["force"]:
            games = games.filter(
                Q(steam_review_summary__isnull=True)
                | Q(
                    steam_review_summary__fetched_at__lt=timezone.now()
                    - timedelta(hours=options["stale_hours"])
                )
            )
        if not options["all"]:
            games = games[: options["limit"]]
        games = list(games)
        if not games:
            self.stdout.write(self.style.SUCCESS("No Steam review summaries need refreshing."))
            return

        run = ImportRun.objects.create(
            source_name="Steam official user review endpoint",
            parameters={
                "appids": options["appid"] or [],
                "limit": None if options["all"] else options["limit"],
                "purchase_type": options["purchase_type"],
                "exclude_offtopic_activity": not options["include_offtopic"],
            },
            rows_read=len(games),
        )
        accepted = failed = skipped = 0
        errors = []
        try:
            for index, game in enumerate(games, start=1):
                if not options["force"] and review_summary_is_fresh(game, options["stale_hours"]):
                    skipped += 1
                    continue
                try:
                    aggregate = fetch_review_aggregate(
                        game.steam_app_id,
                        purchase_type=options["purchase_type"],
                        exclude_offtopic_activity=not options["include_offtopic"],
                    )
                    store_review_aggregate(
                        game,
                        aggregate,
                        purchase_type=options["purchase_type"],
                        exclude_offtopic_activity=not options["include_offtopic"],
                    )
                    accepted += 1
                    self.stdout.write(
                        f"[{index}/{len(games)}] App {game.steam_app_id}: "
                        f"{aggregate.positive_percentage if aggregate.positive_percentage is not None else 'N/A'}% "
                        f"from {aggregate.total_reviews} reviews"
                    )
                except SteamReviewFetchError as exc:
                    failed += 1
                    errors.append({"appid": game.steam_app_id, "error": str(exc)})
                    self.stderr.write(f"[{index}/{len(games)}] {game.steam_app_id}: {exc}")
                    if options["fail_fast"]:
                        raise
                if index < len(games) and options["delay_ms"]:
                    time.sleep(options["delay_ms"] / 1000)
        except Exception:
            run.status = "failed"
            raise
        finally:
            run.rows_accepted = accepted
            run.rows_skipped = skipped
            run.rows_failed = failed
            run.quality_summary = {
                "successful_rate": round(accepted / len(games), 4) if games else 0,
                "errors": errors[:50],
            }
            run.completed_at = timezone.now()
            if run.status != "failed":
                run.status = "succeeded" if accepted or skipped else "failed"
            run.save()

        self.stdout.write(
            self.style.SUCCESS(
                f"Steam review sync complete: {accepted} updated, {skipped} fresh, {failed} failed."
            )
        )
