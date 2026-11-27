"""Run the golden corpus against an isolated, disposable local PostgreSQL database."""

import argparse
import asyncio
import json
import os
import sys
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from langsmith import tracing_context
from pydantic import SecretStr, ValidationError

from app.admin import migrate
from app.api.runtime import open_runtime
from app.core.config import Settings
from app.core.model import ChatAttempt
from app.core.state import ToolValidation
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine
from app.main import create_app
from app.retrieval.embedder import TextEmbedder
from evals.golden.cases import CASES
from evals.golden.fixture import seed, verify_seeded_visibility
from evals.golden.local_database import synthetic_database
from evals.golden.provenance import capture_manifest, write_report
from evals.golden.run import Outcome, evaluate, summarize


_ROOT = Path(__file__).resolve().parents[2]
_PROFILE = _ROOT / ".env.enterprise"
_CATALOG = Path(__file__).with_name("catalog.json")
_ISSUER = "https://golden-identity.example.test"
_PLACEHOLDER_DSN = "postgresql://unused@127.0.0.1:5432/unused"
_RATE_LIMIT_STREAK = 3
_CASES_BY_ID = {case.case_id: case for case in CASES}
_CASE_REPORT = "golden-report.json"
_MANIFEST = "run-manifest.json"
_PRIOR_ATTEMPTS = "prior-case-attempts.json"


class ProviderRateLimited(Exception):
    pass


class ResumeError(ValueError):
    pass


@dataclass(frozen=True)
class ResumeArtifacts:
    directory: Path
    manifest: dict

    @classmethod
    def read(cls, directory: Path):
        try:
            manifest = json.loads((directory / _MANIFEST).read_text(encoding="utf-8"))
            ids = manifest["case_ids"]
            concurrency = manifest["concurrency"]
            gate = manifest.get("accuracy_gate")
            threshold = gate["min_accuracy"] if gate is not None else None
            if (not isinstance(ids, list) or not ids or len(ids) != len(set(ids))
                    or any(case_id not in _CASES_BY_ID for case_id in ids)
                    or type(concurrency) is not int or concurrency < 1
                    or (gate is not None and (type(threshold) not in (int, float) or not 0 <= threshold <= 1))):
                raise ValueError
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            raise ResumeError("The prior evaluation manifest is missing or invalid.") from None
        if manifest.get("status") not in ("provider_rate_limited", "incomplete"):
            raise ResumeError("Only an incomplete or provider-rate-limited evaluation can be resumed.")
        return cls(directory, manifest)

    def check_compatible(self, manifest, catalog_bytes):
        for key in ("source_fingerprint", "case_ids", "provider", "embedding", "runtime", "accuracy_gate"):
            if self.manifest.get(key) != manifest.get(key):
                raise ResumeError(f"Prior evaluation differs in {key}.")
        if manifest["concurrency"] > self.manifest["concurrency"]:
            raise ResumeError("Resumed evaluation concurrency can only be reduced.")
        try:
            previous_catalog = (self.directory / "catalog.json").read_bytes()
        except OSError:
            raise ResumeError("The prior catalog snapshot is missing.") from None
        if previous_catalog != catalog_bytes:
            raise ResumeError("Prior evaluation catalog snapshot differs.")

    def outcomes(self):
        try:
            report_path = self.directory / _CASE_REPORT
            prior_path = self.directory / _PRIOR_ATTEMPTS
            saved = json.loads(report_path.read_text(encoding="utf-8"))["cases"] if report_path.exists() else []
            prior = json.loads(prior_path.read_text(encoding="utf-8")) if prior_path.exists() else []
            if not isinstance(saved, list) or not isinstance(prior, list):
                raise ValueError
            selected = set(self.manifest["case_ids"])
            prefilled, seen = {}, set()
            if any(not isinstance(item, dict) or item.get("case_id") not in selected for item in prior):
                raise ValueError
            for item in saved:
                attempt_rows = item.get("chat_attempts")
                attempts = [ChatAttempt(**row) for row in attempt_rows] if attempt_rows is not None else None
                outcome = Outcome(**{**item, "chat_attempts": attempts})
                case = _CASES_BY_ID[outcome.case_id]
                if (outcome.case_id not in selected or outcome.case_id in seen or type(outcome.passed) is not bool
                        or (outcome.pair_id, outcome.category, outcome.language) != (case.pair_id, case.category, case.language)):
                    raise ValueError
                seen.add(outcome.case_id)
                if _terminal_rate_limit(outcome):
                    prior.append(item)
                else:
                    prefilled[outcome.case_id] = outcome
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            raise ResumeError("The prior evaluation case report is invalid.") from None
        return prefilled, prior


