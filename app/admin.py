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


class MigrationError(RuntimeError):
    """An initialization error that is safe to show without connection details."""

    def __init__(self, stage: str, step: str, setting: str, *, sqlstate: str | None = None,
                 hint: str | None = None):
        self.stage = stage
        self.step = step
        self.setting = setting
        self.sqlstate = sqlstate
        if hint is None:
            owner_setting = 'EDA_MIGRATION_DSN' if stage == '元数据库' else 'EDA_CHECKPOINT_MIGRATION_DSN'
            if sqlstate == '42501':
                hint = f'请用 {owner_setting} 指定有建表权限和相关对象所有权的迁移账号。'
            elif step == '连接数据库':
                hint = f'请核对 {setting} 的数据库地址、认证和网络。'
            elif step == '001_metadata.sql' and sqlstate in {'0A000', '58P01', '42704', '42883'}:
                hint = '请让 DBA 检查 vector、pg_trgm 扩展是否可用，以及迁移账号的 search_path 是否包含扩展所在 schema。'
            elif stage == '检查点库' and sqlstate == '42P05':
                hint = '请用 EDA_CHECKPOINT_MIGRATION_DSN 指定 PostgreSQL 直连地址。'
            else:
                hint = f'请核对 {setting} 的目标库和对应步骤的执行权限。'
        state = f'，SQLSTATE {sqlstate}' if sqlstate else ''
        super().__init__(f'{stage}初始化失败（{step}，使用 {setting}{state}）。{hint}')


async def migrate(settings: MigrationSettings) -> None:
    metadata_setting = 'EDA_MIGRATION_DSN' if settings.migration_dsn else 'EDA_METADATA_DSN'
    migration_dir = Path(__file__).resolve().parent.parent / "migrations"
    paths = sorted(migration_dir.glob("[0-9][0-9][0-9]_*.sql"))
    if not paths:
        raise MigrationError('元数据库', '读取本地迁移文件', metadata_setting,
                             hint='找不到 migrations/ 下的迁移文件，请使用完整的项目源码。')
    dsn = settings.migration_dsn or settings.metadata_dsn
    step = '连接数据库'
    try:
        async with await psycopg.AsyncConnection.connect(dsn.get_secret_value()) as conn:
            step = '获取迁移锁'
            await conn.execute("SELECT pg_advisory_xact_lock(987216445)")
            step = '准备 public.eda_migrations'
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS public.eda_migrations (
                    name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            for file in paths:
                step = file.name
                sql = file.read_bytes()
                checksum = hashlib.sha256(sql).hexdigest()
                row = await (await conn.execute(
                    "SELECT checksum FROM public.eda_migrations WHERE name = %s", (file.name,),
                )).fetchone()
                if row is not None:
                    if row[0] != checksum:
                        raise MigrationError('元数据库', step, metadata_setting,
                                             hint='已应用的迁移文件校验和不同，请核对部署版本和原始迁移文件。')
                    continue
                await conn.execute(sql.decode())
                await conn.execute("INSERT INTO public.eda_migrations (name, checksum) VALUES (%s, %s)",
                                   (file.name, checksum))
            step = '提交迁移事务'
    except psycopg.Error as error:
        raise MigrationError('元数据库', step, metadata_setting, sqlstate=error.sqlstate) from None
    except (OSError, UnicodeError):
        raise MigrationError('元数据库', step, metadata_setting,
                             hint='请检查本地迁移文件是否可读且使用 UTF-8 编码。') from None

    checkpoint_setting = 'EDA_CHECKPOINT_MIGRATION_DSN' if settings.checkpoint_migration_dsn else 'EDA_CHECKPOINT_DSN'
    checkpoint_dsn = (settings.checkpoint_migration_dsn or settings.checkpoint_dsn).get_secret_value()
    step = '连接数据库'
    try:
        async with await psycopg.AsyncConnection.connect(checkpoint_dsn, prepare_threshold=None) as coordinator:
            while True:
                # Keep the lock query in PostgreSQL's simple protocol. An extended
                # query or a waiting transaction can retain a snapshot and block
                # CREATE INDEX CONCURRENTLY on the separate setup connection.
                step = '获取迁移锁'
                async with coordinator.transaction():
                    cursor = await coordinator.execute("SELECT pg_try_advisory_xact_lock(987216446)")
                    if (await cursor.fetchone())[0]:
                        step = '创建或升级检查点运行表'
                        async with AsyncPostgresSaver.from_conn_string(checkpoint_dsn) as checkpointer:
                            await checkpointer.setup()
                        step = '提交迁移事务'
                        return
                await asyncio.sleep(0.1)
    except psycopg.Error as error:
        raise MigrationError('检查点库', step, checkpoint_setting, sqlstate=error.sqlstate) from None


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
        try:
            asyncio.run(migrate(MigrationSettings()))
        except MigrationError as error:
            parser.exit(1, f"{error}\n")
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
