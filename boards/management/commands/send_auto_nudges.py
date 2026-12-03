"""Management command for sending scheduled Discord auto-nudges via cron."""

from django.core.management.base import BaseCommand

from boards.services.nudges import run_auto_nudges


class Command(BaseCommand):
    help = "Send Discord auto-reminders for stagnant cards on boards with auto_nudge_enabled."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Calculate stagnant cards without sending webhooks or updating counters.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        summary = run_auto_nudges(dry_run=dry_run)
        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Checked {summary['boards_checked']} board(s): "
                f"notified {summary['boards_notified']}, "
                f"cards nudged {summary['cards_nudged']}, "
                f"failed {summary['failed_boards']}."
            )
        )
