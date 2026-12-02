"""Fast sidebar reads and shared, lazily refreshed SQLite aggregates."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from nethackers.hub.objectives import IDENTITIES
from nethackers.hub.store import Store
from nethackers.hub.views.source import Epoch
from nethackers.hub.views.stats import count_ascensions, read_registration_counts
from nethackers.hub.views.verified import count_verified_programs

logger = logging.getLogger(__name__)
REFRESH_INTERVAL = 5.0  # coalesce writes without putting a scan on each page hit
_LEASE_SECONDS = 60.0   # allow another worker to recover if a process dies


@dataclass(frozen=True)
class CounterSource:
    metric: str
    scope: str
    count: Callable[[Store], int]

    def _state(self, store: Store) -> tuple[int, int | None, str | None, int | None, float, float]:
        revision, cached, scope, value, refreshed_at, lease = store.conn.execute(
            """SELECT revision, cached_revision, scope, value, refreshed_at, lease_until
               FROM sidebar_counters WHERE metric = ?""", (self.metric,),
        ).fetchone()
        return revision, cached, scope, value, refreshed_at, lease

    def status(self, store: Store, now: float) -> tuple[int | None, bool, bool]:
        revision, cached, scope, value, refreshed_at, lease = self._state(store)
        available = value if scope == self.scope else None
        pending = available is None or cached != revision
        due = pending and lease <= now and (
            available is None or refreshed_at + REFRESH_INTERVAL <= now
        )
        return available, pending, due

    def refresh(self, store: Store) -> None:
        conn = store.conn
        now = time.time()
        lease = now + _LEASE_SECONDS
        try:
            # Claim under a short write transaction. The scan itself only
            # holds a read snapshot in WAL mode.
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not self.status(store, now)[2]:
                    return
                conn.execute("UPDATE sidebar_counters SET lease_until = ? WHERE metric = ?",
                             (lease, self.metric))
            with conn:
                conn.execute("BEGIN")
                revision = self._state(store)[0]
                value = self.count(store)
            with conn:
                conn.execute(
                    """UPDATE sidebar_counters
                       SET scope = ?, value = ?, cached_revision = ?, refreshed_at = ?,
                           lease_until = 0
                       WHERE metric = ? AND lease_until = ?""",
                    (self.scope, value, revision, time.time(), self.metric, lease),
                )
        except Exception:
            logger.exception("Could not refresh sidebar counter %s", self.metric)
            # An acquired lease expires, also backing off on persistent failures.


def read_counters(
    store: Store, *, epoch: Epoch | None,
) -> tuple[dict[str, Any], list[CounterSource]]:
    out = read_registration_counts(store)
    sources = {}
    if epoch is not None:
        scope = hashlib.sha256(json.dumps((
            epoch.secret_fingerprint, epoch.arena_major, sorted(epoch.seeds), sorted(IDENTITIES),
        )).encode()).hexdigest()
        sources["verified_programs"] = CounterSource("verified", scope, partial(
            count_verified_programs, secret_fingerprint=epoch.secret_fingerprint,
            arena_major=epoch.arena_major, seeds=epoch.seeds,
        ))
    sources["ascensions"] = CounterSource("ascensions", "public", count_ascensions)

    refresh = []
    now = time.time()
    for field, source in sources.items():
        value, pending, due = source.status(store, now)
        if value is not None:
            out[field] = value
        elif field == "verified_programs":
            out["verified_pending"] = True
        if pending:
            out["summary_pending"] = True
        if due:
            refresh.append(source)
    return out, refresh
