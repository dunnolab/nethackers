"""/recognition?tier=verified, and the missing-floor exclusion.

The `baseline.get(identity, 0.0)` default was invisible on the self-reported
tier (AutoAscend covers all 73 identities). On the verified tier some
identities have a program result and no floor yet, where that default would
assert "the floor is zero" -- inflating total impact by the program's whole
score and claiming a breakthrough past 0.0."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from nethackers._image_pins import ARENA_IMAGE
from nethackers.arena.seeds import secret_fingerprint
from nethackers.arena_version import ARENA_MAJOR
from nethackers.contracts.models import Atom
from nethackers.hub.api import create_app
from nethackers.hub.auth import LocalStubAuth
from nethackers.hub.objectives import IDENTITIES
from nethackers.hub.store import Store
from nethackers.hub.verify import VerifierConfig
from nethackers.hub.views.counters import read_counters
from nethackers.hub.views.elites import read_elites
from nethackers.hub.views.homepage_snapshots import HomepageSnapshots
from nethackers.hub.views.recognition import read_recognition
from nethackers.hub.views.source import Epoch

FLOORED = "val-dwa-law-fem"      # has a verified AA floor
UNFLOORED = "wiz-elf-cha-mal"    # program result, no verified AA floor yet
SECRET, SEEDS = "dev-secret", (11, 22)


def _atom(digest, owner, identity, seed, progression, tier="verified"):
    return Atom(
        solution_digest=digest, owner=owner, tier=tier, identity=identity,
        seed=seed, progression=progression, milestone="Dlvl:5", ascended=False,
        status="completed", turns=10, steps=20, evaluator_image=ARENA_IMAGE,
    )


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "hub.db"))
    s.init_schema()
    s.upsert_solution("sha256:a", repo="github.com/sam/n", commit_sha="a" * 40,
                      owner="sam", root=".", entrypoint="bot.py",
                      registered_at="2026-01-01T00:00:00Z")
    fp = secret_fingerprint(SECRET)
    s.insert_verified_atoms(
        [_atom("sha256:a", "sam", FLOORED, 11, 0.50),
         _atom("sha256:a", "sam", FLOORED, 22, 0.50),
         _atom("sha256:a", "sam", UNFLOORED, 11, 0.70),
         _atom("sha256:a", "sam", UNFLOORED, 22, 0.70)],
        secret_fingerprint=fp, verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR,
    )
    s.insert_verified_baseline_atoms(
        [_atom("autoascend", "autoascend", FLOORED, 11, 0.20, tier="baseline"),
         _atom("autoascend", "autoascend", FLOORED, 22, 0.20, tier="baseline")],
        secret_fingerprint=fp, verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR,
    )
    return s


def _epoch():
    return Epoch(secret_fingerprint(SECRET), ARENA_MAJOR, SEEDS)


def test_new_verified_program_reaches_all_homepage_summaries(store, monkeypatch):
    monkeypatch.setattr("nethackers.hub.views.counters.REFRESH_INTERVAL", 0)
    snapshots = HomepageSnapshots(store, _epoch())
    snapshots.refresh()
    for source in read_counters(store, epoch=_epoch())[1]:
        source.refresh(store)
    assert read_counters(store, epoch=_epoch())[0]["verified_programs"] == 0

    store.upsert_solution("sha256:b", repo="github.com/kim/n", commit_sha="b" * 40,
                          owner="kim", root=".", entrypoint="bot.py",
                          registered_at="2026-02-01T00:00:00Z")
    store.insert_verified_atoms(
        [_atom("sha256:b", "kim", identity, seed, 0.95)
         for identity in IDENTITIES for seed in SEEDS],
        secret_fingerprint=secret_fingerprint(SECRET), verifier_token_fingerprint="tok",
        arena_major=ARENA_MAJOR,
    )
    counts, due = read_counters(store, epoch=_epoch())
    assert counts["summary_pending"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        replay = pool.submit(snapshots.refresh)
        for source in due:
            source.refresh(store)
        replay.result()
    counts, due = read_counters(store, epoch=_epoch())
    assert not due and not counts.get("summary_pending") and counts["verified_programs"] == 1
    winners = json.loads(snapshots.get("verified", "frontier"))["rows"]
    assert len(winners) == len(IDENTITIES) and all(row["owner"] == "kim" for row in winners)
    ledger = json.loads(snapshots.get("verified"))
    assert any(row["owner"] == "kim" for row in ledger["contributors"])


def test_verified_impact_is_measured_against_the_verified_floor(store):
    out = read_recognition(store, tier="verified", epoch=_epoch())
    assert len(out["contributors"]) == 1
    contributor = out["contributors"][0]
    assert contributor["owner"] == "sam"
    assert contributor["identities"] == 1, (
        f"{UNFLOORED} has no verified floor and must be excluded, not credited"
    )
    assert contributor["advances"] == 1
    assert contributor["impact"] == pytest.approx(0.30)


def test_an_identity_with_no_floor_produces_no_breakthrough(store):
    out = read_recognition(store, tier="verified", epoch=_epoch())
    assert [b["identity"] for b in out["breakthroughs"]] == [FLOORED]
    assert all(b["previous"] != 0.0 for b in out["breakthroughs"])


def test_self_reported_recognition_is_unchanged(store):
    store.insert_atoms([_atom("sha256:a", "sam", FLOORED, 0, 0.9, tier="self-reported")])
    store.insert_baseline_atoms(
        [_atom("autoascend", "autoascend", FLOORED, 0, 0.1, tier="baseline")])
    out = read_recognition(store, tier="self-reported")
    assert out["contributors"][0]["impact"] == pytest.approx(0.8)
    assert set(out) == {"generated_at", "contributors", "breakthroughs", "recent"}


def _client(store, *, verifier):
    return TestClient(create_app(store, LocalStubAuth({"t": "sam"}), verifier=verifier))


def test_route_tier_param(store):
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret=SECRET, seeds=SEEDS)
    with _client(store, verifier=cfg) as client:
        verified = client.get("/recognition?tier=verified").json()
        assert verified["contributors"][0]["owner"] == "sam"
        assert client.get("/recognition").json()["contributors"] == []  # nothing self-reported
        assert '"seed"' not in client.get("/recognition?tier=verified").text


def test_elites_reuses_reads_until_another_connection_commits(store):
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret=SECRET, seeds=SEEDS)
    url = "/elites?tier=verified"
    with _client(store, verifier=cfg) as client, patch(
        "nethackers.hub.api.read_elites", wraps=read_elites
    ) as scan:
        first = client.get(url).json()
        assert client.get(url).status_code == 200
        assert scan.call_count == 1
        assert client.get("/elites").status_code == 200
        assert scan.call_count == 2  # separate public tier

        with store.conn as conn:
            conn.execute("DELETE FROM verified_atoms")
        after = client.get(url).json()
        assert first["rows"] and not after["rows"]
        assert scan.call_count == 3


REPLAY = "nethackers.hub.views.homepage_snapshots.read_recognition"


def test_snapshots_survive_restart_and_only_refresh_the_changed_tier(store, tmp_path):
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret=SECRET, seeds=SEEDS)
    url = "/recognition?tier=verified"
    with _client(store, verifier=cfg) as client:
        first = client.get(url).json()
        expected = read_recognition(store, tier="verified", epoch=_epoch())
        expected["generated_at"] = first["generated_at"]
        assert first == expected
    worker = Store(tmp_path / "hub.db")
    worker.init_schema()
    snapshots = HomepageSnapshots(worker, _epoch())
    with patch(REPLAY, wraps=read_recognition) as scan, _client(worker, verifier=cfg) as client:
        with store.conn as conn:
            conn.execute("UPDATE sidebar_counters SET revision=revision+1")
        snapshots.refresh()
        assert client.get(url).json() == first
        scan.assert_not_called()
        with store.conn as conn:
            conn.execute("DELETE FROM verified_atoms")
        assert client.get(url).json() == first
        with patch(REPLAY, side_effect=RuntimeError("replay failed")):
            snapshots.refresh()
        assert client.get(url).json() == first
        snapshots.refresh()
        assert not client.get(url).json()["contributors"]
        scan.assert_called_once_with(worker, tier="verified", epoch=_epoch())


@pytest.mark.parametrize("change", [{"seeds": (333,)}, {"secret_fingerprint": "new"},
                                    {"arena_major": ARENA_MAJOR + 1}])
def test_incompatible_epoch_never_reads_previous_snapshot(store, change):
    original = HomepageSnapshots(store, _epoch())
    original.refresh()
    rotated = HomepageSnapshots(store, replace(_epoch(), **change))
    assert rotated.get("verified", "frontier") is None
    assert rotated.get("verified") is None
    rotated.refresh()
    assert not json.loads(rotated.get("verified"))["contributors"]
    assert original.get("verified") is None
    assert original.get("verified", "frontier") is None


def test_replay_does_not_block_reads_or_lose_concurrent_writes(store):
    snapshots = HomepageSnapshots(store, _epoch())
    snapshots.refresh()
    old = snapshots.get("verified")
    with store.conn as conn:
        conn.execute("UPDATE verified_baseline_atoms SET progression=0.3")
    started, release = Event(), Event()

    def pause(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return read_recognition(*args, **kwargs)

    with ThreadPoolExecutor(1) as pool, patch(REPLAY, side_effect=pause) as replay:
        future = pool.submit(snapshots.refresh)
        try:
            assert started.wait(5)
            with store.conn as conn:
                conn.execute("DELETE FROM verified_atoms")
            HomepageSnapshots(store, _epoch()).refresh()
            assert snapshots.get("verified") == old
            assert replay.call_count == 1
        finally:
            release.set()
        future.result()
    assert json.loads(snapshots.get("verified"))["contributors"][0]["impact"] == 0.2
    snapshots.refresh()
    assert not json.loads(snapshots.get("verified"))["contributors"]


def test_initial_failure_does_not_expose_an_old_epoch_and_can_recover(store):
    HomepageSnapshots(store, _epoch()).refresh()
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret="rotated", seeds=SEEDS)
    url = "/recognition?tier=verified"
    with patch(REPLAY, side_effect=RuntimeError("replay failed")), _client(
        store, verifier=cfg
    ) as client:
        assert client.get(url).status_code == 503
        assert client.get("/recognition").status_code == 200
    with _client(store, verifier=cfg) as client:
        assert not client.get(url).json()["contributors"]


def test_registration_only_refreshes_tiers_with_affected_results(store):
    snapshots = HomepageSnapshots(store, _epoch())
    snapshots.refresh()
    with patch(REPLAY, wraps=read_recognition) as replay:
        store.upsert_solution("new", repo="r", commit_sha="a", owner="new", root=".",
                              entrypoint="bot.py", registered_at="2026-01-02T00:00:00Z")
        with store.conn as conn:
            conn.execute("UPDATE solutions SET registered_at=registered_at")
        snapshots.refresh()
        replay.assert_not_called()
        with store.conn as conn:
            conn.execute("UPDATE solutions SET repo='updated' WHERE digest='sha256:a'")
        snapshots.refresh()
        replay.assert_called_once_with(store, tier="verified", epoch=_epoch())
    assert json.loads(snapshots.get("verified"))["recent"][0]["reference"]["repo"] == "updated"


def test_genesis_clears_snapshots_and_tracks_new_public_results(store):
    snapshots = HomepageSnapshots(store, _epoch())
    snapshots.refresh()
    store.genesis()
    assert snapshots.get("self-reported", "frontier") is None
    assert snapshots.get("verified", "frontier") is None
    assert snapshots.get("self-reported") is None
    snapshots.refresh()
    store.insert_baseline_atoms([_atom("aa", "aa", FLOORED, 1, 0.2, tier="baseline")])
    with patch(REPLAY, wraps=read_recognition) as replay:
        snapshots.refresh()
        replay.assert_called_once_with(store, tier="self-reported", epoch=_epoch())


def test_route_503s_without_a_verifier(store):
    assert _client(store, verifier=None).get(
        "/recognition?tier=verified").status_code == 503
