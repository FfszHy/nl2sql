"""Cross-language L0/L1 acceptance on real PostgreSQL with known vector geometry.

EDA_TEST_POSTGRES_DSN must identify an isolated test cluster. The fixture uses
manually classified vectors and does not measure the paid embedding model.
"""

import json
import os
import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import asyncpg
from sqlalchemy.engine import make_url

from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine, qualified_table_name
from app.retrieval.embedder import DIMENSIONS
from app.tools.discovery import Catalog


_TEST_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
_ALL_ROLES = ["analyst", "curator"]
_COMPETING_QUERY = "发票回款进度"
_PUBLISHED_METRIC = "metric.settlement_activity"
_PUBLISHED_INTENT = "certified settlement activity"
_LEXICAL_DISTRACTOR_DESCRIPTIONS = (
    "分支系统导入日志", "异步任务历史", "审批通知归档", "邮件发送记录",
    "迁移差异快照", "测试样本配置", "附件目录", "报表权限申请",
    "页面操作轨迹", "接口调用历史", "队列堆积告警", "定时任务配置",
    "文件校验记录", "导入失败明细", "导出格式版本", "对账工单模板",
)


@dataclass(frozen=True)
class Topic:
    direction: str
    relation: str
    table_summary: str
    doc_title: str
    query: str

    @property
    def schema(self):
        return "bench_en" if self.direction == "zh_to_en" else "bench_zh"

    @property
    def table_name(self):
        return qualified_table_name(self.schema, self.relation)


_TOPICS = [
    Topic("zh_to_en", "receivables", "Outstanding receivables and disputed customer invoices",
          "Receivables recovery playbook", "还有多少尚未收回的应收款"),
    Topic("zh_to_en", "employer_contributions", "Employer retirement contribution settlement",
          "Retirement plan remit policy", "公司缴纳的职工养老保险金额"),
    Topic("zh_to_en", "warehouse_breakage", "Damaged stock movements and warehouse breakage",
          "Warehouse breakage definition", "库房损坏报废的商品明细"),
    Topic("zh_to_en", "media_spend", "Paid media spend and attributed acquisitions",
          "Paid media spend reporting", "投放广告渠道的获客成本"),
    Topic("zh_to_en", "delayed_dispatch", "Fulfillment dispatch delay risk",
          "Dispatch delay measurement", "分拣完尚未发货的包裹"),
    Topic("en_to_zh", "供应商库存", "供应商存货周转和安全库存",
          "按供应商定义库存警戒线", "Supplier inventory safety thresholds"),
    Topic("en_to_zh", "会员续费", "会员服务续费及自动续订",
          "自动续订的计费说明", "Member subscription renewal billing"),
    Topic("en_to_zh", "设备校准", "生产设备校准历史与计量检定",
          "计量检测和校准规范", "Equipment calibration records"),
    Topic("en_to_zh", "报销结算", "员工垫付款报销结算",
          "报销支付状态口径", "Reimbursement disbursement status"),
    Topic("en_to_zh", "合同预提", "合同履约预提和权责确认",
          "预提成本确认准则", "Contract accrual recognition"),
]


def _asset_id(index):
    return f"method.{index}"


class KnownTopicEmbeddings:
    """Place each candidate on its declared topic axis and unrelated items on separate axes."""

    model = "acceptance-deterministic"
    fingerprint = "ac" * 32

    @staticmethod
    def _basis(index, *, offset=0.0):
        values = [0.0] * DIMENSIONS
        values[index] = 1.0
        values[-1] = offset
        return values

    async def embed(self, documents):
        vectors = []
        for document in documents:
            active_topic = next(
                (index for index, topic in enumerate(_TOPICS, 1)
                 if topic.table_name in document or topic.doc_title in document),
                0,
            )
            # The held-out query is closest to the restricted table, then to the
            # visible table, and then to its document. Lexical distractors are orthogonal.
            offset = 0.0
            if document.startswith("bench_hidden.restricted "):
                offset = 0.1
            elif document.startswith(f"{_TOPICS[0].table_name} "):
                offset = 0.08
            vectors.append(self._basis(active_topic, offset=offset))
        return vectors

    async def embed_query(self, text):
        if text == _COMPETING_QUERY:
            return self._basis(1, offset=0.1)
        if text == "archived maintenance events":
            return self._basis(0)
        active_topic = next(
            (index for index, topic in enumerate(_TOPICS, 1) if topic.query == text),
            len(_TOPICS) + 1,
        )
        return self._basis(active_topic)


