import argparse
import asyncio
import hashlib
import os
from datetime import datetime
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.audit.review import MAX_SAMPLE_SIZE, REVIEW_STATUSES, sample_audit
from app.audit.store import json_text
from app.core.config import MigrationSettings


async def migrate(settings: MigrationSettings) -> None:
    migration_dir = Path(__file__).resolve().parent.parent / "migrations"
    paths = sorted(migration_dir.glob("[0-9][0-9][0-9]_*.sql"))
    if not paths:
        raise RuntimeError("No metadata migrations found")
    dsn = settings.migration_dsn or settings.metadata_dsn
    async with await psycopg.AsyncConnection.connect(dsn.get_secret_value()) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(987216445)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS public.eda_migrations (
                name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        for file in paths:
            sql = file.read_bytes()
            checksum = hashlib.sha256(sql).hexdigest()
            row = await (await conn.execute(
                "SELECT checksum FROM public.eda_migrations WHERE name = %s", (file.name,),
            )).fetchone()
            if row is not None:
                if row[0] != checksum:
                    raise RuntimeError(f"An applied migration was modified: {file.name}")
                continue
            await conn.execute(sql.decode())
            await conn.execute("INSERT INTO public.eda_migrations (name, checksum) VALUES (%s, %s)",
                               (file.name, checksum))

    checkpoint_dsn = (settings.checkpoint_migration_dsn or settings.checkpoint_dsn).get_secret_value()
    async with await psycopg.AsyncConnection.connect(checkpoint_dsn, prepare_threshold=None) as coordinator:
        while True:
            # Keep the lock query in PostgreSQL's simple protocol. An extended
            # query or a waiting transaction can retain a snapshot and block
            # CREATE INDEX CONCURRENTLY on the separate setup connection.
            async with coordinator.transaction():
                cursor = await coordinator.execute("SELECT pg_try_advisory_xact_lock(987216446)")
                if (await cursor.fetchone())[0]:
                    async with AsyncPostgresSaver.from_conn_string(checkpoint_dsn) as checkpointer:
                        await checkpointer.setup()
                    return
            await asyncio.sleep(0.1)


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use an ISO 8601 timestamp with a timezone.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Enterprise Data Agent database administration")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Apply metadata and checkpoint migrations")
    sample = commands.add_parser("audit-sample", help="Read a bounded recent audit sample")
    sample.add_argument("--since", required=True, type=_timestamp, help="Inclusive interval start")
    sample.add_argument("--until", required=True, type=_timestamp, help="Exclusive interval end")
    sample.add_argument("--limit", type=int, default=20, help=f"Sample size from 1 to {MAX_SAMPLE_SIZE}")
    sample.add_argument("--status", choices=REVIEW_STATUSES)
    args = parser.parse_args()
    if args.command == "migrate":
        asyncio.run(migrate(MigrationSettings()))
        return

    dsn = os.environ.get("EDA_AUDIT_REVIEW_DSN")
    if not dsn:
        parser.error("Set EDA_AUDIT_REVIEW_DSN to the dedicated audit reviewer connection.")
    try:
        records = asyncio.run(sample_audit(dsn, args.since, args.until, limit=args.limit, status=args.status))
    except ValueError as error:
        parser.error(str(error))
    except psycopg.Error as error:
        parser.exit(1, f"Audit sample unavailable ({type(error).__name__}). Check the reviewer connection and migration.\n")
    print(json_text({"since": args.since, "until": args.until, "status": args.status,
                     "limit": args.limit, "records": records}))


if __name__ == "__main__":
    main()
