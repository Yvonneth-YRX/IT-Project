"""Run the bounded external refresh and verify analytical invariants."""

from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    """Provide one scheduler-safe entry point for routine data maintenance."""

    help = "Refresh bounded Steam review evidence, then run the data-quality audit."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=250)
        parser.add_argument("--stale-hours", type=int, default=24)
        parser.add_argument("--delay-ms", type=int, default=250)
        parser.add_argument("--skip-audit", action="store_true")

    def handle(self, *args, **options):
        call_command(
            "sync_steam_reviews",
            limit=options["limit"],
            stale_hours=options["stale_hours"],
            delay_ms=options["delay_ms"],
        )
        if not options["skip_audit"]:
            call_command("audit_analysis_quality")
        self.stdout.write(self.style.SUCCESS("Operational refresh completed."))
