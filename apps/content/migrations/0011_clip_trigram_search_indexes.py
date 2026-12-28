"""
GIN trigram indexes for Library search.

The work itself lives in `apps.content.search_indexes` so it can be re-run at
any time with `manage.py ensure_search_indexes`. That matters because of how
this migration is deployed:

SAFETY NOTES -- this migration runs at container boot (the Dockerfile CMD is
`manage.py migrate --noinput && ... uvicorn`), so a migration that raises would
stop the app from starting at all. It is therefore written to be impossible to
fail:

* Purely ADDITIVE. It creates an extension and indexes. It never ALTERs a
  column, never DROPs anything a user created, and never touches row data, so
  it cannot lose or rewrite content.
* Every statement is wrapped so that ANY failure is logged and swallowed.
  Barakah then simply keeps today's sequential-scan search behaviour instead of
  taking the deployment down.
* Because failures are swallowed, Django still marks this migration as applied
  and would never retry it. `manage.py ensure_search_indexes` is the retry: it
  is idempotent, reports per-index status, and repairs INVALID leftovers.
* `CREATE INDEX CONCURRENTLY` never takes a write lock, so live traffic keeps
  reading and writing clips while an index builds. On Neon it is routed to the
  direct (unpooled) endpoint, since a transaction pooler can cut the build off
  partway and leave an INVALID index.
* The build is run under a bounded `statement_timeout` so it cannot hang
  container startup.
* No-ops entirely on SQLite, which local development may use.
"""
from django.db import migrations

from apps.content.search_indexes import drop_trigram_indexes, ensure_trigram_indexes


def create_trigram_indexes(apps, schema_editor):
    ensure_trigram_indexes(schema_editor.connection)


def remove_trigram_indexes(apps, schema_editor):
    drop_trigram_indexes(schema_editor.connection)


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    atomic = False

    dependencies = [
        ("content", "0010_clip_hls_manifest_url_clip_thumbnail_url_and_more"),
    ]

    operations = [
        migrations.RunPython(create_trigram_indexes, remove_trigram_indexes),
    ]
