"""Tests for ``nethackers.hub.views.stats``: headline counters for the
website sidebar -- straight aggregate reads over the ``solutions`` and
``atoms`` tables (program/hacker counts, ascensions, identities touched,
best progression)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from nethackers.contracts.models import Atom
from nethackers.hub.objectives import IDENTITIES
from nethackers.hub.store import _ATOMS_DDL, Store
from nethackers.hub.views import counters
from nethackers.hub.views.source import Epoch
from nethackers.hub.views.stats import read_stats


def _atom(**kw):
    identity = kw.get("identity", "val-dwa-law-fem")
    base = dict(solution_digest="s1", owner="alice",
                tier="self-reported", identity=identity, seed=1, progression=0.2,
                milestone="Dlvl:5", ascended=False, status="completed", turns=10, steps=10,
                evaluator_image="img")
    base.update(kw)
    return Atom(**base)


def test_read_stats_counts(tmp_path):
    store = Store(str(tmp_path / "h.db"))
    store.init_schema()
    store.upsert_solution(digest="s1", repo="github.com/alice/nethacker", commit_sha="c1",
                          owner="alice", root="autoascend", entrypoint="bot.py", registered_at="t")
    store.upsert_solution(digest="s2", repo="github.com/bob/nethacker", commit_sha="c2",
                          owner="bob", root="autoascend", entrypoint="bot.py", registered_at="t")
    store.insert_atoms([_atom(solution_digest="s1", owner="alice", progression=0.3),
                        _atom(solution_digest="s2", owner="bob", progression=0.6, ascended=True),
                        _atom(solution_digest="s2", owner="bob", identity="wiz-elf-cha-mal",
                              progression=0.1)])
    s = read_stats(store)
    assert s == {"programs": 2, "hackers": 2, "ascensions": 1, "identities_touched": 2,
                 "best": 0.6, "last_registered_at": "t"}


def test_read_stats_last_registered_at_is_the_latest(tmp_path):
    # The sidebar "last updated" stamp reads MAX(registered_at) -- the most
    # recent registration, not row order.
    store = Store(str(tmp_path / "h.db"))
    store.init_schema()
    store.upsert_solution(digest="s1", repo="github.com/alice/nethacker", commit_sha="c1",
                          owner="alice", root="autoascend", entrypoint="bot.py",
                          registered_at="2026-08-01T00:00:00+00:00")
    store.upsert_solution(digest="s2", repo="github.com/bob/nethacker", commit_sha="c2",
                          owner="bob", root="autoascend", entrypoint="bot.py",
                          registered_at="2026-08-27T09:30:00+00:00")
    assert read_stats(store)["last_registered_at"] == "2026-08-27T09:30:00+00:00"


def test_read_stats_last_registered_at_is_none_when_empty(tmp_path):
    # No registrations -> no stamp (the page shows a neutral dash, never a fake date).
    store = Store(str(tmp_path / "h.db"))
    store.init_schema()
    assert read_stats(store)["last_registered_at"] is None


FP = "a" * 64
SEEDS = (4839201, 1029384)
EPOCH = Epoch(secret_fingerprint=FP, arena_major=1, seeds=SEEDS)


def _verified_grid(store, digest):
    """Every cell of one program's hidden grid, written under EPOCH."""
    store.insert_verified_atoms(
        [_atom(solution_digest=digest, tier="verified", identity=i, seed=seed)
         for i in IDENTITIES for seed in SEEDS],
        secret_fingerprint=FP, verifier_token_fingerprint="t", arena_major=1,
    )


def test_read_stats_omits_verified_programs_without_an_epoch(tmp_path):
    # A hub with no verifier configured cannot know how many programs are
    # verified -- the sidebar must show no row, not a zero it made up.
    store = Store(str(tmp_path / "h.db"))
    store.init_schema()
    assert "verified_programs" not in read_stats(store)


def test_read_stats_counts_verified_programs_under_the_epoch(tmp_path):
    store = Store(str(tmp_path / "h.db"))
    store.init_schema()
    _verified_grid(store, "s1")
    assert read_stats(store, epoch=EPOCH)["verified_programs"] == 1


def test_sidebar_summary_uses_current_epoch_and_refreshes_after_a_write(tmp_path, monkeypatch):
    monkeypatch.setattr(counters, "REFRESH_INTERVAL", 0)
    path = tmp_path / "hub.db"
    writer, reader = Store(path), Store(path)
    writer.init_schema()

    def refresh(epoch):
        response, jobs = counters.read_counters(reader, epoch=epoch)
        for job in jobs:
            job.refresh(reader)
        return response

    assert refresh(EPOCH)["verified_pending"] is True
    assert refresh(EPOCH)["verified_programs"] == 0
    _verified_grid(writer, "s1")
    stale = refresh(EPOCH)
    assert stale["verified_programs"] == 0 and stale["summary_pending"] is True
    assert refresh(EPOCH)["verified_programs"] == 1
    _verified_grid(writer, "s1")  # an ignored duplicate does not dirty the summary
    assert "summary_pending" not in refresh(EPOCH)

    other_epoch = Epoch(FP, EPOCH.arena_major, (*SEEDS, 1))
    assert "verified_programs" not in refresh(other_epoch)
    assert refresh(other_epoch)["verified_programs"] == 0


def test_sidebar_summary_claim_leaves_reads_and_writes_free_during_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(counters, "REFRESH_INTERVAL", 0)
    path = tmp_path / "hub.db"
    writer, reader = Store(path), Store(path)
    writer.init_schema()
    entered, finish = Event(), Event()

    def blocked_count(_store):
        entered.set()
        assert finish.wait(5)
        return 0

    monkeypatch.setattr(counters, "count_verified_programs", lambda *a, **kw: blocked_count(a[0]))
    _, jobs = counters.read_counters(reader, epoch=EPOCH)
    verified = next(job for job in jobs if job.metric == "verified")
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(verified.refresh, writer)
        try:
            assert entered.wait(5)
            response, queued = counters.read_counters(reader, epoch=EPOCH)
            assert response["verified_pending"] is True
            assert verified.metric not in {job.metric for job in queued}
            _verified_grid(reader, "finished-during-refresh")
        finally:
            finish.set()
        work.result(timeout=5)

    assert verified.status(reader, counters.time.time()) == (0, True, True)


def test_sidebar_recovers_after_older_genesis_archives_public_atoms(tmp_path, monkeypatch):
    monkeypatch.setattr(counters, "REFRESH_INTERVAL", 0)
    store = Store(tmp_path / "hub.db")
    store.init_schema()
    store.upsert_solution("s1", repo="r", commit_sha="c", owner="alice", root="bot",
                          entrypoint="bot.py", registered_at="t")
    store.insert_atoms([_atom(ascended=True)])
    _, jobs = counters.read_counters(store, epoch=None)
    jobs[0].refresh(store)
    assert counters.read_counters(store, epoch=None)[0]["ascensions"] == 1

    # Older hubs' genesis renames the table and carries its triggers with it.
    with store.conn:
        store.conn.execute("ALTER TABLE atoms RENAME TO atoms_v1")
        store.conn.execute(_ATOMS_DDL)
    store.init_schema()
    _, jobs = counters.read_counters(store, epoch=None)
    assert len(jobs) == 1
    jobs[0].refresh(store)
    assert counters.read_counters(store, epoch=None)[0]["ascensions"] == 0
    store.insert_atoms([_atom(ascended=True)])
    _, jobs = counters.read_counters(store, epoch=None)
    assert len(jobs) == 1
    jobs[0].refresh(store)
    assert counters.read_counters(store, epoch=None)[0]["ascensions"] == 1
