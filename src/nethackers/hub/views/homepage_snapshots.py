"""Durable recognition and frontier responses shared by every hub worker."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Any, Literal

from nethackers.hub.envelope import envelope
from nethackers.hub.store import Store
from nethackers.hub.views.baseline import read_baseline
from nethackers.hub.views.elites import read_elites
from nethackers.hub.views.recognition import read_recognition
from nethackers.hub.views.source import VERIFIED, Epoch

logger = logging.getLogger(__name__)
REFRESH_INTERVAL = 30


Snapshot = Literal["recognition", "frontier"]
_TABLES: dict[Snapshot, str] = {
    "recognition": "recognition_snapshots",
    "frontier": "frontier_snapshots",
}


def _frontier(store: Store, tier: str, epoch: Epoch | None) -> dict[str, Any]:
    # Stamp the start of the read. The winners and their floor must be from
    # the very same database snapshot, not two independent HTTP requests.
    result = envelope([], scope="generalist", tier=tier,
                      arena_major=epoch.arena_major if tier == VERIFIED and epoch else None)
    result["rows"] = read_elites(store, scope="generalist", tier=tier, k=1, epoch=epoch)
    result["baseline"] = read_baseline(store, tier=tier, epoch=epoch)
    return result


class HomepageSnapshots:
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

    def get(self, tier: str, kind: Snapshot = "recognition") -> str | None:
        # Do not require the latest revision: the previous complete snapshot
        # remains readable throughout a refresh, but never across epochs.
        row = self.store.conn.execute(
            f"SELECT payload FROM {_TABLES[kind]} WHERE tier=? AND scope=?",
            (tier, self.scopes[tier]),
        ).fetchone()
        return row[0] if row else None

    def _refresh(self, tier: str, kind: Snapshot, *, missing_only: bool) -> None:
        conn = self.store.conn
        table = _TABLES[kind]
        scope = self.scopes[tier]
        # Pin the revision, baseline and episodes to one WAL read snapshot.
        # Release it before publishing: concurrent submissions must not block,
        # and a submission during replay must leave the next pass dirty.
        with conn:
            conn.execute("BEGIN")
            revision, published, previous = conn.execute(
                f"""
                SELECT r.revision, s.revision, s.scope FROM recognition_revisions r
                JOIN {table} s USING(tier) WHERE tier=?
            """,
                (tier,),
            ).fetchone()
            if scope == previous and (missing_only or revision == published):
                return
            if kind == "frontier":
                result = _frontier(self.store, tier, self.epoch)
            else:
                result = read_recognition(self.store, tier=tier, epoch=self.epoch)
        payload = json.dumps(result, separators=(",", ":"), allow_nan=False)
        with conn:
            conn.execute(
                f"""UPDATE {table} SET scope=?, revision=?, payload=?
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
                for kind in _TABLES:
                    try:
                        self._refresh(tier, kind, missing_only=missing_only)
                    except Exception:
                        logger.exception("Could not refresh %s %s", tier, kind)

    def _run(self) -> None:
        while not self.stop.wait(REFRESH_INTERVAL):
            try:
                self.refresh()
            except Exception:
                logger.exception("Could not check homepage revisions")

    def start(self) -> None:
        # Bootstrap once before accepting traffic. A compatible snapshot, even
        # if dirty, makes subsequent worker starts independent of replay time.
        if any(self.get(tier, kind) is None for tier in self.scopes for kind in _TABLES):
            self.refresh(missing_only=True)
        self.stop.clear()
        threading.Thread(target=self._run, name="homepage-snapshots", daemon=True).start()
