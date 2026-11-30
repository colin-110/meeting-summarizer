"""MongoDB client and collections.

One MongoClient per URI for the whole process: it is thread-safe and keeps its
own connection pool, so every request and worker thread shares it.
"""

import threading

from pymongo import MongoClient
from pymongo.database import Database

from backend.app.core import config

_clients: dict[str, MongoClient] = {}
_lock = threading.Lock()


def client() -> MongoClient:
    uri = config.MONGODB_URI
    with _lock:
        if uri not in _clients:
            _clients[uri] = MongoClient(
                uri,
                tz_aware=True,
                serverSelectionTimeoutMS=5000,
                appname="meeting-summarizer",
            )
        return _clients[uri]


def db() -> Database:
    return client()[config.MONGODB_DB]


def meetings():
    return db()["meetings"]


def segments():
    """One document per transcript line, for search and Q&A retrieval."""
    return db()["segments"]


def recording_chunks():
    return db()["recording_chunks"]


def passages():
    """Transcript passages with their embeddings, for Q&A retrieval by meaning."""
    return db()["passages"]


def ping() -> bool:
    try:
        client().admin.command("ping")
        return True
    except Exception:
        return False
