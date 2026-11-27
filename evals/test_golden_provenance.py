import hashlib
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from evals.golden.provenance import capture_manifest, write_report


class GoldenProvenanceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = SimpleNamespace(
            chat_base_url="https://MODEL.example.test:443/v1/", chat_model="fixture-chat",
            chat_thinking="enabled", chat_reasoning_effort="high", chat_max_tokens=None, chat_temperature=0,
            embedding_model="fixture-vector", chat_api_key="synthetic-credential",
        )
        self.cases = [SimpleNamespace(case_id="first"), SimpleNamespace(case_id="second")]
        self.sources = {
            "app/core/model.py": b"model = 1\n",
            "evals/golden/cases.py": b"cases = []\n",
            "evals/golden/catalog.json": b"{}\n",
            "migrations/001_setup.sql": b"SELECT 1;\n",
            "pyproject.toml": b"[project]\n",
        }
        fixtures = {
            **self.sources, ".env.enterprise": b"synthetic-credential",
            "evals/golden/out/current.json": b"synthetic-output",
            "evals/golden/test_fixture.py": b"synthetic-test-content",
            "app/.private/credentials.py": b"synthetic-credential",
        }
        for name, value in fixtures.items():
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(value)

    def test_manifest_captures_requested_inputs_and_source_changes(self):
        with patch("evals.golden.provenance._ROOT", self.root):
            first = capture_manifest(self.settings, self.cases)
            (self.root / "evals/golden/out/current.json").write_text("new synthetic output")
            (self.root / "evals/golden/test_fixture.py").write_text("new synthetic test")
            second = capture_manifest(self.settings, self.cases)
            (self.root / "app/core/model.py").write_text("model = 2\n")
            changed = capture_manifest(self.settings, self.cases)

        self.assertEqual(datetime.fromisoformat(first["captured_at"]).tzinfo, timezone.utc)
        self.assertEqual(first["case_ids"], ["first", "second"])
        self.assertEqual(first["embedding_model"], "fixture-vector")
        self.assertEqual(first["provider"], {
            "endpoint": "https://model.example.test/v1/chat/completions", "model": "fixture-chat",
            "thinking": "enabled", "reasoning_effort": "high", "max_tokens": None, "temperature": 0,
        })
        self.assertEqual(first["source_files"], {
            name: hashlib.sha256(body).hexdigest() for name, body in self.sources.items()
        })
        self.assertEqual(first["source_fingerprint"], second["source_fingerprint"])
        self.assertNotEqual(first["source_fingerprint"], changed["source_fingerprint"])
        self.assertNotIn("synthetic-credential", json.dumps(first))

    def test_manifest_rejects_untrusted_endpoint_components(self):
        for url in (
            "https://fixture:synthetic-credential@model.example.test/v1",
            "https://model.example.test/v1?key=synthetic-credential",
            "https://model.example.test/v1#synthetic-credential",
            "https://model.example.test:synthetic-credential/v1",
        ):
            with self.subTest(url=url), patch("evals.golden.provenance._ROOT", self.root):
                self.settings.chat_base_url = url
                with self.assertRaises(ValueError) as invalid:
                    capture_manifest(self.settings, self.cases)
                self.assertNotIn("synthetic-credential", str(invalid.exception))

    def test_atomic_report_keeps_old_file_when_replacement_fails(self):
        report = self.root / "runs" / "report.json"
        write_report(report, {"status": "进行中"})
        old = report.read_bytes()
        with patch("evals.golden.provenance.os.replace", side_effect=OSError("replace interrupted")):
            with self.assertRaises(OSError):
                write_report(report, {"status": "完成"})
        self.assertEqual(report.read_bytes(), old)
        self.assertEqual(list(report.parent.iterdir()), [report])
        write_report(report, {"status": "完成"})
        self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {"status": "完成"})
