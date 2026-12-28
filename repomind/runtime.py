"""Per-process resource lifetime. Always authorize before looking up a cached snapshot."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from repomind.access import AccessGate
from repomind.errors import Problem
from repomind.ingest.github import GitHub
from repomind.ingest.service import github_for_task
from repomind.jobs import Task
from repomind.search.corpus import Corpus, CorpusCache
from repomind.search.encoders import Encoder, QwenReranker, Reranker, make_encoder
from repomind.search.retrieval import Retriever
from repomind.store.blobs import Storage, storage
from repomind.store.db import Database
from repomind.store.schema import Repository, Snapshot

log = logging.getLogger(__name__)


class Runtime:
    def __init__(
        self,
        db: Database,
        *,
        store: Storage | None = None,
        github: Callable[[], GitHub] | None = None,
    ):
        self.db = db
        self.settings = db.settings
        self.store = store or storage(self.settings)
        self.github = github
        self.gate = AccessGate(db, github)
        self.cache = CorpusCache(db, self.store)
        self.encoder: Encoder | None = None
        self.reranker: Reranker | None = None
        try:
            self.encoder = make_encoder(self.settings)
        except Exception:
            log.warning("search.encoder_unavailable")
        if self.settings.reranker_dir:
            try:
                self.reranker = QwenReranker(self.settings.reranker_dir)
            except Exception:
                log.warning("search.reranker_unavailable")
                self.reranker = _OfflineReranker()

    def authorize(self, owner: str, snapshot_id: str) -> tuple[Snapshot, Repository]:
        try:
            return self.gate.open(owner, snapshot_id)
        except Problem:
            self.cache.evict(snapshot_id)
            raise

    def corpus(self, owner: str, snapshot_id: str) -> Corpus:
        return self.cache.load(*self.authorize(owner, snapshot_id))

    def search(self, owner: str, snapshot_id: str) -> Retriever:
        return Retriever(self.corpus(owner, snapshot_id), self.encoder, self.reranker)

    def github_for(self, task: Task) -> GitHub:
        return self.github() if self.github else github_for_task(self.settings, task)


class _OfflineReranker:
    def scores(self, query: str, documents: Sequence[str]) -> list[float]:
        raise RuntimeError("Unavailable")
