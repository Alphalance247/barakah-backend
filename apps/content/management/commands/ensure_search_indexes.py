"""
Build (or repair) the pg_trgm GIN indexes that accelerate Library search.

Migration 0011 builds these at container boot, but it is deliberately written
so that nothing it does can crash the deploy -- which also means a failed build
is only logged, while Django still records the migration as applied and would
never retry. This command is that retry, and the way to verify the indexes
really exist in production.

    python manage.py ensure_search_indexes --check   # report only
    python manage.py ensure_search_indexes           # build / repair
"""
from django.core.management.base import BaseCommand
from django.db import connection

from apps.content.search_indexes import (
    ensure_trigram_indexes,
    inspect_trigram_indexes,
)

OK_STATUSES = {"created", "rebuilt", "already_present", "skipped"}


class Command(BaseCommand):
    help = "Create or repair the pg_trgm trigram indexes used by Library search."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check",
            action="store_true",
            help="Only report the current state; build nothing.",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            default=0,
            help=(
                "statement_timeout in milliseconds for each index build. "
                "0 (the default here) means no limit, which is appropriate for "
                "an interactive run; the boot-time migration uses a bounded value."
            ),
        )

    def handle(self, *args, **options):
        if options["check"]:
            report = inspect_trigram_indexes(connection)
            verb = "Checked"
        else:
            report = ensure_trigram_indexes(
                connection, statement_timeout_ms=options["timeout"]
            )
            verb = "Ensured"

        width = max((len(row["index"]) for row in report), default=10)
        failures = 0
        for row in report:
            status = row["status"]
            line = f"  {row['index']:<{width}}  {status:<15} {row['detail']}"
            if status in OK_STATUSES:
                self.stdout.write(self.style.SUCCESS(line))
            else:
                failures += 1
                self.stdout.write(self.style.ERROR(line))

        self.stdout.write("")
        summary = f"{verb} {len(report)} trigram index(es); {failures} need attention."
        if failures:
            self.stdout.write(self.style.WARNING(summary))
            self.stdout.write(
                "Library search still works without these, just without index "
                "acceleration. Re-run this command to retry."
            )
        else:
            self.stdout.write(self.style.SUCCESS(summary))
