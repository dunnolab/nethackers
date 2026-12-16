"""Single-identity acceleration must not change full-grid aggregation plans (#141)."""

import sqlite3

import pytest

from nethackers.hub.objectives import CATALOG, IDENTITIES
from nethackers.hub.store import Store
from nethackers.hub.verify import verify_candidates
from nethackers.hub.views.boards import board_page
from nethackers.hub.views.elites import read_elites
from nethackers.hub.views.source import Epoch
from nethackers.hub.views.verified import count_verified_programs


def _plans(conn, queries):
    return [row[3] for query in queries
            for row in conn.execute("EXPLAIN QUERY PLAN " + query)]


@pytest.mark.parametrize("tier,table", [("verified", "verified_atoms"), ("self-reported", "atoms")])
def test_only_identity_boards_use_board_index(tmp_path, tier, table):
    store = Store(tmp_path / "hub.db")
    store.init_schema()
    conn = store.conn
    # Simulate the rolled-back build: a plain image rollback leaves its DDL behind.
    conn.execute(f"DROP INDEX idx_{table}_board")
    conn.execute(f"CREATE INDEX idx_{table}_identity ON {table}(identity)")
    store.init_schema()
    indexes = {r[1] for r in conn.execute(f"PRAGMA index_list({table})")}
    assert f"idx_{table}_identity" not in indexes

    epoch = Epoch("test", 2, tuple(range(15)))
    queries = []
    conn.set_trace_callback(queries.append)
    board_page(store, CATALOG[next(iter(IDENTITIES))], tier=tier, epoch=epoch, limit=50)
    conn.set_trace_callback(None)
    assert any(f"idx_{table}_board" in line for line in _plans(conn, queries))

    queries.clear()
    conn.set_trace_callback(queries.append)
    read_elites(store, scope="generalist", tier=tier, epoch=epoch)
    if tier == "verified":
        params = dict(secret_fingerprint="test", arena_major=2, seeds=epoch.seeds)
        count_verified_programs(store, **params)
        verify_candidates(store, **params, limit=8)
    conn.set_trace_callback(None)
    # The v0.37.16 plan sorted every episode, overflowing the hub's 64 MiB /tmp.
    plans = _plans(conn, queries)
    assert plans and not any("_board" in line or "TEMP B-TREE FOR GROUP BY" in line
                             for line in plans), plans


def test_startup_wait_is_scoped_even_if_schema_setup_fails(tmp_path, monkeypatch):
    store = Store(tmp_path / "hub.db")
    conn = store.conn
    conn.execute("PRAGMA busy_timeout = 1234")
    store.init_schema()
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234

    def fail():
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] > 5000
        raise sqlite3.OperationalError("test failure")

    monkeypatch.setattr(store, "_init_schema", fail)
    with pytest.raises(sqlite3.OperationalError, match="test failure"):
        store.init_schema()
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
