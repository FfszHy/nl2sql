"""OpenAI-compatible text embeddings with bounded, order-preserving batches."""

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Sequence

import httpx


DIMENSIONS = 1024


class EmbeddingError(RuntimeError):
    pass


def vector_parameter(vector: Sequence[float] | None) -> str | None:
    """Serialize a bound SQL parameter for PostgreSQL's vector input type."""
    if vector is None:
        return None
    return json.dumps(list(vector), allow_nan=False, separators=(",", ":"))


class TextEmbedder:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        client: httpx.AsyncClient | None = None,
        batch_size: int = 10,
        request_dimensions: bool = False,
        max_retries: int = 3,
        timeout: float = 8.0,
    ):
        if not api_key.strip() or not model.strip():
            raise ValueError("Configure an embedding API key and model")
        if type(batch_size) is not int or not 1 <= batch_size <= 128:
            raise ValueError("Embedding batch size must be between 1 and 128")
        if type(max_retries) is not int or not 0 <= max_retries <= 5 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid embedding request budget")

        try:
            base = httpx.URL(base_url.strip())
        except httpx.InvalidURL:
            raise ValueError("Configure a trusted HTTPS embedding base URL") from None
        if base.scheme != "https" or not base.host or base.username or base.password or base.query or base.fragment:
            raise ValueError("Configure a trusted HTTPS embedding base URL")
        address = str(base).rstrip("/")
        self._url = address if base.path.rstrip("/").endswith("/embeddings") else f"{address}/embeddings"
        self.model = model.strip()
        self.batch_size = batch_size
        self.request_dimensions = request_dimensions
        self._headers = {"Authorization": f"Bearer {api_key.strip()}"}
        self._client = client or httpx.AsyncClient()
        self._owns_client = client is None
        self._max_retries = max_retries
        self._timeout = timeout
        self._open_until = 0.0

    @property
    def fingerprint(self) -> str:
        provenance = json.dumps(
            [self._url, self.model, DIMENSIONS, self.request_dimensions], separators=(",", ":"),
        )
        return hashlib.sha256(provenance.encode()).hexdigest()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def embed_query(self, query: str) -> list[float]:
        return (await self.embed([query]))[0]

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if isinstance(texts, str) or any(not isinstance(value, str) or not value.strip() for value in texts):
            raise ValueError("Provide a sequence of non-empty texts")
        vectors = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            vectors.extend(await self._embed_batch(batch))
        return vectors

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        if time.monotonic() < self._open_until:
            raise EmbeddingError("Embedding provider temporarily unavailable")

        payload = {"model": self.model, "input": batch}
        if self.request_dimensions:
            payload["dimensions"] = DIMENSIONS

        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(
                    self._url, json=payload, headers=self._headers, timeout=self._timeout, follow_redirects=False,
                )
            except httpx.TransportError:
                response = None
            if response is not None and response.is_success:
                return self._ordered_vectors(response, len(batch))
            if response is not None and response.status_code not in {408, 429} and response.status_code < 500:
                raise EmbeddingError(f"Embedding provider returned HTTP {response.status_code}")
            if attempt == self._max_retries:
                self._open_until = time.monotonic() + 15
                break
            delay = 0.25 * 2**attempt
            if response is not None:
                try:
                    delay = max(delay, min(3.0, float(response.headers.get("Retry-After", "0"))))
                except ValueError:
                    pass
            await asyncio.sleep(delay)
        raise EmbeddingError("Embedding provider did not respond within the retry budget")

    def _ordered_vectors(self, response: httpx.Response, batch_count: int) -> list[list[float]]:
        try:
            by_index = {}
            for item in response.json()["data"]:
                index = item["index"]
                values = item["embedding"]
                if (
                    type(index) is not int or not 0 <= index < batch_count or index in by_index
                    or len(values) != DIMENSIONS
                    or any(type(value) not in {float, int} or not math.isfinite(value) for value in values)
                    or not any(values)
                ):
                    raise ValueError
                by_index[index] = [float(value) for value in values]
            return [by_index[index] for index in range(batch_count)]
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            raise EmbeddingError("Embedding provider returned invalid vectors") from None
