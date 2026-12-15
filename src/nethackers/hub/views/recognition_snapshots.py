"""One durable recognition response per tier, shared by every hub worker."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import threading
from pathlib import Path

from nethackers.hub.store import Store
from nethackers.hub.views.recognition import read_recognition
from nethackers.hub.views.source import VERIFIED, Epoch

logger = logging.getLogger(__name__)
REFRESH_INTERVAL = 30


class RecognitionSnapshots:
    def __init__(self, store: Store, epoch: Epoch | None):
        self.store = store
        self.epoch = epoch
        # Bump the format key if the ledger rules or response schema change.
        self.scopes = {}
        if epoch is not None:
            scope = (epoch.secret_fingerprint, epoch.arena_major, sorted(epoch.seeds))
            self.scopes[VERIFIED] = "v1:" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        self.scopes["self-reported"] = "v1"
        self.stop = threading.Event()

    def get(self, tier: str) -> str | None:
        # Do not require the latest revision: the previous complete snapshot
        # remains readable throughout a refresh, but never across epochs.
        row = self.store.conn.execute(
            "SELECT payload FROM recognition_snapshots WHERE tier=? AND scope=?",
            (tier, self.scopes[tier]),
        ).fetchone()
        return row[0] if row else None

    def _refresh(self, tier: str, *, missing_only: bool) -> None:
        conn = self.store.conn
        scope = self.scopes[tier]
        # Pin the revision, baseline and episodes to one WAL read snapshot.
        # Release it before publishing: concurrent submissions must not block,
        # and a submission during replay must leave the next pass dirty.
        with conn:
            conn.execute("BEGIN")
            revision, published, previous = conn.execute(
                """
                SELECT r.revision, s.revision, s.scope FROM recognition_revisions r
                JOIN recognition_snapshots s USING(tier) WHERE tier=?
            """,
                (tier,),
            ).fetchone()
            if scope == previous and (missing_only or revision == published):
                return
            result = read_recognition(self.store, tier=tier, epoch=self.epoch)
        payload = json.dumps(result, separators=(",", ":"), allow_nan=False)
        with conn:
            conn.execute(
                """UPDATE recognition_snapshots SET scope=?, revision=?, payload=?
                            WHERE tier=? AND revision <= ?""",
                (scope, revision, payload, tier, revision),
            )

    def refresh(self, *, missing_only: bool = False) -> None:
        # A separate advisory lock, NOT a SQLite write transaction. The OS
        # releases it if the owner dies. Only cold startup waits for a peer.
        db = self.store.conn.execute("PRAGMA database_list").fetchone()[2]
        with Path(db + ".recognition.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if missing_only else fcntl.LOCK_NB))
            except BlockingIOError:
                return
            for tier in self.scopes:
                try:
                    self._refresh(tier, missing_only=missing_only)
                except Exception:
                    logger.exception("Could not refresh %s recognition", tier)

    def _run(self) -> None:
        while not self.stop.wait(REFRESH_INTERVAL):
            try:
                self.refresh()
            except Exception:
                logger.exception("Could not check recognition revisions")

    def start(self) -> None:
        # Bootstrap once before accepting traffic. A compatible snapshot, even
        # if dirty, makes subsequent worker starts independent of replay time.
        if any(self.get(tier) is None for tier in self.scopes):
            self.refresh(missing_only=True)
        self.stop.clear()
        threading.Thread(target=self._run, name="recognition", daemon=True).start()
