from nethackers.contracts.models import Atom
from nethackers.hub.ids import program_id
from nethackers.hub.objectives import IDENTITIES
from nethackers.hub.store import Store
from nethackers.hub.verify import verify_candidates

FP = "a" * 64
TOKFP = "b" * 64
IMG = "img@sha256:x"


def _atom(**kw):
    base = dict(solution_digest="sha256:s", owner="sam", tier="verified",
                identity="val-dwa-law-fem", seed=4839201, progression=0.5, milestone=None,
                ascended=False, status="completed", turns=1, steps=1, evaluator_image=IMG)
    base.update(kw)
    return Atom(**base)


def _store(tmp_path):
    s = Store(tmp_path / "h.db")
    s.init_schema()
    return s


def test_insert_verified_atoms_dedups_on_unique_key(tmp_path):
    s = _store(tmp_path)
    atoms = [_atom(seed=1), _atom(seed=2)]
    assert (
        s.insert_verified_atoms(atoms, secret_fingerprint=FP,
                               verifier_token_fingerprint=TOKFP, arena_major=1) == 2
    )
    assert (
        s.insert_verified_atoms(atoms, secret_fingerprint=FP,
                               verifier_token_fingerprint=TOKFP, arena_major=1) == 0
    )
    # verified_atoms are NOT in the self-reported table
    assert s.iter_atoms() == []


def test_rotation_new_secret_fingerprint_does_not_collide(tmp_path):
    s = _store(tmp_path)
    s.insert_verified_atoms([_atom(seed=1)], secret_fingerprint=FP,
                           verifier_token_fingerprint=TOKFP, arena_major=1)
    s.insert_verified_atoms([_atom(seed=1)], secret_fingerprint="c" * 64,
                           verifier_token_fingerprint=TOKFP, arena_major=1)
    assert len(s.iter_verified_atoms(solution_digest="sha256:s")) == 2


def test_iter_verified_atoms_filters(tmp_path):
    s = _store(tmp_path)
    s.insert_verified_atoms([_atom(seed=1, identity="val-dwa-law-fem"),
                             _atom(seed=1, identity="wiz-elf-cha-fem")],
                            secret_fingerprint=FP,
                            verifier_token_fingerprint=TOKFP, arena_major=1)
    got = s.iter_verified_atoms(secret_fingerprint=FP, evaluator_image=IMG,
                               identity="val-dwa-law-fem")
    assert len(got) == 1 and isinstance(got[0], Atom) and got[0].ascended is False


def test_candidate_queue_is_one_scoped_read_ordered_by_coverage_then_id(tmp_path):
    s = _store(tmp_path)
    for digest in ("zero", "partial", "retry", "blocked", "complete"):
        s.upsert_solution(digest, repo=f"org/{digest}", commit_sha=digest, owner="sam",
                          root=".", entrypoint="bot.py", registered_at="t1")
    for fp, major in ((FP, 1), (FP, 2), ("other", 1)):
        s.insert_verified_atoms(
            [_atom(solution_digest="partial", seed=seed) for seed in (1, 99)],
            secret_fingerprint=fp, verifier_token_fingerprint=TOKFP, arena_major=major)
    s.insert_verified_atoms(
        [_atom(solution_digest="complete", identity=i, seed=k)
         for i in IDENTITIES for k in (1, 2)],
        secret_fingerprint=FP, verifier_token_fingerprint=TOKFP, arena_major=1)
    for digest, kind, fp in (("blocked", "hung", FP), ("blocked", "infra_error", "other"),
                             ("retry", "crashed", FP), ("retry", "infra_error", FP)):
        s.insert_verified_attempt(solution_digest=digest, secret_fingerprint=fp,
                                  evaluator_image=IMG, arena_major=1,
                                  verifier_token_fingerprint=TOKFP, status="failed",
                                  failure_kind=kind, message="", identities_done=0, at="t1")

    def queue(limit, seeds=(1, 2)):
        return verify_candidates(s, secret_fingerprint=FP, arena_major=1, seeds=seeds, limit=limit)

    statements = []
    s.conn.set_trace_callback(statements.append)
    rows = queue(200)
    s.conn.set_trace_callback(None)
    assert len(statements) == 1
    order = [*sorted(("zero", "retry"), key=program_id), "partial"]
    assert rows == [{
        "program_id": program_id(d), "reference": {"repo": f"org/{d}", "commit": d},
        "coverage": {"done": int(d == "partial"), "total": 2 * len(IDENTITIES)},
    } for d in order]
    for limit in (0, 1, -1, 2**64):
        assert queue(limit) == rows[:limit]
    assert queue(200, seeds=()) == []


def test_verified_attempt_latest_wins(tmp_path):
    s = _store(tmp_path)
    s.insert_verified_attempt(solution_digest="sha256:s", secret_fingerprint=FP,
                              evaluator_image=IMG, arena_major=1,
                              verifier_token_fingerprint=TOKFP,
                              status="failed", failure_kind="build_failed",
                              message="boom", identities_done=0, at="t1")
    s.insert_verified_attempt(solution_digest="sha256:s", secret_fingerprint=FP,
                              evaluator_image=IMG, arena_major=1,
                              verifier_token_fingerprint=TOKFP,
                              status="succeeded", failure_kind=None, message=None,
                              identities_done=73, at="t2")
    latest = s.latest_verified_attempt("sha256:s", secret_fingerprint=FP,
                                      arena_major=1)
    assert latest["status"] == "succeeded" and latest["identities_done"] == 73
    assert s.latest_verified_attempt("sha256:none", secret_fingerprint=FP,
                                    arena_major=1) is None