def _terminal_rate_limit(outcome: Outcome) -> bool:
    return (not outcome.passed and outcome.error_code == "MODEL_UNAVAILABLE" and bool(outcome.chat_attempts)
            and outcome.chat_attempts[-1].http_status == 429)


def _summarize_cases(cases, outcomes):
    return summarize([outcomes[case.case_id] for case in cases if case.case_id in outcomes])


def model_settings() -> Settings:
    # Read the deployment's model settings, but replace every service identity and database location.
    return Settings(
        _env_file=_PROFILE, metadata_dsn=_PLACEHOLDER_DSN, business_dsn=_PLACEHOLDER_DSN,
        checkpoint_dsn=_PLACEHOLDER_DSN, migration_dsn=_PLACEHOLDER_DSN, checkpoint_migration_dsn=_PLACEHOLDER_DSN,
        executor_role="eda_eval_fixture", oidc_issuer=_ISSUER, oidc_jwks_url=f"{_ISSUER}/jwks",
        oidc_audience="golden-analytics", oidc_algorithm="RS256", oidc_roles_claim="roles", oidc_orgs_claim="allowed_org_ids",
        oidc_client_id=None, oidc_authorization_endpoint=None, oidc_token_endpoint=None,
        data_key=Fernet.generate_key().decode(),
    )


def with_synthetic_database(settings, database):
    dsn = SecretStr(database.dsn)
    return settings.model_copy(update={
        "metadata_dsn": dsn, "business_dsn": dsn, "checkpoint_dsn": dsn,
        "migration_dsn": dsn, "checkpoint_migration_dsn": dsn, "executor_role": database.role,
    })


async def publish_fixture(settings: Settings, catalog: CatalogManifest, *, lexical_only=False) -> None:
    dsn = settings.business_dsn.get_secret_value()
    await migrate(settings)
    await seed(dsn, settings.executor_role)
    metadata = create_metadata_engine(dsn)
    embedder = None
    try:
        if settings.has_embeddings and not lexical_only:
            embedder = TextEmbedder(
                settings.embedding_api_key.get_secret_value(), settings.embedding_base_url, settings.embedding_model,
                batch_size=settings.embedding_batch_size, request_dimensions=settings.embedding_request_dimensions,
            )
        await refresh_catalog(metadata, metadata, catalog, embedder)
    finally:
        if embedder is not None:
            await embedder.aclose()
        await metadata.dispose()


async def evaluate_fixture(settings, cases, concurrency, report_path, *, outcomes, stop_on_rate_limit):
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verification_key = SimpleNamespace(key=signing_key.public_key())
    capacity = asyncio.Semaphore(concurrency)
    consecutive_rate_limits = 0
    paused = False
    case_attempts = ContextVar[list[ChatAttempt]]("golden_case_chat_attempts")
    case_validations = ContextVar[list[ToolValidation]]("golden_case_tool_validation")

    def record_attempt(attempt: ChatAttempt) -> None:
        active = case_attempts.get(None)
        if active is not None:
            active.append(attempt)

    def record_validation(validation: ToolValidation) -> None:
        active = case_validations.get(None)
        if active is not None:
            active.append(validation)

    async with open_runtime(settings, on_chat_attempt=record_attempt, on_tool_validation=record_validation) as runtime:
        runtime.verifier.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: verification_key)
        app = create_app(runtime)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://golden.local") as client:
            async def evaluate_one(case):
                nonlocal consecutive_rate_limits, paused
                async with capacity:
                    if paused or case.case_id in outcomes:
                        return
                    issued = int(time.time())
                    token = jwt.encode({
                        "iss": _ISSUER, "aud": settings.oidc_audience, "sub": "golden-analyst",
                        "roles": ["golden_analyst"], "allowed_org_ids": ["north"],
                        "locale": "zh-CN" if case.language == "zh" else "en-US", "zoneinfo": "Asia/Shanghai",
                        "iat": issued, "exp": issued + max(900, 4 * settings.max_query_seconds),
                    }, signing_key, algorithm="RS256")
                    attempts: list[ChatAttempt] = []
                    validations: list[ToolValidation] = []
                    context = case_attempts.set(attempts)
                    validation_context = case_validations.set(validations)
                    try:
                        outcome = await evaluate(client, token, case)
                    finally:
                        case_validations.reset(validation_context)
                        case_attempts.reset(context)
                    outcome.chat_attempts = attempts
                    outcome.tool_validation = validations
                    outcomes[case.case_id] = outcome
                    if stop_on_rate_limit and _terminal_rate_limit(outcome) and all(item.http_status == 429 for item in attempts):
                        consecutive_rate_limits += 1
                        paused = paused or consecutive_rate_limits >= _RATE_LIMIT_STREAK
                    else:
                        consecutive_rate_limits = 0
                    write_report(report_path, _summarize_cases(cases, outcomes))
                    print(f"{len(outcomes)}/{len(cases)} {case.case_id} {'pass' if outcome.passed else 'fail'}", flush=True)

            async with asyncio.TaskGroup() as tasks:
                for case in cases:
                    tasks.create_task(evaluate_one(case))
    return _summarize_cases(cases, outcomes), paused


