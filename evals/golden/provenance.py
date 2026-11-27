"""Capture the inputs that identify a golden evaluation run."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from app.core.config import Settings
    from evals.golden.cases import Case


_ROOT = Path(__file__).resolve().parents[2]


def _endpoint(base_url: str) -> str:
    try:
        url = urlsplit(base_url)
        hostname, port = url.hostname, url.port
        if (url.scheme != "https" or not hostname or url.username is not None or url.password is not None
                or "?" in base_url or "#" in base_url):
            raise ValueError
    except ValueError:
        raise ValueError("Evaluation requires a credential-free HTTPS model endpoint.") from None
    hostname = f"[{hostname}]" if ":" in hostname else hostname
    host = f"{hostname}:{port}" if port not in (None, 443) else hostname
    return urlunsplit((url.scheme, host, url.path.rstrip("/") + "/chat/completions", "", ""))


def _source_hashes() -> dict[str, str]:
    paths = [_ROOT / "pyproject.toml", _ROOT / "evals/golden/catalog.json"]
    for directory, pattern in (("app", "*.py"), ("evals/golden", "*.py"), ("migrations", "*.sql")):
        paths.extend((_ROOT / directory).rglob(pattern))
    hashes = {}
    for path in sorted(paths):
        relative = path.relative_to(_ROOT)
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        if relative.parts[:2] == ("evals", "golden") and path.name.startswith("test_"):
            continue
        if any(parent.is_symlink() for parent in (path, *path.parents) if parent != _ROOT and parent.is_relative_to(_ROOT)):
            raise ValueError("Evaluation source files must reside directly within the checkout.")
        hashes[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def capture_manifest(settings: Settings, cases: Iterable[Case]) -> dict:
    """Record configured model and case identifiers with the current source hashes."""
    started_at = datetime.now(timezone.utc).isoformat()
    source_files = _source_hashes()
    fingerprint_input = json.dumps(source_files, sort_keys=True, separators=(",", ":"))
    return {
        "captured_at": started_at,
        "provider": {
            "endpoint": _endpoint(settings.chat_base_url),
            "model": settings.chat_model,
            "thinking": settings.chat_thinking,
            "reasoning_effort": settings.chat_reasoning_effort,
            "max_tokens": settings.chat_max_tokens,
            "temperature": settings.chat_temperature,
        },
        "embedding_model": settings.embedding_model,
        "case_ids": [case.case_id for case in cases],
        "source_files": source_files,
        "source_fingerprint": hashlib.sha256(fingerprint_input.encode("utf-8")).hexdigest(),
    }


def write_report(path: str | Path, value: Any) -> None:
    """Atomically replace a JSON report with its complete new contents."""
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                prefix=f".{destination.name}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
