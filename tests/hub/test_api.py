"""Tests for ``nethackers.hub.api``: the FastAPI read + link-only register
HTTP surface -- thin handlers over the view/store/register functions. Offline
only: ``fastapi.testclient.TestClient``, no server, no NLE, no Docker, and no
real network (``POST /register``'s commit-checker is a fake injected via
``git_factory``, so nothing ever calls GitHub).

The register write-path is now a clone-free ``repo@commit`` link ladder:
identity -> ownership -> 40-hex sha -> commit-exists. It writes no atoms, so
the score views (``/attainment``, ``/elites``, ``/board``) stay empty in M1 --
they still resolve and return lists, which is what these read tests assert.
"""

from __future__ import annotations

from typing import Any

import anyio
import httpx
from fastapi.testclient import TestClient

from nethackers._image_pins import ARENA_IMAGE
from nethackers.contracts.models import Atom, Evidence, Objective, TrajectoryResult
from nethackers.hub.api import create_app
from nethackers.hub.auth import LocalStubAuth
from nethackers.hub.github import GitHubReadError
from nethackers.hub.ids import program_id
from nethackers.hub.objectives import CATALOG
from nethackers.hub.store import Store

TOKEN = "t"
OWNER = "sam"
REPO = f"github.com/{OWNER}/nethacker"
SHA = "b" * 40  # a well-formed (if fake) 40-hex sha

# A real, published identity objective, used by the read-endpoint tests.
IDENTITY = "val-dwa-law-fem"
BATCH_SIZE = len(CATALOG[IDENTITY].batch)

MANIFEST = {"root": "bot", "entrypoint": "bot.py"}


def _evidence_dict(objective_name: str = IDENTITY) -> dict[str, Any]:
    """A valid self-reported ``Evidence`` (as a JSON dict) whose
    ``(trajectory_id, character)`` set is exactly ``objective_name``'s
    published batch -- what ``POST /register`` carries in its body."""
    results = tuple(
        TrajectoryResult(
            trajectory_id=seed, status="completed", progress=0.5, ascended=False,
            steps=1, turns=1, max_depth=1, end_status="died", error=None,
            wall_seconds=0.1, character=character, milestone=None,
        )
        for seed, character in CATALOG[objective_name].batch
    )
    return Evidence.from_results(
        solution_digest="sha256:" + "ab" * 32,
        objective=Objective(character=None, seed_set=objective_name),
        evaluator_image=ARENA_IMAGE, results=results, created_at="t",
    ).to_dict()


def _register_body(repo: str = REPO, commit: str = SHA) -> dict[str, Any]:
    """The ``{reference, manifest, evidence}`` register envelope the hub now
    expects (was ``{reference, root}``)."""
    return {
        "reference": {"repo": repo, "commit": commit},
        "manifest": MANIFEST,
        "evidence": _evidence_dict(),
    }


def _app(tmp_path: Any, exists: bool = True) -> tuple[TestClient, Store]:
    """A fresh app whose ``git_factory`` yields a fake commit-checker that
    reports every commit as ``exists`` -- no network. Returns ``(client,
    store)`` so tests can read the store back directly."""
    store = Store(tmp_path / "h.db")
    store.init_schema()

    class _Git:
        def commit_exists(self, repo: str, sha: str) -> bool:
            return exists

    app = create_app(store, LocalStubAuth({TOKEN: OWNER}), git_factory=lambda token: _Git())
    return TestClient(app), store


def _auth_headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- healthz + register -----------------------------------------------------


def test_healthz(tmp_path: Any) -> None:
    # `auth` reports the provider's mode -- an ADDITIVE field (Task: offline
    # identity rename + effective-identity feature) so an old client that
    # only checks "status" is unaffected.
    client, _store = _app(tmp_path)
    assert client.get("/healthz").json() == {"status": "ok", "auth": "offline"}


async def test_static_routes_do_not_queue_behind_database_reads(tmp_path: Any) -> None:
    client, _ = _app(tmp_path)
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as http:
        limiter = anyio.to_thread.current_default_thread_limiter()
        original = limiter.total_tokens
        try:
            # Reserve the only worker slot as if a long-running query held it.
            limiter.total_tokens = 1
            async with limiter:
                with anyio.fail_after(2):
                    for path in ("/healthz", "/", "/h/sam", "/objectives"):
                        assert (await http.get(path)).status_code == 200
        finally:
            limiter.total_tokens = original