async def launch(settings, cases, *, admin_dsn, output, concurrency, min_accuracy: float | None = None,
                 stop_on_rate_limit: bool = False, resume: ResumeArtifacts | None = None, preflight: bool = False):
    if preflight and resume is not None:
        raise ValueError("Preflight requires a new evaluation.")
    manifest_path = output / _MANIFEST
    report_path = output / _CASE_REPORT
    manifest = capture_manifest(settings, cases)
    manifest.update(status="preflight_started" if preflight else "started", concurrency=concurrency, runtime={
        "chat_read_timeout_seconds": settings.chat_read_timeout_seconds,
        "query_deadline_seconds": settings.max_query_seconds,
        "strict_model_results": settings.strict_model_results,
        "pg_cost_limit": settings.pg_cost_limit,
        "pg_large_relation_rows": settings.pg_large_relation_rows,
        "pg_nested_loop_rows": settings.pg_nested_loop_rows,
        "result_ttl_seconds": settings.result_ttl_seconds,
    })
    manifest["embedding"] = {
        "endpoint": settings.embedding_base_url, "model": settings.embedding_model,
        "batch_size": settings.embedding_batch_size, "request_dimensions": settings.embedding_request_dimensions,
    } if settings.has_embeddings else None
    manifest["stop_on_rate_limit"] = stop_on_rate_limit
    if min_accuracy is not None:
        ids = manifest["case_ids"]
        full_corpus = len(ids) == len(CASES) and set(ids) == {case.case_id for case in CASES}
        manifest["accuracy_gate"] = {
            "scope": "full_corpus" if full_corpus else "selection",
            "min_accuracy": min_accuracy,
            "observed_accuracy": None,
            "threshold_met": None,
        }
    catalog_bytes = _CATALOG.read_bytes()
    catalog = CatalogManifest.model_validate_json(catalog_bytes)
    outcomes, prior = {}, []
    if resume is not None:
        resume.check_compatible(manifest, catalog_bytes)
        outcomes, prior = resume.outcomes()
        manifest["resumed_from"] = str(resume.directory.resolve())
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    (output / "catalog.json").write_bytes(catalog_bytes)
    if prior:
        write_report(output / _PRIOR_ATTEMPTS, prior)
    if outcomes:
        write_report(report_path, _summarize_cases(cases, outcomes))
    write_report(manifest_path, manifest)
    try:
        with tracing_context(enabled=False):
            async with synthetic_database(admin_dsn) as database:
                scoped = with_synthetic_database(settings, database)
                if preflight:
                    await publish_fixture(scoped, catalog, lexical_only=True)
                    manifest["preflight"] = {
                        "catalog_mode": "lexical_only",
                        "visible_fixture_rows": await verify_seeded_visibility(database.dsn, database.role),
                    }
                else:
                    await publish_fixture(scoped, catalog)
                    report, paused = await evaluate_fixture(scoped, cases, concurrency, report_path, outcomes=outcomes,
                                                           stop_on_rate_limit=stop_on_rate_limit)
        if capture_manifest(settings, cases)["source_fingerprint"] != manifest["source_fingerprint"]:
            manifest["status"] = "source_changed"
            raise ValueError("The source fingerprint changed during the evaluation.")
        if preflight:
            manifest["status"] = "preflight_ready"
            return None
        if paused:
            manifest["status"] = "provider_rate_limited"
            raise ProviderRateLimited
        if min_accuracy is not None:
            observed = report["overall"]["accuracy"]
            manifest["accuracy_gate"].update(observed_accuracy=observed, threshold_met=observed >= min_accuracy)
        manifest["status"] = "completed"
        return report
    finally:
        if manifest["status"] == "started":
            manifest["status"] = "incomplete"
        elif manifest["status"] == "preflight_started":
            manifest["status"] = "preflight_failed"
        write_report(manifest_path, manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Validate model settings without connecting to any service")
    mode.add_argument("--preflight", action="store_true", help="Validate the local fixture without calling model services")
    mode.add_argument("--run", action="store_true", help="Run the selected synthetic cases with the configured model")
    mode.add_argument("--resume-from", type=Path, metavar="PRIOR_DIR", help="Continue an incomplete evaluation in a new directory")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--full", action="store_true", help="Select the complete corpus")
    selection.add_argument("--case", choices=list(_CASES_BY_ID), action="append", metavar="ID", help="Select a case; repeatable")
    parser.add_argument("--output", type=Path, help="Create a new directory for the evaluation artifacts")
    parser.add_argument("--concurrency", type=int, help="Simultaneous queries (default: 1 or prior run's value)")
    parser.add_argument("--min-accuracy", type=float, help="Optional pass-rate threshold between 0 and 1")
    parser.add_argument("--stop-on-rate-limit", action="store_true", help="Pause after three consecutive initial model calls exhaust HTTP 429 retries")
    args = parser.parse_args()
    try:
        settings = model_settings()
    except ValidationError as error:
        fields = sorted({".".join(map(str, entry["loc"])) or "model configuration" for entry in error.errors(include_input=False)})
        parser.exit(2, f"Check .env.enterprise and its overrides: {', '.join(fields)}.\n")
    if args.check:
        print(json.dumps({"status": "configured", "chat_model": settings.chat_model,
                          "thinking": settings.chat_thinking, "embeddings_configured": settings.has_embeddings}))
        return
    if args.output is None or ((args.run or args.preflight) and not (args.full or args.case)):
        parser.error("Specify --output pointing to a new directory, and --full or --case for --run or --preflight")
    resume = None
    concurrency = args.concurrency if args.concurrency is not None else 1
    min_accuracy = args.min_accuracy
    stop_on_rate_limit = args.stop_on_rate_limit
    ids = list(_CASES_BY_ID) if args.full else list(dict.fromkeys(args.case or []))
    if args.resume_from is not None:
        try:
            resume = ResumeArtifacts.read(args.resume_from)
        except ResumeError as error:
            parser.error(str(error))
        ids = ids or resume.manifest["case_ids"]
        prior_threshold = (resume.manifest.get("accuracy_gate") or {}).get("min_accuracy")
        if min_accuracy is not None and min_accuracy != prior_threshold:
            parser.error("Resumed evaluation must use the previous minimum accuracy.")
        min_accuracy = prior_threshold
        concurrency = args.concurrency if args.concurrency is not None else resume.manifest["concurrency"]
        stop_on_rate_limit = stop_on_rate_limit or resume.manifest.get("stop_on_rate_limit", False)
    if not 1 <= concurrency <= settings.max_concurrent_queries:
        parser.error("--concurrency must be within the configured query concurrency")
    if min_accuracy is not None and not 0 <= min_accuracy <= 1:
        parser.error("--min-accuracy must be between 0 and 1")
    admin_dsn = os.environ.get("EDA_EVAL_PG_ADMIN_DSN")
    if not admin_dsn:
        parser.error("Set EDA_EVAL_PG_ADMIN_DSN to the local PostgreSQL administration connection")
    cases = [_CASES_BY_ID[case_id] for case_id in ids]
    try:
        report = asyncio.run(launch(settings, cases, admin_dsn=admin_dsn, output=args.output,
                                    concurrency=concurrency, min_accuracy=min_accuracy,
                                    stop_on_rate_limit=stop_on_rate_limit, resume=resume, preflight=args.preflight))
    except ResumeError as error:
        parser.error(str(error))
    except ProviderRateLimited:
        parser.exit(75, f"Paused after consecutive HTTP 429 responses. Resume from {args.output} into a new directory.\n")
    except Exception as error:
        # Driver/provider exception text may contain credentials or query content.
        parser.exit(1, f"Synthetic evaluation stopped ({type(error).__name__}). Check the configuration and run-manifest.json.\n")
    if args.preflight:
        print(f"Saved {args.output / _MANIFEST}")
        return
    print(f"Saved {args.output / _CASE_REPORT}")
    if min_accuracy is not None and report["overall"]["accuracy"] < min_accuracy:
        sys.exit(1)


if __name__ == "__main__":
    main()
