"""LangChain pieces for retrieval by meaning: Voyage embeddings and the Atlas
vector store. Imported only when semantic retrieval is on (it loads LangChain).

VoyageEmbeddings is a LangChain `Embeddings` that calls the Voyage embeddings
endpoint directly with httpx. The official integration downloads a
HuggingFace tokenizer to size its batches; here batches are sized against the
shared Redis budget instead, which is what actually keeps every process under
the provider's per-minute limits (3 requests and 10K tokens on the free trial).
"""

import base64
import hashlib
import logging
import struct

import httpx
from langchain_core.embeddings import Embeddings
from langchain_mongodb import MongoDBAtlasVectorSearch

from backend.app.core import config
from backend.app.database import mongo
from backend.app.database.init_db import PASSAGE_INDEX
from backend.app.database.redis_store import key, r
from backend.app.utils.errors import ProviderBusyError
from backend.app.utils.rate_limit import acquire_budget, settle_budget

_CHARS_PER_TOKEN = 3.5  # conservative for English; settled to the real count after each call
_QUERY_CACHE_SECONDS = 3600
# The provider's minute and ours don't line up exactly (measured: a request
# 60 s after the first of three got a 429), so our window is a little longer.
_WINDOW_SECONDS = 65
_http = httpx.Client(timeout=30)

# "No relevant docs were retrieved" just means nothing scored above the threshold.
logging.getLogger("langchain_core.vectorstores.base").setLevel(logging.ERROR)


class EmbeddingError(RuntimeError):
    """The embeddings provider failed (not a capacity limit); worth retrying later."""


class EmbeddingRejected(EmbeddingError):
    """The provider refused this input (e.g. too long); retrying won't help."""


def _estimate(texts: list[str]) -> int:
    return int(sum(len(t) for t in texts) / _CHARS_PER_TOKEN) + len(texts)


class VoyageEmbeddings(Embeddings):
    """Documents are background work: they leave one request and some tokens
    of each minute's budget free, so a question never waits behind indexing."""

    def __init__(self, *, query_wait_seconds: float = 3.0, document_wait_seconds: float = 120.0):
        self.query_wait_seconds = query_wait_seconds
        self.document_wait_seconds = document_wait_seconds

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        rpm = max(config.EMBEDDING_REQUESTS_PER_MINUTE - 1, 1)
        tpm = int(config.EMBEDDING_TOKENS_PER_MINUTE * 0.8)
        out: list[list[float]] = []
        batch: list[str] = []
        for text in texts:
            if batch and _estimate(batch + [text]) > tpm:
                out += self._call(batch, "document", rpm, tpm, self.document_wait_seconds)
                batch = []
            batch.append(text)
        if batch:
            out += self._call(batch, "document", rpm, tpm, self.document_wait_seconds)
        return out

    def embed_query(self, text: str) -> list[float]:
        cache_key = key("qe", hashlib.sha256(f"{_version()}\0{text}".encode()).hexdigest())
        cached = r().get(cache_key)
        if cached is not None:
            raw = base64.b64decode(cached)
            return list(struct.unpack(f"{len(raw) // 4}f", raw))
        vector = self._call(
            [text],
            "query",
            config.EMBEDDING_REQUESTS_PER_MINUTE,
            config.EMBEDDING_TOKENS_PER_MINUTE,
            self.query_wait_seconds,
        )[0]
        packed = base64.b64encode(struct.pack(f"{len(vector)}f", *vector)).decode()
        r().set(cache_key, packed, ex=_QUERY_CACHE_SECONDS)
        return vector

    def _call(self, texts: list[str], input_type: str, rpm: int, tpm: int, wait: float) -> list[list[float]]:
        estimate = _estimate(texts)
        request = acquire_budget("embed:requests", 1, limit=rpm, window_seconds=_WINDOW_SECONDS, max_wait_seconds=wait)
        try:
            tokens = acquire_budget(
                "embed:tokens", estimate, limit=tpm, window_seconds=_WINDOW_SECONDS, max_wait_seconds=wait
            )
        except ProviderBusyError:
            settle_budget(request, 0)  # the request was never sent
            raise
        used = estimate
        try:
            response = _http.post(
                f"{config.VOYAGE_BASE_URL}/embeddings",
                headers={"Authorization": f"Bearer {config.VOYAGE_API_KEY}"},
                json={
                    "input": texts,
                    "model": config.EMBEDDING_MODEL,
                    "input_type": input_type,
                    "output_dimension": config.EMBEDDING_DIMENSIONS,
                },
            )
            if response.status_code == 429:
                retry = float(response.headers.get("retry-after") or 60)
                raise ProviderBusyError("Embeddings provider is at its rate limit.", retry_after=retry)
            if response.status_code in (400, 413, 422):
                raise EmbeddingRejected(f"Embeddings request rejected ({response.status_code}): {response.text[:200]}")
            if response.status_code >= 400:  # bad key, provider error: not this input's fault
                raise EmbeddingError(f"Embeddings request failed ({response.status_code}): {response.text[:200]}")
            body = response.json()
            used = int(body.get("usage", {}).get("total_tokens") or estimate)
            return [d["embedding"] for d in sorted(body["data"], key=lambda d: d["index"])]
        except httpx.HTTPError as exc:
            raise EmbeddingError(f"Embeddings request failed: {exc}") from exc
        finally:
            settle_budget(tokens, used)


def _version() -> str:
    return f"{config.EMBEDDING_MODEL}:{config.EMBEDDING_DIMENSIONS}"


def embeddings() -> Embeddings:
    return VoyageEmbeddings()


def store() -> MongoDBAtlasVectorSearch:
    return MongoDBAtlasVectorSearch(
        collection=mongo.passages(),
        embedding=embeddings(),
        index_name=PASSAGE_INDEX,
        text_key="text",
        embedding_key="embedding",
        relevance_score_fn="cosine",
        auto_create_index=False,
    )
