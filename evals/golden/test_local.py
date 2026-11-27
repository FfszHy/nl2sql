"""Exercise the local golden entry point without calling any model service."""

import asyncio
import io
import json
import os
import unittest
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import httpx
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.graph import AnalyticsGraph
from app.core.model import ChatAttempt
from evals.golden import local
from evals.golden.cases import CASES
from evals.golden.local_database import _local_connection_uri, synthetic_database
from evals.golden.run import Outcome
from evals.test_runtime import CONTRACT, scripted_call


_ADMIN_DSN = os.getenv("EDA_TEST_POSTGRES_DSN")
_MODEL_URL = "https://golden-model.example.invalid/v1"
_MODEL = "golden-fixture-model"
_MODEL_KEY = "golden-test-key-not-a-credential"
_UNUSED_DSN = "postgresql://unused:unused-test-password@127.0.0.1:5432/unused"
_CASE = next(case for case in CASES if case.case_id == "gross.q1.zh")
_ENGLISH_CASE = next(case for case in CASES if case.case_id == "gross.q1.en")
_TABLE = "eda_gold.orders"
_METRIC = "golden.gross_amount"


class LocalCheckTests(unittest.TestCase):
    def test_tool_telemetry_keeps_only_known_retrieval_modes(self):
        for mode in ("complete", "hybrid", "lexical", "lexical_fallback"):
            with self.subTest(mode=mode):
                info = AnalyticsGraph.tool_validation(1, "inspect_table_schema", {}, {"retrieval_mode": mode})
                self.assertEqual(info["retrieval_mode"], mode)
        for info in (
            AnalyticsGraph.tool_validation(1, "search_assets", {}, {"retrieval_mode": "unrecognized"}),
            AnalyticsGraph.tool_validation(1, "execute_postgresql", {}, {"retrieval_mode": "hybrid"}),
            AnalyticsGraph.tool_validation(1, "search_assets", {}, {"error": {"code": "MODEL_UNAVAILABLE"},
                                                                     "retrieval_mode": "hybrid"}),
        ):
            self.assertNotIn("retrieval_mode", info)

    def test_check_reads_only_the_test_profile_and_never_opens_services(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory) / "fake-profile.env"
            profile.write_text(
                f"EDA_CHAT_BASE_URL={_MODEL_URL}\nEDA_CHAT_MODEL={_MODEL}\nEDA_CHAT_API_KEY={_MODEL_KEY}\n"
                "EDA_CHAT_THINKING=disabled\n", encoding="utf-8",
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with (patch.dict(os.environ, {}, clear=True), patch.object(local, "_PROFILE", profile),
                  patch("sys.argv", ["evals.golden.local", "--check"]),
                  patch.object(local, "launch", side_effect=AssertionError("unexpected evaluation")),
                  patch("asyncpg.connect", side_effect=AssertionError("unexpected database connection")),
                  patch("psycopg.AsyncConnection.connect", side_effect=AssertionError("unexpected database connection")),
                  patch("httpx.AsyncClient", side_effect=AssertionError("unexpected HTTP client")),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                local.main()
        self.assertEqual(json.loads(stdout.getvalue()), {
            "status": "configured", "chat_model": _MODEL, "thinking": "disabled", "embeddings_configured": False,
        })
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn(_MODEL_KEY, stdout.getvalue())

    def test_preflight_errors_leave_a_non_resumable_manifest(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "preflight"
            argv = ["evals.golden.local", "--preflight", "--full", "--output", str(output)]
            env = {
                "EDA_CHAT_BASE_URL": _MODEL_URL, "EDA_CHAT_MODEL": _MODEL,
                "EDA_CHAT_API_KEY": _MODEL_KEY, "EDA_EVAL_PG_ADMIN_DSN": _UNUSED_DSN,
            }
            with (patch.dict(os.environ, env, clear=True), patch.object(local, "_PROFILE", output / ".env"),
                  patch("sys.argv", argv), patch.object(local, "synthetic_database", side_effect=RuntimeError),
                  patch.object(local, "evaluate_fixture", side_effect=AssertionError("unexpected model call")),
                  redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped):
                local.main()
            self.assertEqual(stopped.exception.code, 1)
            manifest = json.loads((output / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "preflight_failed")
            self.assertFalse((output / "golden-report.json").exists())
            with self.assertRaisesRegex(local.ResumeError, "incomplete or provider-rate-limited"):
                local.ResumeArtifacts.read(output)


class LocalAccuracyGateTests(unittest.TestCase):
    def test_cli_records_declared_scope_and_gate_separately_from_run_status(self):
        selection = ["--case", _CASE.case_id, "--case", _ENGLISH_CASE.case_id]
        configurations = (
            (["--full"], "full_corpus", 0.8, 0.75, False, "completed", 1),
            (selection, "selection", 0.5, 0.5, True, "completed", None),
            (selection, "selection", 0.5, None, None, "incomplete", 1),
        )
        for flags, scope, threshold, observed, passed, status, exit_code in configurations:
            with self.subTest(scope=scope, status=status), TemporaryDirectory() as directory:
                output = Path(directory) / "run"
                manifest_path = output / "run-manifest.json"
                declared = {"scope": scope, "min_accuracy": threshold, "observed_accuracy": None, "threshold_met": None}

                @asynccontextmanager
                async def fixture(_admin_dsn):
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    self.assertEqual(manifest["status"], "started")
                    self.assertEqual(manifest["accuracy_gate"], declared)
                    yield SimpleNamespace(dsn=_UNUSED_DSN, role="test_reader")

                async def evaluate(_settings, _cases, _concurrency, _report_path, **_options):
                    if observed is None:
                        raise RuntimeError("synthetic interruption")
                    return {"overall": {"accuracy": observed}}, False

                env = {
                    "EDA_CHAT_BASE_URL": _MODEL_URL, "EDA_CHAT_MODEL": _MODEL,
                    "EDA_CHAT_API_KEY": _MODEL_KEY, "EDA_EVAL_PG_ADMIN_DSN": _UNUSED_DSN,
                }
                argv = ["evals.golden.local", "--run", *flags, "--output", str(output), "--min-accuracy", str(threshold)]
                with (patch.dict(os.environ, env, clear=True), patch.object(local, "_PROFILE", output / "private.env"),
                      patch("sys.argv", argv), patch.object(local, "synthetic_database", fixture),
                      patch.object(local, "publish_fixture"), patch.object(local, "evaluate_fixture", evaluate),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                    if exit_code is None:
                        local.main()
                    else:
                        with self.assertRaises(SystemExit) as raised:
                            local.main()
                        self.assertEqual(raised.exception.code, exit_code)
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest["status"], status)
                self.assertEqual(manifest["accuracy_gate"], {**declared, "observed_accuracy": observed, "threshold_met": passed})


class LocalRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_drains_inflight_and_resume_keeps_attempts_and_prior_results(self):
        settings = Settings(
            _env_file=None, metadata_dsn=_UNUSED_DSN, business_dsn=_UNUSED_DSN, checkpoint_dsn=_UNUSED_DSN,
            oidc_issuer="https://golden-identity.example.test", oidc_jwks_url="https://golden-identity.example.test/jwks",
            oidc_audience="golden-analytics", chat_base_url=_MODEL_URL, chat_model=_MODEL, chat_api_key=_MODEL_KEY,
            data_key=Fernet.generate_key().decode(),
        )
        cases = CASES[:8]
        retained_indexes = (0, 2)
        rate_limited_indexes = (1, 3, 4, 5)
        finished = asyncio.Event()
        launched = []
        record = None
        resumed = False

        @asynccontextmanager
        async def fake_database(_admin_dsn):
            yield SimpleNamespace(dsn=_UNUSED_DSN, role="test_reader")

        @asynccontextmanager
        async def fake_runtime(_settings, *, on_chat_attempt, on_tool_validation):
            nonlocal record
            record = on_chat_attempt
            yield SimpleNamespace(verifier=SimpleNamespace())

        async def evaluate(_client, _token, case):
            index = cases.index(case)
            launched.append(index)
            if not resumed and index == 2:
                await asyncio.wait_for(finished.wait(), timeout=1)
            if not resumed and index == 5:
                finished.set()
            rate_limited = not resumed and index in rate_limited_indexes
            if rate_limited:
                if index == 1:
                    record(ChatAttempt(1, 200, 200, "success"))
                record(ChatAttempt(1, 30, 429, "rate_limited", 250))
                record(ChatAttempt(2, 20, 429, "rate_limited"))
            else:
                record(ChatAttempt(1, 400, 200, "success"))
            return Outcome(case.case_id, case.pair_id, case.language, case.category, not rate_limited,
                           str(UUID(int=index + (100 if resumed else 0))), None, 0,
                           "MODEL_UNAVAILABLE" if rate_limited else None, "synthetic outcome", 500)

        with (TemporaryDirectory() as directory, patch.object(local, "synthetic_database", fake_database),
              patch.object(local, "publish_fixture"), patch.object(local, "open_runtime", fake_runtime),
              patch.object(local, "evaluate", evaluate), redirect_stdout(io.StringIO())):
            first, second = Path(directory) / "first", Path(directory) / "second"
            common = {"admin_dsn": _UNUSED_DSN, "min_accuracy": 0.8, "stop_on_rate_limit": True}
            with self.assertRaises(local.ProviderRateLimited):
                await local.launch(settings, cases, output=first, concurrency=2, **common)
            self.assertEqual(launched, [0, 1, 2, 3, 4, 5])
            first_files = {path.name: path.read_bytes() for path in first.iterdir()}
            manifest = json.loads(first_files["run-manifest.json"])
            self.assertEqual(manifest["status"], "provider_rate_limited")
            self.assertIsNone(manifest["accuracy_gate"]["threshold_met"])
            first_cases = {item["case_id"]: item for item in json.loads(first_files["golden-report.json"])["cases"]}
            self.assertEqual(len(first_cases), 6)
            resume = local.ResumeArtifacts.read(first)

            with self.assertRaisesRegex(local.ResumeError, "provider"):
                await local.launch(settings.model_copy(update={"chat_model": "different"}), cases, output=second,
                                   concurrency=1, resume=resume, **common)
            with self.assertRaisesRegex(local.ResumeError, "reduced"):
                await local.launch(settings, cases, output=second, concurrency=3, resume=resume, **common)
            self.assertFalse(second.exists())

            launched.clear()
            resumed = True
            report = await local.launch(settings, cases, output=second, concurrency=1, resume=resume, **common)
            self.assertEqual(launched, [1, 3, 4, 5, 6, 7])
            self.assertEqual(report["overall"], {"passed": 8, "total": 8, "accuracy": 1.0})
            for index in retained_indexes:
                self.assertEqual(report["cases"][index], first_cases[cases[index].case_id])
            prior = json.loads((second / "prior-case-attempts.json").read_text(encoding="utf-8"))
            self.assertEqual(prior, [first_cases[cases[index].case_id] for index in rate_limited_indexes])
            manifest = json.loads((second / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            self.assertEqual(manifest["concurrency"], 1)
            self.assertTrue(manifest["accuracy_gate"]["threshold_met"])
            self.assertEqual({path.name: path.read_bytes() for path in first.iterdir()}, first_files)


@unittest.skipUnless(_ADMIN_DSN, "requires a disposable PostgreSQL cluster with database and role creation")
class LocalLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_publishes_and_checks_the_full_fixture_without_models(self):
        env = {
            "EDA_CHAT_BASE_URL": _MODEL_URL, "EDA_CHAT_MODEL": _MODEL, "EDA_CHAT_API_KEY": _MODEL_KEY,
            "EDA_EMBEDDING_BASE_URL": "https://golden-embedding.example.invalid/v1",
            "EDA_EMBEDDING_MODEL": "golden-embedding-fixture", "EDA_EMBEDDING_API_KEY": "embedding-test-key",
        }
        with TemporaryDirectory() as directory:
            output = Path(directory) / "preflight"
            with patch.dict(os.environ, env, clear=True), patch.object(local, "_PROFILE", output / ".env"):
                settings = local.model_settings()
            with (patch("httpx.AsyncClient", side_effect=AssertionError("unexpected HTTP client")),
                  patch.object(local, "TextEmbedder", side_effect=AssertionError("unexpected embedder")),
                  patch.object(local, "evaluate_fixture", side_effect=AssertionError("unexpected evaluation"))):
                result = await local.launch(settings, CASES, admin_dsn=_ADMIN_DSN, output=output, concurrency=1,
                                            min_accuracy=0.9, stop_on_rate_limit=True, preflight=True)
            self.assertIsNone(result)
            manifest = json.loads((output / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "preflight_ready")
            self.assertEqual(manifest["case_ids"], [case.case_id for case in CASES])
            self.assertEqual(manifest["embedding"]["model"], settings.embedding_model)
            self.assertEqual(manifest["accuracy_gate"], {
                "scope": "full_corpus", "min_accuracy": 0.9, "observed_accuracy": None, "threshold_met": None,
            })
            self.assertEqual(manifest["preflight"]["catalog_mode"], "lexical_only")
            counts = manifest["preflight"]["visible_fixture_rows"]
            self.assertEqual(set(counts), {"north", "south", "none"})
            self.assertEqual(sum(counts["north"].values()) + sum(counts["south"].values()), 39)
            self.assertEqual(counts["none"], dict.fromkeys(counts["north"], 0))
            self.assertEqual({path.name for path in output.iterdir()}, {"catalog.json", "run-manifest.json"})
            with self.assertRaisesRegex(local.ResumeError, "incomplete or provider-rate-limited"):
                local.ResumeArtifacts.read(output)

    async def test_real_launch_scores_concurrent_bilingual_cases_with_isolated_timing(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(
                _env_file=None, metadata_dsn=_UNUSED_DSN, business_dsn=_UNUSED_DSN, checkpoint_dsn=_UNUSED_DSN,
                oidc_issuer="https://golden-identity.example.test", oidc_jwks_url="https://golden-identity.example.test/jwks",
                oidc_audience="golden-analytics", chat_base_url=_MODEL_URL, chat_model=_MODEL, chat_api_key=_MODEL_KEY,
                data_key=Fernet.generate_key().decode(),
            )
        published = json.loads(Path(__file__).with_name("catalog.json").read_text(encoding="utf-8"))
        version = next(item["version"] for item in published["knowledge"] if item["asset_id"] == _METRIC)
        contract = {**CONTRACT, "metric_ref": {"asset_id": _METRIC, "version": version}, "grain": "quarter total",
                    "numerator": {"expression": f"SUM({_TABLE}.gross_amount)", "output_column": "gross_amount"},
                    "time_anchor": {"table_name": _TABLE, "column_name": "payment_date",
                                    "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"}}
        query = f"""
            SELECT SUM(gross_amount) AS gross_amount FROM {_TABLE}
            WHERE order_status = 'paid'
              AND payment_date >= DATE '2026-01-01' AND payment_date < DATE '2026-04-01'
        """
        turns = [
            scripted_call("search_assets", query="实际支付的原始金额"),
            scripted_call("inspect_table_schema", table_name=_TABLE),
            scripted_call("read_knowledge_doc", asset_ids=[_METRIC]),
            scripted_call("commit_query_contract", **contract),
            scripted_call("execute_postgresql", sql=query),
        ]
        requests = {_CASE.question: [], _ENGLISH_CASE.question: []}

        def completion(request):
            self.assertEqual(str(request.url), f"{_MODEL_URL}/chat/completions")
            self.assertEqual(request.headers["Authorization"], f"Bearer {_MODEL_KEY}")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], _MODEL)
            [question] = [message["content"] for message in payload["messages"] if message["role"] == "user"]
            case_requests = requests[question]
            if question == _CASE.question and not case_requests:
                case_requests.append(payload)
                raise httpx.ReadTimeout("private transport diagnostics", request=request)
            index = len(case_requests) - int(question == _CASE.question)
            self.assertLess(index, len(turns), "Unexpected model call after the SQL response")
            turn = turns[index]
            case_requests.append(payload)
            self.assertIn(turn["name"], [item["function"]["name"] for item in payload["tools"]])
            choice = {"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [{
                "id": turn["id"], "type": "function", "function": {"name": turn["name"], "arguments": turn["arguments"]},
            }]}}
            return httpx.Response(200, json={"choices": [choice]})

        fixtures = []

        @asynccontextmanager
        async def record_fixture(admin_dsn):
            async with synthetic_database(admin_dsn) as fixture:
                fixtures.append(fixture)
                yield fixture

        client_factory = httpx.AsyncClient

        def offline_http_client(*args, **kwargs):
            if not isinstance(kwargs.get("transport"), httpx.ASGITransport):
                self.assertNotIn("transport", kwargs)
                kwargs["transport"] = httpx.MockTransport(completion)
            return client_factory(*args, **kwargs)

        with TemporaryDirectory() as directory:
            output = Path(directory) / "reports"
            stdout, stderr = io.StringIO(), io.StringIO()
            with (patch.object(local, "synthetic_database", record_fixture),
                  patch.object(local, "model_settings", side_effect=AssertionError("unexpected local profile read")),
                  patch("httpx.AsyncClient", side_effect=offline_http_client),
                  patch("jwt.PyJWKClient.fetch_data", side_effect=AssertionError("unexpected JWKS HTTP request")),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                report = await local.launch(settings, [_CASE, _ENGLISH_CASE], admin_dsn=_ADMIN_DSN, output=output, concurrency=2)
            manifest = json.loads((output / "run-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            self.assertNotIn("accuracy_gate", manifest)
            self.assertEqual(manifest["case_ids"], [_CASE.case_id, _ENGLISH_CASE.case_id])
            self.assertEqual(manifest["provider"]["endpoint"], f"{_MODEL_URL}/chat/completions")
            self.assertEqual(len(manifest["source_fingerprint"]), 64)
            self.assertEqual(report, json.loads((output / "golden-report.json").read_text(encoding="utf-8")))
            self.assertEqual(report["overall"], {"passed": 2, "total": 2, "accuracy": 1.0}, report["cases"])
            for case, result in zip((_CASE, _ENGLISH_CASE), report["cases"], strict=True):
                self.assertEqual(result["case_id"], case.case_id)
                self.assertIsNone(result["failure_detail"])
                self.assertEqual(str(UUID(result["trace_id"])), result["trace_id"])
                self.assertEqual(str(UUID(result["result_id"])), result["result_id"])
                attempts = result["chat_attempts"]
                self.assertEqual(len(attempts), len(requests[case.question]))
                self.assertTrue(all(item["elapsed_ms"] >= 0 for item in attempts))
                recorded = [(item["attempt"], item["http_status"], item["outcome"], item["scheduled_retry_ms"])
                            for item in attempts]
                success = (1, 200, "success", None)
                expected = [success] * len(turns)
                if case == _CASE:
                    expected[:1] = [(1, None, "ReadTimeout", 250), (2, 200, "success", None)]
                self.assertEqual(recorded, expected)
                stages = ["discovery", "schema", "schema", "contract", "execution"]
                lookup_modes = {"search_assets": "lexical", "inspect_table_schema": "complete"}
                self.assertEqual(result["observed_stages"], ["start", *stages])
                self.assertEqual(result["tool_validation"], [
                    {"step": step, "tool": turn["name"], "stage": stage, "outcome": "accepted", "reason": None,
                     **({"retrieval_mode": lookup_modes[turn["name"]]} if turn["name"] in lookup_modes else {})}
                    for step, (turn, stage) in enumerate(zip(turns, stages, strict=True), start=1)
                ])
            self.assertEqual(len(fixtures), 1)
            self.assertEqual({path.name for path in output.iterdir()}, {"catalog.json", "golden-report.json", "run-manifest.json"})
            artifacts = stdout.getvalue() + stderr.getvalue()
            artifacts += "".join(path.read_text(encoding="utf-8") for path in output.iterdir())
            for secret in (_MODEL_KEY, _UNUSED_DSN, settings.data_key.get_secret_value(), fixtures[0].dsn,
                           "private transport diagnostics"):
                self.assertNotIn(secret, artifacts)

        [fixture] = fixtures
        connection = await asyncpg.connect(_local_connection_uri(_ADMIN_DSN))
        try:
            self.assertFalse(await connection.fetchval(
                "SELECT EXISTS (SELECT FROM pg_database WHERE datname = $1)", urlsplit(fixture.dsn).path[1:],
            ))
            self.assertFalse(await connection.fetchval("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = $1)", fixture.role))
        finally:
            await connection.close()
