# tests/hub/test_elites_tiers.py
"""/elites?tier=verified reads the verified side-table, epoch-scoped."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from nethackers._image_pins import ARENA_IMAGE
from nethackers.arena_version import ARENA_MAJOR
from nethackers.contracts.models import Atom
from nethackers.hub.api import create_app
from nethackers.hub.auth import LocalStubAuth
from nethackers.hub.store import Store
from nethackers.hub.verify import VerifierConfig
from nethackers.hub.views.elites import read_elites
from nethackers.hub.views.homepage_snapshots import HomepageSnapshots
from nethackers.hub.views.source import Epoch

IDENT = "val-dwa-law-fem"
SECRET = "dev-secret"
SEEDS = (11, 22)


def _atom(digest, seed, progression, image=ARENA_IMAGE, tier="verified"):
    return Atom(
        solution_digest=digest, owner="sam", tier=tier, identity=IDENT, seed=seed,
        progression=progression, milestone="Dlvl:5", ascended=False,
        status="completed", turns=10, steps=20, evaluator_image=image,
    )


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "hub.db"))
    s.init_schema()
    s.upsert_solution("sha256:a", repo="github.com/sam/n", commit_sha="a" * 40,
                      owner="sam", root=".", entrypoint="bot.py",
                      registered_at="2026-01-01T00:00:00Z")
    return s


def _epoch(store):
    from nethackers.arena.seeds import secret_fingerprint
    return Epoch(secret_fingerprint(SECRET), ARENA_MAJOR, SEEDS)


def test_verified_elites_rank_over_the_verified_table(store):
    store.insert_verified_atoms(
        [_atom("sha256:a", 11, 0.4), _atom("sha256:a", 22, 0.6)],
        secret_fingerprint=_epoch(store).secret_fingerprint,
        verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR,
    )
    rows = read_elites(store, scope=IDENT, tier="verified", epoch=_epoch(store))
    assert len(rows) == 1
    assert rows[0]["identity"] == IDENT
    assert rows[0]["owner"] == "sam"
    assert rows[0]["score"] == pytest.approx(0.5)


def test_verified_elites_exclude_a_retired_seed(store):
    store.insert_verified_atoms(
        [_atom("sha256:a", 11, 0.4), _atom("sha256:a", 999, 1.0)],
        secret_fingerprint=_epoch(store).secret_fingerprint,
        verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR,
    )
    rows = read_elites(store, scope=IDENT, tier="verified", epoch=_epoch(store))
    assert rows[0]["score"] == pytest.approx(0.4), "seed 999 is not in the epoch"


def test_verified_elites_ignore_self_reported_atoms(store):
    store.insert_atoms([_atom("sha256:a", 11, 0.9, tier="self-reported")])
    rows = read_elites(store, scope=IDENT, tier="verified", epoch=_epoch(store))
    assert rows == []


def _client(store, *, verifier):
    return TestClient(create_app(store, LocalStubAuth({"t": "sam"}), verifier=verifier))


def test_route_returns_verified_rows(store):
    store.insert_verified_atoms(
        [_atom("sha256:a", 11, 0.4)],
        secret_fingerprint=_epoch(store).secret_fingerprint,
        verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR,
    )
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret=SECRET, seeds=SEEDS)
    body = _client(store, verifier=cfg).get(f"/elites?scope={IDENT}&tier=verified").json()
    assert [r["owner"] for r in body["rows"]] == ["sam"]
    assert body["tier"] == "verified"


def test_frontier_shares_winners_and_baseline_without_delaying_live_elites(store):
    cfg = VerifierConfig(tokens=frozenset({"tok"}), secret=SECRET, seeds=SEEDS)
    opts = dict(secret_fingerprint=_epoch(store).secret_fingerprint,
                verifier_token_fingerprint="tok", arena_major=ARENA_MAJOR)
    store.upsert_solution("sha256:b", repo="github.com/b/n", commit_sha="b" * 40,
                          owner="bee", root=".", entrypoint="bot.py",
                          registered_at="2026-01-02T00:00:00Z")
    store.insert_verified_atoms([_atom("sha256:a", 11, 0.6), _atom("sha256:b", 11, 0.5),
                                 _atom("sha256:b", 999, 1.0)], **opts)
    store.insert_verified_baseline_atoms([_atom("aa", 11, 0.2, tier="baseline")], **opts)
    store.insert_atoms([_atom("sha256:b", 1, 0.3, tier="self-reported")])
    url = "/frontier?tier=verified"
    with _client(store, verifier=cfg) as client:
        first = client.get(url).json()
        assert first["tier"] == "verified" and first["arena_major"] == ARENA_MAJOR
        assert first["generated_at"] and first["scope"] == "generalist"
        assert first["baseline"] == client.get("/baseline?tier=verified").json()
        assert first["baseline"]["per_identity"][IDENT]["progression"] == 0.2
        live = client.get("/elites?tier=verified").json()["rows"]
        assert len(live) == 2 and first["rows"] == live[:1]
        public = client.get("/frontier").json()
        assert public["rows"][0]["owner"] == "bee" and "arena_major" not in public
        with store.conn as conn:
            conn.execute("UPDATE verified_atoms SET progression=0.1 WHERE solution_digest=?",
                         ("sha256:a",))
            conn.execute("UPDATE verified_baseline_atoms SET progression=0.05")
        assert client.get("/elites?tier=verified").json()["rows"][0]["owner"] == "bee"
        assert client.get(url).json() == first
        worker = HomepageSnapshots(store, _epoch(store))
        with patch("nethackers.hub.views.homepage_snapshots.read_elites", side_effect=ValueError):
            worker.refresh()
        assert client.get(url).json() == first
        worker.refresh()
        after = client.get(url).json()
        assert after["rows"][0]["owner"] == "bee"
        assert after["baseline"]["per_identity"][IDENT]["progression"] == 0.05
        assert client.get("/frontier").json() == public


def test_frontier_reuses_snapshot_across_restart_and_tracks_owner_on_upgrade(store):
    store.insert_atoms([_atom("sha256:a", 11, 0.9, tier="self-reported")])
    with store.conn as conn:
        conn.execute("DROP TRIGGER recognition_solutions_update")
        conn.execute("""CREATE TRIGGER recognition_solutions_update AFTER UPDATE ON solutions
                        WHEN OLD.repo IS NOT NEW.repo BEGIN SELECT 1; END""")
    store.init_schema()
    with _client(store, verifier=None) as client:
        first = client.get("/frontier").json()
        assert client.get("/frontier?tier=verified").status_code == 503
        assert client.get("/frontier?tier=other").status_code == 404
    with patch("nethackers.hub.views.homepage_snapshots.read_elites") as scan:
        with _client(store, verifier=None) as client:
            assert client.get("/frontier").json() == first
        scan.assert_not_called()
    with store.conn as conn:
        conn.execute("UPDATE solutions SET owner='renamed'")
    HomepageSnapshots(store, None).refresh()
    with _client(store, verifier=None) as client:
        assert client.get("/frontier").json()["rows"][0]["owner"] == "renamed"


def test_route_503s_when_verification_is_not_configured(store):
    resp = _client(store, verifier=None).get(f"/elites?scope={IDENT}&tier=verified")
    assert resp.status_code == 503


def test_route_default_tier_is_still_self_reported(store):
    store.insert_atoms([_atom("sha256:a", 11, 0.9, tier="self-reported")])
    body = _client(store, verifier=None).get(f"/elites?scope={IDENT}").json()
    assert body["tier"] == "self-reported"
    assert len(body["rows"]) == 1