def _manifest():
    domains = {
        "bench_en": ("英文数据资产", "English Data Assets", _ALL_ROLES),
        "bench_zh": ("中文数据资产", "Chinese Data Assets", _ALL_ROLES),
        "bench_aux": ("历史数据资产", "Archived Data Assets", _ALL_ROLES),
        "bench_hidden": ("受限资料", "Restricted Data Assets", ["curator"]),
    }
    table_rows = []
    docs = []
    for index, topic in enumerate(_TOPICS, 1):
        table_rows.append({
            "table_name": topic.table_name, "domain_id": topic.schema, "summary": topic.table_summary,
            "grain": "记录粒度" if topic.direction == "en_to_zh" else "one event per record",
            "acl_roles": _ALL_ROLES, "columns": {"id": {"security_level": "PUBLIC"}},
        })
        docs.append({
            "asset_id": _asset_id(index), "asset_type": "DOC", "title": topic.doc_title,
            "summary": topic.table_summary, "content": topic.table_summary,
            "anchor_tables": [topic.table_name], "acl_roles": _ALL_ROLES,
        })
    for index in range(990):
        summary = "Archived maintenance events"
        if index < len(_LEXICAL_DISTRACTOR_DESCRIPTIONS):
            summary = f"{_COMPETING_QUERY}：{_LEXICAL_DISTRACTOR_DESCRIPTIONS[index]}"
        table_rows.append({
            "table_name": f"bench_aux.item_{index:04d}", "domain_id": "bench_aux",
            "summary": summary, "grain": "one archived event", "acl_roles": _ALL_ROLES,
        })
    table_rows.append({
        "table_name": "bench_hidden.restricted", "domain_id": "bench_hidden",
        "summary": _TOPICS[0].table_name, "grain": "one private row", "acl_roles": ["curator"],
    })
    docs.append({
        "asset_id": "method.hidden", "asset_type": "DOC", "title": _TOPICS[0].doc_title,
        "content": "Restricted duplicate", "anchor_tables": ["bench_hidden.restricted"],
        "acl_roles": _ALL_ROLES,
    })
    docs.append({
        "asset_id": _PUBLISHED_METRIC, "asset_type": "METRIC", "version": "1.0",
        "title": "Settlement activity count", "content": "Number of settlement activity records",
        "intent_aliases": [_PUBLISHED_INTENT],
        "calculation": {"calculation_type": "count", "numerator": f"COUNT({_TOPICS[0].table_name}.id)"},
        "anchor_tables": [_TOPICS[0].table_name], "acl_roles": _ALL_ROLES,
    })
    clusters = [{
        "cluster_id": domain, "domain_id": domain, "cluster_name": names[1],
        "description": names[1], "acl_roles": names[2],
        "core_tables": [topic.table_name for topic in _TOPICS if topic.schema == domain],
    } for domain, names in domains.items() if domain in {"bench_en", "bench_zh"}]
    return CatalogManifest.model_validate({
        "domains": [{
            "domain_id": domain, "domain_name_zh": names[0], "domain_name_en": names[1],
            "description": names[1], "acl_roles": names[2],
        } for domain, names in domains.items()],
        "tables": table_rows, "clusters": clusters, "knowledge": docs,
    })