def test_healthz_reports_github_mode_for_a_real_auth_provider(tmp_path: Any) -> None:
    from nethackers.hub.auth import GitHubAppAuth

    store = Store(tmp_path / "h.db")
    store.init_schema()
    app = create_app(store, GitHubAppAuth("some-client-id"))
    client = TestClient(app)

    assert client.get("/healthz").json() == {"status": "ok", "auth": "github"}


def test_root_serves_the_page(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "NetHackers" in resp.text
    assert 'id="rolegrid"' in resp.text
    assert 'id="impact"' in resp.text
    # The marquee count and the freshness stamp are live (JS from /stats); the
    # old hardcoded literals must never creep back into the served page. (The
    # full behavior lives in the manual jsdom harness tests/hub/web/wire.test.mjs.)
    assert "3 programs registered" not in resp.text
    assert 'id="updated"' in resp.text


def test_root_serves_the_nh_monogram_as_an_inline_favicon(tmp_path: Any) -> None:
    # The site icon ships inline in the head, the same way the badge logos and
    # the dunnolab hat do -- nothing extra for the hub to route, and the page
    # keeps drawing every one of its own assets.
    import base64
    import re

    client, _store = _app(tmp_path)
    body = client.get("/").text

    match = re.search(
        r'<link rel="icon" type="image/png" href="data:image/png;base64,([A-Za-z0-9+/=]+)">',
        body,
    )
    assert match is not None, "the page declares no inline PNG favicon"

    icon = base64.b64decode(match.group(1))
    assert icon[:8] == b"\x89PNG\r\n\x1a\n"
    # 32x32: a nearest-neighbour double of the 16x16 grid the mark is drawn on,
    # so a 1x tab halves it back exactly and a retina tab gets native pixels.
    assert int.from_bytes(icon[16:20], "big") == 32
    assert int.from_bytes(icon[20:24], "big") == 32
    # Two flat colours on a 32px grid -- kilobytes would mean someone swapped in
    # a photograph.
    assert len(icon) < 1024


def test_site_uses_identity_boards_and_concrete_contributor_recognition(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    body = client.get("/").text

    assert 'data-view="programs"' not in body
    assert 'id="scBody"' not in body
    assert 'id="impact"' in body
    assert 'id="recent"' in body
    assert 'id="breakthroughs"' in body
    assert 'id="hackers"' in body
    assert 'id="people"' not in body
    assert 'id="recordholders"' not in body     # the keeper ledger is gone
    assert 'data-fame-more="${kind}"' in body     # one control, all three tables
    for group in ("impact", "recent", "breakthroughs"):
        assert f'data-tier-group="{group}"' in body
    assert 'id="activityfeed"' not in body
    assert 'class="frontierrow"' in body
    assert "async function openIdentity(identity)" in body
    assert "async function openHacker(owner, opts)" in body
    assert "async function openAdvance(event,tier)" in body
    assert 'data-advance="${i}"' in body
    for detail in (
        "same canonical seed batch",
        "registered programs",
        "roles evaluated",
        "latest registration",
        "best identity",
        "TOTAL IMPACT",
        "RECENT IMPROVEMENTS",
        "GREATEST BREAKTHROUGHS",
    ):
        assert detail in body


def test_root_injects_the_real_package_version(tmp_path: Any) -> None:
    # The masthead version is stamped from the installed package at serve time,
    # so it never drifts from pyproject -- and no {{version}} token leaks through.
    from importlib.metadata import version

    client, _store = _app(tmp_path)
    body = client.get("/").text
    assert f"v{version('nethackers')}" in body
    assert "{{version}}" not in body


def test_stats_reads_empty(tmp_path: Any) -> None:
    # The sidebar counters are reachable over HTTP and zero on a fresh store.
    client, _store = _app(tmp_path)
    response = client.get("/stats")
    assert response.status_code == 200
    assert response.json() == {
        "programs": 0,
        "hackers": 0,
        "ascensions": 0,
        "identities_touched": 0,
        "best": 0.0,
        "last_registered_at": None,
    }


def test_recognition_reads_empty(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    with client:
        response = client.get("/recognition")
    assert response.status_code == 200
    body = response.json()
    assert body.pop("generated_at")  # ISO 8601 as-of, present on every response
    assert body == {"contributors": [], "breakthroughs": [], "recent": []}


def test_register_link_ok(tmp_path: Any) -> None:
    # A valid link from its owner -> 200; the repo@commit link is stored.
    client, store = _app(tmp_path)

    response = client.post(
        "/register",
        json=_register_body(),
        headers=_auth_headers(),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["solution_id"] == f"{REPO}@{SHA}"
    assert payload["owner"] == OWNER
    assert payload["program_id"] == program_id(payload["solution_id"])

    row = store.get_solution(f"{REPO}@{SHA}")
    assert row is not None
    assert row["owner"] == OWNER
    assert row["commit_sha"] == SHA
    assert row["root"] == "bot"


def test_register_link_ok_without_root_entrypoint(tmp_path: Any) -> None:
    # manifest.root/entrypoint are no longer required -- a manifest omitting
    # them still registers, and the stored columns fall back to defaults.
    client, store = _app(tmp_path)

    body = _register_body()
    body["manifest"] = {}

    response = client.post(
        "/register",
        json=body,
        headers=_auth_headers(),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["solution_id"] == f"{REPO}@{SHA}"
    assert payload["program_id"] == program_id(payload["solution_id"])

    row = store.get_solution(f"{REPO}@{SHA}")
    assert row is not None
    assert row["root"] == "."
    assert row["entrypoint"] == "bot.py"


def test_register_requires_token(tmp_path: Any) -> None:
    # No Authorization header at all -> 401 (from _bearer_token), nothing stored.
    client, store = _app(tmp_path)

    response = client.post("/register", json=_register_body())

    assert response.status_code == 401
    assert store.get_solution(f"{REPO}@{SHA}") is None


def test_register_wrong_owner_403(tmp_path: Any) -> None:
    # Token resolves to "sam" but the repo owner is "eve" -> WrongOwner -> 403.
    client, store = _app(tmp_path)

    response = client.post(
        "/register",
        json=_register_body(repo="github.com/eve/nethacker"),
        headers=_auth_headers(),
    )

    assert response.status_code == 403
    assert store.get_solution(f"github.com/eve/nethacker@{SHA}") is None


def test_register_non_github_host_400(tmp_path: Any) -> None:
    # A non-github repo host -> register()'s own NonGitHubRepo (a
    # RegisterError, not github_ref.py's bare-ValueError leaf NonGitHubRef)
    # -> the generic 400, not an unhandled 500. The owner segment ("sam")
    # matches OWNER and this app's git fake defaults to exists=True, so
    # nothing else in the ladder would reject this reference if the host
    # gate didn't run first.
    client, store = _app(tmp_path)

    response = client.post(
        "/register",
        json=_register_body(repo=f"https://evil.example/{OWNER}/nethacker"),
        headers=_auth_headers(),
    )

    assert response.status_code == 400
    assert store.get_solution(f"https://evil.example/{OWNER}/nethacker@{SHA}") is None


def test_register_bad_token_401(tmp_path: Any) -> None:
    # A present-but-unknown token -> LocalStubAuth raises AuthError -> 401.
    client, store = _app(tmp_path)

    response = client.post(
        "/register",
        json=_register_body(),
        headers=_auth_headers("bogus"),
    )

    assert response.status_code == 401
    assert store.get_solution(f"{REPO}@{SHA}") is None


def test_register_missing_commit_400(tmp_path: Any) -> None:
    # A well-formed sha the checker can't find -> MissingCommit (a
    # RegisterError) -> the generic 400.
    client, store = _app(tmp_path, exists=False)

    response = client.post(
        "/register",
        json=_register_body(),
        headers=_auth_headers(),
    )

    assert response.status_code == 400
    assert store.get_solution(f"{REPO}@{SHA}") is None


def test_register_github_error_502(tmp_path: Any) -> None:
    # The commit-checker raising GitHubReadError (e.g. a GitHub 5xx) -> 502.
    store = Store(tmp_path / "h.db")
    store.init_schema()

    class _RaisingGit:
        def commit_exists(self, repo: str, sha: str) -> bool:
            raise GitHubReadError("github commit lookup failed: 500")

    client = TestClient(
        create_app(store, LocalStubAuth({TOKEN: OWNER}), git_factory=lambda token: _RaisingGit())
    )

    response = client.post(
        "/register",
        json=_register_body(),
        headers=_auth_headers(),
    )

    assert response.status_code == 502
    assert store.get_solution(f"{REPO}@{SHA}") is None


# --- read endpoints (score views stay empty in M1, but still resolve) -------


def test_retired_routes_404(tmp_path: Any) -> None:
    # Task 7 cutover: /search, /solutions/{digest}[/frontier], /attainment,
    # and /objectives/{name}/batch are gone for good -- replaced by
    # /programs*, /achievements/*, and nothing (no consumer ever needed the
    # raw published batch over HTTP). A generic framework 404 (unmatched
    # route), not a handler-level one.
    client, _store = _app(tmp_path)
    assert client.get("/search").status_code == 404
    assert client.get("/solutions/sha256:anything").status_code == 404
    assert client.get("/solutions/sha256:anything/frontier").status_code == 404
    assert client.get("/attainment").status_code == 404
    assert client.get(f"/objectives/{IDENTITY}/batch").status_code == 404


def test_objectives_list(tmp_path: Any) -> None:
    # GET /objectives/{name}/batch is retired (Task 7) -- the catalog listing
    # itself lives on; see test_retired_routes_404 for the batch route.
    client, _store = _app(tmp_path)

    objectives = client.get("/objectives")
    assert objectives.status_code == 200
    entries = {entry["name"]: entry for entry in objectives.json()}
    assert IDENTITY in entries
    assert entries[IDENTITY]["episodes"] == BATCH_SIZE
    assert "random" in entries


def test_achievements_milestones_reads_empty(tmp_path: Any) -> None:
    # No atoms are ever written in M1, so milestones is an empty list.
    # (Repointed from the retired /attainment -- Task 7.)
    client, _store = _app(tmp_path)
    response = client.get("/achievements/milestones")
    assert response.status_code == 200
    assert response.json()["rows"] == []


def test_elites_scope_generalist_enveloped_uniform_row_schema(tmp_path: Any) -> None:
    # /elites?scope= replaces the old ?objective= -- enveloped, one row
    # schema keyed by program_id instead of solution_digest.
    client, store = _app(tmp_path)
    atoms = [_mk_atom(solution_digest="sha256:s", seed=0, progression=0.5)]
    _seed_atoms(store, atoms)

    body = client.get("/elites?scope=generalist").json()

    assert set(body) >= {"generated_at", "scope", "tier", "rows"}
    row = next(r for r in body["rows"] if r["identity"] == IDENTITY)
    assert row["program_id"] == program_id("sha256:s") and "solution_digest" not in row
    assert {"rank", "identity", "program_id", "owner", "score", "reference"} <= set(row)
    assert row["rank"] == 1
    # reference:{repo,commit} -- harness/select.py's cold-start pull pointer
    # (Task 2b); nested, not the old bare repo/commit_sha row fields.
    assert row["reference"] == {"repo": "r", "commit": "c"}


def test_elites_scope_role_narrows_to_that_roles_identities(tmp_path: Any) -> None:
    client, store = _app(tmp_path)
    atoms = [_mk_atom(solution_digest="sha256:b", identity=i, seed=0, progression=0.2)
             for i in VAL_IDS]
    _seed_atoms(store, atoms)

    body = client.get("/elites?scope=val").json()

    assert body["scope"] == "val"
    assert {r["identity"] for r in body["rows"]} == set(VAL_IDS)


def test_elites_is_a_live_view_over_atoms(tmp_path: Any) -> None:
    # The core Part 2 change: /elites is computed fresh on every request --
    # no recompute step, no elite_pool table at all. Two solutions on the
    # SAME identity, distinct mean progression (atoms only, nothing else
    # written): the higher immediately ranks #1.
    client, store = _app(tmp_path)
    atoms = [
        _mk_atom(solution_digest="sha256:lo", seed=0, progression=0.4),
        _mk_atom(solution_digest="sha256:hi", seed=1, progression=0.8),
    ]
    _seed_atoms(store, atoms)

    body = client.get("/elites?scope=generalist").json()
    row = next(r for r in body["rows"] if r["identity"] == IDENTITY and r["rank"] == 1)

    assert row["program_id"] == program_id("sha256:hi")

    tables = [t[0] for t in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert "elite_pool" not in tables


def test_elites_unknown_scope_404(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    response = client.get("/elites", params={"scope": "not-a-real-scope"})
    assert response.status_code == 404


def test_board_scope_one_shape_enveloped(tmp_path: Any) -> None:
    # /board?scope= replaces the old ?objective=/?metric= XOR: one path, one
    # uniform row schema, program_id instead of solution_digest.
    client, store = _app(tmp_path)
    from nethackers.arena.progress import ACHIEVEMENTS

    atoms = [_mk_atom(solution_digest="sha256:s", seed=0,
                      progression=ACHIEVEMENTS["Dlvl:5"], milestone="Dlvl:5")]
    _seed_atoms(store, atoms)

    body = client.get("/board?scope=generalist").json()
    assert set(body) >= {"generated_at", "scope", "tier", "rows"}
    row = body["rows"][0]
    assert "program_id" in row and "solution_digest" not in row
    assert {"rank", "owner", "reference", "coverage", "identities_total",
            "ascensions", "mean_progression", "median_progression", "deepest"} <= set(row)
    assert row["program_id"] == program_id("sha256:s")
    assert row["identities_total"] == 73
    assert row["deepest"] == "Dlvl:5"


def test_board_scope_role_narrows_to_that_roles_identities(tmp_path: Any) -> None:
    client, store = _app(tmp_path)
    atoms = [_mk_atom(solution_digest="sha256:b", identity=i, seed=0, progression=0.2)
             for i in VAL_IDS]
    _seed_atoms(store, atoms)
    body = client.get("/board?scope=val").json()
    assert body["scope"] == "val"
    assert body["rows"][0]["identities_total"] == 3 and body["rows"][0]["coverage"] == 3


def test_board_scope_identity_row_has_coverage_and_identities_total_of_one(
    tmp_path: Any,
) -> None:
    client, store = _app(tmp_path)
    atoms = [_mk_atom(solution_digest="sha256:s", seed=0, progression=0.5)]
    _seed_atoms(store, atoms)
    row = client.get(f"/board?scope={IDENTITY}").json()["rows"][0]
    assert row["coverage"] == 1 and row["identities_total"] == 1


def test_board_unknown_scope_404(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    assert client.get("/board?scope=nope").status_code == 404


def test_board_metric_param_is_gone(tmp_path: Any) -> None:
    # The old ?metric=coverage|firsts branch is retired -- coverage/firsts
    # now live at /achievements/coverage|firsts (Part 1).
    client, _store = _app(tmp_path)
    assert client.get("/board?metric=coverage").status_code in (400, 422)


def test_board_rejects_retired_random_and_all(tmp_path: Any) -> None:
    # random/all are retired (Task A1): every atom now lives on its
    # identity's own canonical batch, so neither is a board scope anymore.
    client, _store = _app(tmp_path)
    for token in ("random", "all"):
        assert client.get("/board", params={"scope": token}).status_code == 404


def test_programs_lists_and_owner_filter(tmp_path: Any) -> None:
    # After registering a link, /programs lists it and filters by owner.
    # (Repointed from the retired /search -- Task 7 -- onto the opaque
    # program id instead of the raw digest.)
    client, _store = _app(tmp_path)
    solution_id = f"{REPO}@{SHA}"
    pid = program_id(solution_id)

    registered = client.post(
        "/register",
        json=_register_body(),
        headers=_auth_headers(),
    )
    assert registered.status_code == 200

    listed = client.get("/programs")
    assert listed.status_code == 200
    assert pid in [row["id"] for row in listed.json()["rows"]]

    mine = client.get("/programs", params={"owner": OWNER})
    assert mine.status_code == 200
    assert [row["id"] for row in mine.json()["rows"]] == [pid]

    someone_elses = client.get("/programs", params={"owner": "not-an-owner"})
    assert someone_elses.status_code == 200
    assert someone_elses.json()["rows"] == []


def test_root_serves_the_dungeon_viz(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    body = client.get("/").text
    assert 'id="dictviz"' in body
    assert 'id="dictbar"' in body
    assert "/dictionary.mp3" in body
    # the dev-only window hook must be gone from the shipped page
    assert "__dictviz" not in body and "__dictSynth" not in body
    # regression: the hero "@" must stay UNIQUE on the canvas. The descent-glyph
    # ladder (DESC=[...]) must NOT contain "@" -- otherwise the wall renders many
    # stray @s that read as the hero duplicating (reported while scrolling).
    import re

    desc = re.search(r"const DESC=\[(.*?)\];", body, re.S)
    assert desc is not None, "DESC descent ladder not found in page"
    assert '"@"' not in desc.group(1), "hero glyph @ leaked into the DESC descent ladder"
    assert "/hackers/random" in body  # the wall names its @username runners from registered hackers


# --- leaderboard rework: aggregate boards + /hackers (Task 6) ---------------

VAL_IDS = ["val-dwa-law-fem", "val-hum-law-fem", "val-hum-neu-fem"]


def _seed_atoms(store: Store, atoms: list[Any]) -> None:
    for digest in {a.solution_digest for a in atoms}:
        store.upsert_solution(digest, repo="r", commit_sha="c", owner="sam",
                              root=".", entrypoint="bot.py", registered_at="t")
    store.insert_atoms(atoms)


def _mk_atom(**kw: Any) -> Any:
    from nethackers.contracts.models import Atom
    base: dict[str, Any] = dict(solution_digest="sha256:s",
                owner="dun", tier="self-reported", identity="val-dwa-law-fem", seed=0,
                progression=0.5, milestone=None, ascended=False, status="completed",
                turns=1, steps=1, evaluator_image="img")
    base.update(kw)
    return Atom(**base)


def test_hackers_returns_union_shape_and_defaults_to_generalist(tmp_path: Any) -> None:
    client, store = _app(tmp_path)
    atoms = [
        _mk_atom(solution_digest="sha256:b", owner="dun",
                 identity=i, seed=0, progression=0.2)
        for i in VAL_IDS
    ]
    _seed_atoms(store, atoms)
    body = client.get("/hackers").json()
    assert set(body) >= {"generated_at", "scope", "tier", "rows"}
    assert body["scope"] == "generalist"   # the default, unenveloped before
    rows = body["rows"]
    assert rows and {"rank", "owner", "coverage", "identities_total",
                     "mean_progression"} <= set(rows[0])
    assert rows[0]["identities_total"] == 73 and rows[0]["owner"] == "dun"


def test_hackers_scope_role_narrows_to_that_roles_identities(tmp_path: Any) -> None:
    client, store = _app(tmp_path)
    atoms = [_mk_atom(solution_digest="sha256:b", owner="dun",
                      identity=i, seed=0, progression=0.2) for i in VAL_IDS]
    _seed_atoms(store, atoms)
    body = client.get("/hackers?scope=val").json()
    assert body["scope"] == "val"
    assert body["rows"][0]["identities_total"] == 3


def test_hackers_unknown_scope_404(tmp_path: Any) -> None:
    client, _store = _app(tmp_path)
    assert client.get("/hackers?scope=nope").status_code == 404


# --- /hackers/random (dungeon-wall handle sampler) ---------------------------


def _seed_root(store: Store, owner: str, s: str) -> None:
    """A solutions-only owner: a seed/root registered as a solution but never
    scored into ``atoms`` -- the leaderboard and the wall must NOT show it."""
    store.upsert_solution(
        "sha256:" + s * 64, repo=f"github.com/{owner}/nh", commit_sha="c" * 40,
        owner=owner, root="roots/" + owner, entrypoint="bot.py",
        registered_at="2026-08-28T00:00:00+00:00",
    )


def _atom(owner: str, s: str, **kw: Any) -> Atom:
    base: dict[str, Any] = dict(
        solution_digest="sha256:" + s * 64, owner=owner, tier="self-reported",
        identity="val-dwa-law-fem", seed=1, progression=0.2, milestone="Dlvl:5",
        ascended=False, status="completed", turns=10, steps=10, evaluator_image="img",
    )
    base.update(kw)
    return Atom(**base)


def _seed_hacker(store: Store, owner: str, s: str) -> None:
    """A real hacker: a solution AND a scored atom, so ``owner`` lands in the
    ``atoms`` table that the leaderboard and the wall sample from."""
    _seed_root(store, owner, s)
    store.insert_atoms([_atom(owner, s)])


def test_hackers_random_samples_scored_hackers(tmp_path: Any) -> None:
    client, store = _app(tmp_path)
    for owner, s in [("alice", "1"), ("bob", "2"), ("cara", "3")]:
        _seed_hacker(store, owner, s)
    body = client.get("/hackers/random?n=20").json()
    assert set(body) >= {"generated_at", "n", "rows"} and body["n"] == 20
    assert sorted(body["rows"]) == ["alice", "bob", "cara"]     # distinct scored owners
    assert len(client.get("/hackers/random?n=2").json()["rows"]) == 2  # respects n


def test_random_owners_tracks_distinct_live_scores_and_genesis(tmp_path: Any) -> None:
    store = Store(tmp_path / "owners.db")
    store.init_schema()
    _seed_hacker(store, "alice", "1")
    _seed_hacker(store, "alice", "2")
    _seed_hacker(store, "bob", "3")
    assert sorted(store.random_owners(20)) == ["alice", "bob"]
    assert not store.random_owners(0)
    store.conn.execute("UPDATE atoms SET owner='' WHERE owner='bob'")
    store.conn.commit()
    assert store.random_owners(20) == ["alice"]
    store.genesis()
    assert not store.random_owners(20)
    _seed_hacker(store, "eve", "4")
    assert store.random_owners(20) == ["eve"]
    assert "idx_atoms_owner" in {row[1] for row in store.conn.execute("PRAGMA index_list(atoms)")}


def test_hackers_random_excludes_solutions_only_roots(tmp_path: Any) -> None:
    # A real hacker (scored into atoms) alongside seed/roots that live only in
    # ``solutions`` (never scored). The wall reads ``atoms`` -> only the hacker.
    client, store = _app(tmp_path)
    _seed_hacker(store, "dana", "d")
    _seed_root(store, "autoascend", "a")   # seed/root: solution only, no atoms
    _seed_root(store, "rootbot", "r")      # another root
    assert client.get("/hackers/random?n=20").json()["rows"] == ["dana"]


def test_hackers_random_empty_when_no_scored_hackers(tmp_path: Any) -> None:
    # Solutions with no atoms (e.g. only roots) -> no hackers on the wall.
    client, store = _app(tmp_path)
    _seed_root(store, "rootbot", "r")
    assert client.get("/hackers/random").json()["rows"] == []


def test_hacker_deep_link_serves_the_same_page(tmp_path: Any) -> None:
    """``/h/<handle>`` is the same single-page app as ``/`` -- the page opens
    the hacker popup client-side from the path, so the route must hand back
    the whole document, not a fragment or a redirect."""
    client, _store = _app(tmp_path)
    resp = client.get("/h/sam")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert 'id="rolegrid"' in resp.text
    assert 'id="impact"' in resp.text


def test_hacker_deep_link_serves_an_unregistered_handle(tmp_path: Any) -> None:
    """No DB lookup gates the route: a handle nobody registered still gets the
    page, and the popup renders its own "no registered programs" state."""
    client, _store = _app(tmp_path)
    assert client.get("/h/nobody-has-this-handle").status_code == 200


def test_hacker_deep_link_card_names_the_handle(tmp_path: Any) -> None:
    """The link preview (Twitter/X, Telegram, Slack, Discord) is personalized
    for a shared hacker link -- otherwise every /h/ link shows the generic site
    card. The og:image stays the site's shared card (test_social_preview.py)."""
    body = _app(tmp_path)[0].get("/h/sam").text
    assert '<title>@sam &mdash; NetHackers</title>' in body
    assert '<meta property="og:title" content="@sam on NetHackers">' in body
    assert '<meta name="twitter:title" content="@sam on NetHackers">' in body
    assert '<meta property="og:url" content="https://nethackers.dunnolab.ai/h/sam">' in body
    assert "@sam" in body.split("<style>")[0].split('property="og:description"')[1]


def test_hacker_deep_link_card_escapes_the_handle(tmp_path: Any) -> None:
    """The handle is the one piece of caller-controlled text in the head, so
    it is HTML-escaped before it is stamped into an attribute."""
    body = _app(tmp_path)[0].get('/h/a"><b>x').text
    assert '"><b>x' not in body
    assert "&quot;&gt;&lt;b&gt;x" in body


def test_root_card_stays_generic(tmp_path: Any) -> None:
    """Stamping the hacker card must not leak into the front page."""
    body = _app(tmp_path)[0].get("/").text
    assert "<title>NetHackers</title>" in body
    assert '<meta property="og:title" content="NetHackers">' in body
    assert '<meta property="og:url" content="https://nethackers.dunnolab.ai/">' in body


def test_page_head_carries_the_stampable_card_tags(tmp_path: Any) -> None:
    """The stamper rewrites the ``content`` of these exact tags. If the head is
    re-worded without them, personalization silently no-ops -- so pin them."""
    body = _app(tmp_path)[0].get("/").text
    for marker in ('property="og:title"', 'property="og:description"',
                   'property="og:url"', 'name="twitter:title"',
                   'name="twitter:description"', 'name="description"'):
        assert body.count(marker) == 1, marker
