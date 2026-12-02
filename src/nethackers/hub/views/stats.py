"""Headline counters for the website sidebar: pure aggregate reads."""

from __future__ import annotations

from typing import Any

from nethackers.hub.store import Store
from nethackers.hub.views.source import Epoch
from nethackers.hub.views.verified import count_verified_programs

_REGISTRATION_SQL = "SELECT COUNT(*), COUNT(DISTINCT owner), MAX(registered_at) FROM solutions"
_COUNT_ASCENSIONS_SQL = "SELECT COUNT(*) FROM atoms WHERE ascended = 1"
_COUNT_IDENTITIES_SQL = "SELECT COUNT(DISTINCT identity) FROM atoms"
_BEST_PROGRESSION_SQL = "SELECT MAX(progression) FROM atoms"


def read_registration_counts(store: Store) -> dict[str, Any]:
    programs, hackers, last_registered = store.conn.execute(_REGISTRATION_SQL).fetchone()
    return {"programs": int(programs), "hackers": int(hackers),
            "last_registered_at": last_registered}


def count_ascensions(store: Store) -> int:
    return int(store.conn.execute(_COUNT_ASCENSIONS_SQL).fetchone()[0])


def read_stats(store: Store, *, epoch: Epoch | None = None) -> dict[str, Any]:
    """The sidebar counters. ``epoch`` is the hub's current verified scope, or
    None on a hub with no verifier configured -- in which case
    ``verified_programs`` is OMITTED rather than reported as 0, since "nothing
    to read it through" is not "none verified" (the sidebar drops the row)."""
    out = read_registration_counts(store)
    ascensions = count_ascensions(store)
    identities = store.conn.execute(_COUNT_IDENTITIES_SQL).fetchone()[0]
    best = store.conn.execute(_BEST_PROGRESSION_SQL).fetchone()[0]
    out.update(ascensions=ascensions, identities_touched=int(identities),
               best=float(best) if best is not None else 0.0)
    if epoch is not None:
        out["verified_programs"] = count_verified_programs(
            store, secret_fingerprint=epoch.secret_fingerprint,
            arena_major=epoch.arena_major, seeds=epoch.seeds,
        )
    return out
