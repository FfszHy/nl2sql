"""Prepare a business catalog and launch the local query workbench."""

import argparse
import asyncio
import os
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx
from asyncpg import PostgresError
from cryptography.fernet import Fernet
from dotenv import set_key
from pydantic import SecretStr, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.admin import MigrationError, migrate
from app.core.config import Settings
from app.core.errors import AgentError
from app.db.catalog_discovery import CatalogInventory, check_execution_access, read_inventory
from app.db.onboarding import (
    CatalogManifest, _catalog_rows, catalog_fingerprint, refresh_catalog,
)
from app.db.pg_pool import canonical_table_name, create_metadata_engine
from app.retrieval.embedder import TextEmbedder
from app.setup_config import FIELD_GUIDES, render_config_template


CONFIG = Path('.env.enterprise')
DEFAULT_CATALOG = Path('catalogs/inventory.json')


class WizardSettings(Settings):
    catalog_business_dsn: SecretStr | None = None


class SetupCancelled(Exception):
    """Configuration entry was cancelled."""


class SetupError(Exception):
    """A setup failure whose message is safe to display."""


def answer(read: Callable[[str], str], prompt: str) -> str:
    try:
        value = read(prompt).strip()
    except EOFError:
        raise SetupCancelled('接入已暂停。准备好后重新执行 ./start。') from None
    if value.lower() in {'q', 'quit', '退出'}:
        raise SetupCancelled('接入已暂停。准备好后重新执行 ./start。')
    return value


def configuration(read, write, path: Path = CONFIG) -> WizardSettings:
    write(f'第一步：配置 {path}。配置通过后才会连接业务库和调用对话模型。')
    if not path.exists():
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as file:
            file.write(render_config_template())
        write(f'已创建 {path}，每个字段的注释都说明了值从哪里取得。')

    while True:
        try:
            settings = WizardSettings(_env_file=path)
        except ValidationError as error:
            problems = [(item['loc'], item['type']) for item in error.errors(include_input=False, include_context=False)]
            missing_key = (('data_key',), 'missing') in problems
            for location, _ in problems:
                if location:
                    field = str(location[0])
                    write(f'  EDA_{field.upper()} — {FIELD_GUIDES.get(field, "检查配置值的格式。")}')
                else:
                    write('  核对网页 SSO 三项、向量服务三项是否成组填写，禁用思考时强度应留空。')
            key_prompt = '，首次部署也可输入「新建密钥」' if missing_key else ''
            choice = answer(read, f'保存配置后按回车重试，输入 h 查看完整字段说明{key_prompt}，或 q 暂停：')
            if choice == 'h':
                write(render_config_template())
            if choice == '新建密钥' and missing_key:
                set_key(path, 'EDA_DATA_KEY', Fernet.generate_key().decode(), quote_mode='never')
                write('已在本地配置中保存新密钥。')
            continue
        try:
            Fernet(settings.data_key.get_secret_value().encode())
        except (ValueError, UnicodeError):
            answer(read, f'{path} 的 EDA_DATA_KEY 不是有效的 Fernet 密钥。修正后按回车重试：')
            continue
        return settings


def normalized_rows(manifest: CatalogManifest, inventory: CatalogInventory):
    return _catalog_rows(manifest, inventory.tables, inventory.columns, inventory.relations)


async def verify_business_permissions(settings: Settings, names: list[str]) -> None:
    try:
        await check_execution_access(settings, names)
    except AgentError as error:
        relation = error.details.get('relation')
        where = f'表 {relation!r} 的' if relation else '业务库的'
        raise SetupError(f'{where}只读访问检查失败（{error.code}）。请让 DBA 核对业务登录、执行角色、'
                         '表的 SELECT、schema 的 USAGE 和行级安全策略。') from error
    except (OSError, PostgresError, ValueError):
        raise SetupError('连不上业务库。请核对 EDA_BUSINESS_DSN 的账号、密码、主机、端口和数据库名。') from None