@unittest.skipUnless(_TEST_DSN, "set EDA_TEST_POSTGRES_DSN to a disposable PostgreSQL test cluster")
class RetrievalAcceptance(unittest.IsolatedAsyncioTestCase):
    async def test_bilingual_default_l0_l1_candidate_counts_and_directional_recall(self):
        admin = await asyncpg.connect(_TEST_DSN)
        self.addAsyncCleanup(admin.close)
        dbname = f"eda_retrieval_{uuid.uuid4().hex}"
        await admin.execute(f'CREATE DATABASE "{dbname}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{dbname}" WITH (FORCE)')
        dsn = make_url(_TEST_DSN).set(database=dbname).render_as_string(hide_password=False)

        manifest = _manifest()
        source = await asyncpg.connect(dsn)
        try:
            for migration in sorted(_MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
                await source.execute(migration.read_text())
            for schema in ("bench_en", "bench_zh", "bench_aux", "bench_hidden"):
                await source.execute(f"CREATE SCHEMA {schema}")
            # All table identifiers come from the fixed synthetic manifest.
            await source.execute("".join(f"CREATE TABLE {entry.table_name} (id bigint);" for entry in manifest.tables))
        finally:
            await source.close()

        engine = create_metadata_engine(dsn)
        self.addAsyncCleanup(engine.dispose)
        fixture = KnownTopicEmbeddings()
        published = await refresh_catalog(engine, engine, manifest, fixture)
        identity = SimpleNamespace(roles=["analyst"], locale="zh-CN")
        catalog = Catalog(engine, fixture)
        lexical_only = Catalog(engine, None)
        self.assertEqual(published["meta_tables"], 1001)

        initial = await catalog.list_domains_and_clusters(identity)
        self.assertEqual({domain["domain_id"] for domain in initial["domains"]}, {"bench_en", "bench_zh", "bench_aux"})
        cluster_sizes = {}
        for schema in ("bench_en", "bench_zh"):
            listed = await catalog.list_domains_and_clusters(identity, schema)
            core = listed["clusters"][0]["core_tables"]
            expected = {topic.table_name for topic in _TOPICS if topic.schema == schema}
            self.assertEqual(set(core), expected)
            cluster_sizes[schema] = len(core)

        totals = {
            direction: {"queries": 0, "table_hits": 0, "document_hits": 0, "table_candidates": []}
            for direction in ("zh_to_en", "en_to_zh")
        }
        for index, topic in enumerate(_TOPICS, 1):
            with self.subTest(query=topic.query):
                result = await catalog.search_assets(identity, topic.query)
                lexical = await lexical_only.search_assets(identity, topic.query)
                assets = {item["asset_id"] for item in result["assets"]}
                tables = {item["asset_id"] for item in result["assets"] if item["kind"] == "TABLE"}
                anchors = {table for item in result["assets"] for table in item["anchor_tables"]}
                self.assertEqual(result["retrieval_mode"], "hybrid")
                self.assertFalse({"method.hidden", "bench_hidden.restricted"} & assets)
                self.assertTrue(all("columns" not in item and "content" not in item for item in result["assets"]))
                self.assertFalse({topic.table_name, _asset_id(index)} & {
                    item["asset_id"] for item in lexical["assets"]
                })
                direction = totals[topic.direction]
                direction["queries"] += 1
                direction["table_hits"] += int(topic.table_name in tables)
                direction["document_hits"] += int(_asset_id(index) in assets)
                direction["table_candidates"].append(len(tables | anchors))

        print("Retrieval acceptance", json.dumps({"L0": cluster_sizes, "L1": totals}, ensure_ascii=False))
        for direction in totals.values():
            self.assertEqual(direction["table_hits"], direction["queries"])
            self.assertEqual(direction["document_hits"], direction["queries"])
            self.assertLess(max(direction["table_candidates"]), 10)

        scoped = await catalog.search_assets(identity, _TOPICS[0].query, scope="metrics_and_docs", limit=1)
        self.assertEqual([asset["asset_id"] for asset in scoped["assets"]], [_asset_id(1)])
        lexical_match = await catalog.search_assets(identity, _TOPICS[0].doc_title, scope="metrics_and_docs", limit=1)
        self.assertEqual([asset["asset_id"] for asset in lexical_match["assets"]], [_asset_id(1)])
        broad = await catalog.search_assets(identity, "archived maintenance events", scope="tables", limit=14)
        self.assertEqual(len(broad["assets"]), 14)
        unrelated = await catalog.search_assets(identity, "quasar polarization ephemeris")
        self.assertEqual(unrelated["assets"], [])

        with self.subTest(query=_COMPETING_QUERY):
            await self._assert_semantic_target_survives_lexical_competition(catalog, lexical_only, identity)

    async def _assert_semantic_target_survives_lexical_competition(self, catalog, lexical_only, analyst):
        target = _TOPICS[0].table_name
        restricted_table = "bench_hidden.restricted"
        scope = {"scope": "tables", "original_question": _COMPETING_QUERY}
        lexical = await lexical_only.search_assets(analyst, _COMPETING_QUERY, limit=20, **scope)
        self.assertEqual(lexical["retrieval_mode"], "lexical")
        self.assertCountEqual([asset["asset_id"] for asset in lexical["assets"]], [
            f"bench_aux.item_{index:04d}" for index in range(len(_LEXICAL_DISTRACTOR_DESCRIPTIONS))
        ])

        stale = KnownTopicEmbeddings()
        stale.fingerprint = "bd" * 32
        fallback = await Catalog(catalog.pool, stale).search_assets(analyst, _COMPETING_QUERY, limit=20, **scope)
        self.assertEqual(fallback, {**lexical, "retrieval_mode": "lexical_fallback"})

        first_only = await catalog.search_assets(analyst, _COMPETING_QUERY, limit=1, **scope)
        self.assertEqual(first_only, {"retrieval_mode": "hybrid", "assets": lexical["assets"][:1]})

        bounded = await catalog.search_assets(analyst, _COMPETING_QUERY, limit=8, **scope)
        default = await catalog.search_assets(analyst, _COMPETING_QUERY, original_question=_COMPETING_QUERY)
        for limit, result in ((8, bounded), (12, default)):
            with self.subTest(limit=limit):
                self.assertEqual(result["retrieval_mode"], "hybrid")
                assets = result["assets"]
                self.assertEqual(len(assets), limit)
                self.assertNotIn(restricted_table, {asset["asset_id"] for asset in assets})
                self.assertEqual(assets[:-1], lexical["assets"][:limit - 1])
                self.assertEqual(assets[-1]["asset_id"], target)
                self.assertAlmostEqual(assets[-1]["score"], 0.8 / 61)

        curator = SimpleNamespace(roles=["curator"], locale="zh-CN")
        authorized = await catalog.search_assets(curator, _COMPETING_QUERY, limit=8, **scope)
        self.assertEqual(authorized["assets"][-1]["asset_id"], restricted_table)

        lexical_winner = lexical["assets"][0]["asset_id"]
        for limit, expected in (
            (2, [_PUBLISHED_METRIC, lexical_winner]),
            (3, [_PUBLISHED_METRIC, lexical_winner, target]),
        ):
            with self.subTest(limit=limit, original_question=_PUBLISHED_INTENT):
                result = await catalog.search_assets(
                    analyst, _COMPETING_QUERY, limit=limit, original_question=_PUBLISHED_INTENT,
                )
                self.assertEqual([asset["asset_id"] for asset in result["assets"]], expected)
                self.assertIs(result["assets"][0]["matches_original_question"], True)
