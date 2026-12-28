"""
Trigram search index management for `content_clip`.

`list_library_content` filters with OR'd `__icontains` lookups, which compile to
`ILIKE '%term%'`. A leading wildcard cannot use a btree index, so every search
(and the COUNT beside it) is a sequential scan over the whole approved catalog.
`pg_trgm` GIN indexes make those same lookups index-backed with no change to any
application query; PostgreSQL bitmap-ORs across them for the OR'd filter.

This lives outside the migration on purpose. The migration that first builds
these indexes runs at container boot and is written so it can never crash the
deploy, which means a failed build is only logged -- and Django still records
the migration as applied, so it would never retry. Keeping the real work here
lets `manage.py ensure_search_indexes` re-run it at any time, idempotently.

NEON / PGBOUNCER
----------------
`DATABASE_URL` is expected to point at Neon's `-pooler` (PgBouncer) endpoint,
which runs in transaction-pooling mode. `CREATE INDEX CONCURRENTLY` is a poor
fit for a transaction pooler: the session can be cut loose mid-build, which
leaves an INVALID index behind. So when a pooled host is detected we open a
direct connection to the unpooled endpoint (Neon's pooled hostname is the
direct one with `-pooler` inserted before the first dot) purely for the DDL,
and close it straight after.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager

logger = logging.getLogger(__name__)

TRIGRAM_FIELDS = ("title", "caption", "scholar_name", "category_label")

# Bounded by default so a slow build can never hang container startup. The
# management command passes 0 (unlimited) because it runs interactively.
DEFAULT_STATEMENT_TIMEOUT_MS = 120_000


def index_name(field: str) -> str:
    return f"clip_{field}_trgm_idx"


def direct_host_for(host: str) -> str | None:
    """Neon pooled host -> direct host, or None when it is not pooled."""
    if "-pooler." in host:
        return host.replace("-pooler.", ".", 1)
    return None


@contextmanager
def _ddl_connection(django_connection):
    """
    Yield `(connection, description)` to run index DDL on, preferring Neon's
    direct endpoint over the pooler. Falls back to the Django connection if a
    direct connection cannot be made, so this never becomes a hard dependency.
    """
    settings_dict = django_connection.settings_dict
    host = (settings_dict.get("HOST") or "").strip()
    direct = direct_host_for(host)

    if direct:
        options = settings_dict.get("OPTIONS") or {}
        try:
            import psycopg

            conn = psycopg.connect(
                host=direct,
                port=settings_dict.get("PORT") or 5432,
                dbname=settings_dict.get("NAME"),
                user=settings_dict.get("USER"),
                password=settings_dict.get("PASSWORD"),
                sslmode=options.get("sslmode", "require"),
                connect_timeout=int(options.get("connect_timeout", 15)),
                autocommit=True,  # CREATE INDEX CONCURRENTLY needs this
            )
        except Exception as exc:  # noqa: BLE001 - fall back, never fail
            logger.warning(
                "Could not reach the direct database endpoint %s (%s); "
                "falling back to the pooled connection for index DDL.",
                direct,
                exc,
            )
        else:
            try:
                yield conn, f"direct endpoint {direct}"
            finally:
                conn.close()
            return

    yield django_connection, f"default endpoint {host or 'local'}"


def _index_state(cursor, name: str) -> tuple[bool, bool]:
    """Return `(exists, is_valid)` for an index."""
    cursor.execute(
        "SELECT i.indisvalid FROM pg_class c "
        "JOIN pg_index i ON i.indexrelid = c.oid "
        "WHERE c.relname = %s;",
        [name],
    )
    row = cursor.fetchone()
    if row is None:
        return False, False
    return True, bool(row[0])


def ensure_trigram_indexes(
    django_connection,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
) -> list[dict]:
    """
    Create the pg_trgm extension and one GIN trigram index per search field.

    Idempotent and safe to re-run. Never raises: every failure is captured in
    the returned report so callers at container boot stay non-fatal.

    Returns one dict per field: {"field", "index", "status", "detail"} where
    status is created | already_present | rebuilt | failed | skipped.
    """
    if django_connection.vendor != "postgresql":
        return [
            {
                "field": field,
                "index": index_name(field),
                "status": "skipped",
                "detail": f"vendor is {django_connection.vendor}, not postgresql",
            }
            for field in TRIGRAM_FIELDS
        ]

    report: list[dict] = []

    try:
        ddl_ctx = _ddl_connection(django_connection)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not open a connection for index DDL: %s", exc)
        return [
            {
                "field": field,
                "index": index_name(field),
                "status": "failed",
                "detail": str(exc),
            }
            for field in TRIGRAM_FIELDS
        ]

    with ddl_ctx as (conn, where):
        logger.info("Ensuring Library trigram indexes via %s.", where)

        # 1. The extension. Without it no trigram index can exist, so if this
        #    is refused there is nothing further to attempt.
        try:
            with conn.cursor() as cursor:
                cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        except Exception as exc:  # noqa: BLE001 - must never break startup
            logger.warning(
                "Skipping Library trigram indexes: could not enable pg_trgm (%s). "
                "Search still works, just without index acceleration.",
                exc,
            )
            return [
                {
                    "field": field,
                    "index": index_name(field),
                    "status": "failed",
                    "detail": f"pg_trgm unavailable: {exc}",
                }
                for field in TRIGRAM_FIELDS
            ]

        # 2. The indexes, each independently non-fatal.
        for field in TRIGRAM_FIELDS:
            name = index_name(field)
            try:
                with conn.cursor() as cursor:
                    # Bound the build so it cannot hang a container start.
                    cursor.execute(
                        f"SET statement_timeout = {int(statement_timeout_ms)};"
                    )

                    exists, valid = _index_state(cursor, name)
                    if exists and valid:
                        report.append(
                            {
                                "field": field,
                                "index": name,
                                "status": "already_present",
                                "detail": "valid index already in place",
                            }
                        )
                        continue

                    rebuilding = False
                    if exists and not valid:
                        # An interrupted CONCURRENTLY build leaves an INVALID
                        # index. `IF NOT EXISTS` would keep it alive forever:
                        # useless for reads, but still costing write overhead.
                        logger.warning(
                            "Dropping invalid index %s before rebuild.", name
                        )
                        cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name};")
                        rebuilding = True

                    cursor.execute(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} "
                        f'ON content_clip USING gin ("{field}" gin_trgm_ops);'
                    )

                    # A CONCURRENTLY build can "succeed" and still be invalid.
                    _, now_valid = _index_state(cursor, name)
                    if not now_valid:
                        report.append(
                            {
                                "field": field,
                                "index": name,
                                "status": "failed",
                                "detail": "build finished but index is INVALID; re-run to rebuild",
                            }
                        )
                        continue

                    report.append(
                        {
                            "field": field,
                            "index": name,
                            "status": "rebuilt" if rebuilding else "created",
                            "detail": f"built via {where}",
                        }
                    )
            except Exception as exc:  # noqa: BLE001 - must never break startup
                logger.warning("Could not build trigram index %s: %s", name, exc)
                report.append(
                    {"field": field, "index": name, "status": "failed", "detail": str(exc)}
                )

    return report


def inspect_trigram_indexes(django_connection) -> list[dict]:
    """Report on each index without building anything."""
    if django_connection.vendor != "postgresql":
        return [
            {
                "field": field,
                "index": index_name(field),
                "status": "skipped",
                "detail": f"vendor is {django_connection.vendor}, not postgresql",
            }
            for field in TRIGRAM_FIELDS
        ]

    report: list[dict] = []
    with django_connection.cursor() as cursor:
        for field in TRIGRAM_FIELDS:
            name = index_name(field)
            try:
                exists, valid = _index_state(cursor, name)
            except Exception as exc:  # noqa: BLE001
                report.append(
                    {"field": field, "index": name, "status": "failed", "detail": str(exc)}
                )
                continue
            if exists and valid:
                status, detail = "already_present", "valid"
            elif exists:
                status, detail = "failed", "present but INVALID; re-run to rebuild"
            else:
                status, detail = "failed", "missing"
            report.append(
                {"field": field, "index": name, "status": status, "detail": detail}
            )
    return report


def drop_trigram_indexes(django_connection) -> None:
    """Reverse of `ensure_trigram_indexes`, for the migration's rollback path."""
    if django_connection.vendor != "postgresql":
        return
    with _ddl_connection(django_connection) as (conn, _where):
        for field in TRIGRAM_FIELDS:
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        f"DROP INDEX CONCURRENTLY IF EXISTS {index_name(field)};"
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not drop trigram index for %s: %s", field, exc)