async def prepare_catalog(settings: WizardSettings, args, write) -> None:
    path = args.catalog or DEFAULT_CATALOG
    if path.suffix.lower() != '.json':
        raise SetupError('--catalog 需要一个 .json 路径，例如 catalogs/inventory.json。')
    try:
        manifest = CatalogManifest.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        raise SetupError(f'找不到目录清单 {path}。请放入已准备好的 JSON，或用 --catalog 指定它的位置。') from None
    except OSError:
        raise SetupError(f'无法读取目录清单 {path}。请检查文件和读取权限。') from None
    except ValidationError:
        raise SetupError(f'{path} 不符合业务目录格式。请检查表、业务域和指标等字段。') from None

    names = [canonical_table_name(table.table_name) for table in manifest.tables]
    write('第二步：检查清单中的业务表和只读角色，初始化元数据与检查点库。')
    await verify_business_permissions(settings, names)
    try:
        await migrate(settings)
    except MigrationError as error:
        raise SetupError(str(error)) from None

    write(f'第三步：核对目录清单 {path} 和业务库。')
    metadata = create_metadata_engine(settings.metadata_dsn.get_secret_value())
    business = create_metadata_engine((settings.catalog_business_dsn or settings.business_dsn).get_secret_value())
    try:
        try:
            inventory = await read_inventory(business, names)
        except ValueError:
            raise SetupError('目录清单中的表与当前业务库不匹配。请核对 EDA_BUSINESS_DSN 和清单中的表名。') from None
        if settings.catalog_business_dsn and settings.catalog_business_dsn != settings.business_dsn:
            execution_business = create_metadata_engine(settings.business_dsn.get_secret_value())
            try:
                execution_inventory = await read_inventory(execution_business, names)
                if inventory.for_model() != execution_inventory.for_model():
                    raise SetupError('目录读取连接与业务执行连接返回了不同的表结构，请检查两个地址。')
            finally:
                await execution_business.dispose()

        try:
            fingerprint = catalog_fingerprint(normalized_rows(manifest, inventory))
        except ValueError as error:
            raise SetupError(f'目录清单 {path} 未通过校验。{error}') from None
        async with metadata.connect() as connection:
            revision = (await connection.execute(text('''
                SELECT generation, catalog_fingerprint, embedding_fingerprint
                FROM public.meta_catalog_revision WHERE singleton
            '''))).mappings().one()

        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.chat_read_timeout_seconds, connect=5.0)) as client:
            embedder = TextEmbedder(
                settings.embedding_api_key.get_secret_value(), settings.embedding_base_url, settings.embedding_model,
                client=client, batch_size=settings.embedding_batch_size,
                request_dimensions=settings.embedding_request_dimensions,
            ) if settings.has_embeddings else None
            embedding = embedder.fingerprint if embedder else None
            if (revision['catalog_fingerprint'], revision['embedding_fingerprint']) == (fingerprint, embedding):
                write('已发布目录与本次核验一致。')
                return
            if revision['generation']:
                write('正在发布完整目录，元数据库中的上一版目录会被替换。')
            writer = metadata
            writer_setting = 'EDA_METADATA_DSN'
            if settings.migration_dsn:
                writer = create_metadata_engine(settings.migration_dsn.get_secret_value())
                writer_setting = 'EDA_MIGRATION_DSN'
            try:
                counts = await refresh_catalog(
                    writer, business, manifest, embedder,
                    expected_generation=revision['generation'], expected_fingerprint=fingerprint,
                )
            except DBAPIError as error:
                state = getattr(error.orig, 'sqlstate', None)
                if state == '42501':
                    raise SetupError(f'目录发布权限不足（SQLSTATE 42501，使用 {writer_setting}）。'
                                     '请用 EDA_MIGRATION_DSN 配置有目录写权限的同库账号。') from None
                raise
            finally:
                if writer is not metadata:
                    await writer.dispose()
            write(f'目录发布成功：{counts["meta_tables"]} 张表，{counts["meta_knowledge_assets"]} 条知识。')
    finally:
        await metadata.dispose()
        await business.dispose()


def prepare_frontend(write) -> None:
    web = Path('web')
    lock = web / 'package-lock.json'
    installed = web / 'node_modules' / '.package-lock.json'
    needs_install = not installed.is_file() or installed.stat().st_mtime < lock.stat().st_mtime
    if needs_install:
        write('正在安装前端依赖。')
        subprocess.run(['npm', '--prefix', 'web', 'ci'], check=True)
    built = web / 'dist' / 'index.html'
    sources = [lock, web / 'index.html', web / 'vite.config.js', *(web / 'src').rglob('*')]
    if needs_install or not built.is_file() or any(
        file.is_file() and file.stat().st_mtime > built.stat().st_mtime for file in sources
    ):
        write('正在构建问数页面。')
        subprocess.run(['npm', '--prefix', 'web', 'run', 'build'], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', type=Path, help='目录 JSON 的路径，默认 catalogs/inventory.json')
    parser.add_argument('--config-help', action='store_true', help='查看 .env.enterprise 每个字段的填写说明')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8000, choices=range(1, 65_536), metavar='PORT')
    args = parser.parse_args()
    if args.config_help:
        print(render_config_template(), end='')
        return 0
    try:
        settings = configuration(input, print)
        asyncio.run(prepare_catalog(settings, args, print))
        print('第四步：准备并启动问数页面。')
        prepare_frontend(print)
    except (SetupCancelled, KeyboardInterrupt):
        print('\n已暂停。完成准备后可重新运行 ./start。')
        return 130
    except SetupError as error:
        print(f'接入未完成：{error}')
        return 1
    except AgentError as error:
        print(f'接入未完成（{error.code}）。若是数据库权限问题，请核对 EDA_BUSINESS_DSN、执行角色、SELECT 和 RLS；'
              '若是索引问题，请核对向量服务配置与额度。')
        return 1
    except subprocess.CalledProcessError as error:
        print(f'前端准备失败：{shlex.join(error.cmd)}。根据上方 npm 提示修正后重跑 ./start。')
        return 1
    except (OSError, ValueError, RuntimeError):
        print('接入未完成。请核对业务库表结构、目录文件权限，以及元数据库是否在发布前被其他进程更新。')
        return 1
    except Exception:
        print('接入失败。请核对三个数据库的连接、数据库账号权限及项目依赖。')
        return 1

    import uvicorn

    print(f'问数地址：http://{args.host}:{args.port}。请用已授权的企业账户登录或载入 OIDC 访问令牌。')
    uvicorn.run('app.main:create_app', factory=True, host=args.host, port=args.port, access_log=False)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
