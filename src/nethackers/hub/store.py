"""Hub SQLite store (M2a Task 5): the thin data layer over solutions,
atoms, lineage (+ the derived-view tables Tasks 7-8 populate).
Pure stdlib ``sqlite3`` -- no NLE, no Docker, no network.

Schema and method contracts are exactly per ``task-5-context.md``, as
amended by Task A3: the atoms table's dedup key is now
``UNIQUE(solution_digest, identity, seed)`` -- ``objective_digest`` is gone
from both ``atoms`` and ``baseline_atoms`` (after random/all's retirement,
Task A1, every identity has exactly one canonical objective, so ``identity``
alone is the key). The vestigial write-only ``objectives`` catalog table
(nothing ever read it) is dropped too -- ``init_schema`` sheds it via
``_migrate_drop_objectives_table``; the catalog now lives only in memory
(``hub.objectives.CATALOG``). ``evidence_digest``/``horizon`` (spec Sec5's
atoms columns) are omitted entirely: they aren't on ``Atom``, and aren't
needed for M2a reads (``horizon`` is derivable via the catalog's
``max_steps``). Parked for M2b if provenance/verification ever needs them.

This module is a thin data layer only: ``init_schema()`` provisions the
derived-view tables (``attainment``, ``attainment_holders``) but nothing
here ever writes to them -- Tasks 7-8 own that logic. ``elite_pool`` (Task
8's materialized top-k) is DROPPED by ``_migrate_drop_elite_pool``: Part 2
of the hub API redesign made ``/elites`` a live query straight over
``atoms`` instead, so there is nothing left to store or migrate into for
it.

``init_schema()`` also migrates a legacy (pre-A3) ``atoms``/``baseline_atoms``
still carrying ``objective_digest`` to the identity-keyed shape (Task A4,
``_migrate_drop_objective_digest``) -- a no-op on a fresh or
already-migrated DB.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, NamedTuple

from nethackers.arena_version import major_for
from nethackers.contracts.models import Atom
from nethackers.hub.ids import program_id

logger = logging.getLogger(__name__)

# The three verified tables' DDL, pulled out of _SCHEMA below and named so
# _migrate_add_arena_major can recreate exactly ONE renamed-away table at a
# time via a plain conn.execute() (see that function). conn.executescript()
# -- used for _SCHEMA as a whole everywhere else -- always issues an
# implicit COMMIT before it runs, which would silently end the migration's
# own explicit transaction and reopen the very stranded-``_old``-table
# failure mode that transaction exists to prevent.
_VERIFIED_ATOMS_DDL = """
CREATE TABLE IF NOT EXISTS verified_atoms (
    solution_digest TEXT NOT NULL,
    owner TEXT NOT NULL,
    tier TEXT NOT NULL,
    identity TEXT NOT NULL,
    seed INTEGER NOT NULL,
    progression REAL NOT NULL,
    milestone TEXT,
    ascended INTEGER NOT NULL,
    status TEXT NOT NULL,
    turns INTEGER NOT NULL,
    steps INTEGER NOT NULL,
    evaluator_image TEXT NOT NULL,
    secret_fingerprint TEXT NOT NULL,
    verifier_token_fingerprint TEXT NOT NULL,
    arena_major INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(solution_digest, identity, seed, secret_fingerprint, arena_major)
);
"""
_VERIFIED_BASELINE_ATOMS_DDL = """
CREATE TABLE IF NOT EXISTS verified_baseline_atoms (
    solution_digest TEXT NOT NULL,
    owner TEXT NOT NULL,
    tier TEXT NOT NULL,
    identity TEXT NOT NULL,
    seed INTEGER NOT NULL,
    progression REAL NOT NULL,
    milestone TEXT,
    ascended INTEGER NOT NULL,
    status TEXT NOT NULL,
    turns INTEGER NOT NULL,
    steps INTEGER NOT NULL,
    evaluator_image TEXT NOT NULL,
    secret_fingerprint TEXT NOT NULL,
    verifier_token_fingerprint TEXT NOT NULL,
    arena_major INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(identity, seed, secret_fingerprint, arena_major)
);
"""
_VERIFIED_ATTEMPTS_DDL = """
CREATE TABLE IF NOT EXISTS verified_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    solution_digest TEXT NOT NULL,
    secret_fingerprint TEXT NOT NULL,
    evaluator_image TEXT NOT NULL,
    arena_major INTEGER NOT NULL,
    verifier_token_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    failure_kind TEXT,
    message TEXT,
    identities_done INTEGER NOT NULL,
    at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Keyed by table name so _migrate_add_arena_major can look up exactly the
# one CREATE TABLE statement it needs after renaming that table away.
_VERIFIED_TABLE_DDL: dict[str, str] = {
    "verified_atoms": _VERIFIED_ATOMS_DDL,
    "verified_baseline_atoms": _VERIFIED_BASELINE_ATOMS_DDL,
    "verified_attempts": _VERIFIED_ATTEMPTS_DDL,
}

# The PUBLIC (self-reported) tables' DDL, pulled out of _SCHEMA below for
# exactly the reason the verified three above were: Store.genesis() recreates
# ONE renamed-away table at a time via a plain conn.execute(), because
# conn.executescript() would COMMIT its transaction out from under it.
#
# These carry no leading newline, unlike the verified three, purely so the
# f-string below reproduces the original schema text byte for byte; sqlite
# ignores leading whitespace either way.
_SOLUTIONS_DDL = """CREATE TABLE IF NOT EXISTS solutions (
    digest TEXT PRIMARY KEY,
    repo TEXT, commit_sha TEXT, owner TEXT, root TEXT, entrypoint TEXT,
    registered_at TEXT
);
"""
_ATOMS_DDL = """CREATE TABLE IF NOT EXISTS atoms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    solution_digest TEXT NOT NULL REFERENCES solutions(digest),
    owner TEXT NOT NULL, tier TEXT NOT NULL, identity TEXT NOT NULL,
    seed INTEGER NOT NULL, progression REAL NOT NULL, milestone TEXT,
    ascended INTEGER NOT NULL, status TEXT NOT NULL,
    turns INTEGER NOT NULL, steps INTEGER NOT NULL, evaluator_image TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(solution_digest, identity, seed)
);
"""
_BASELINE_ATOMS_DDL = """CREATE TABLE IF NOT EXISTS baseline_atoms (
    solution_digest TEXT NOT NULL,
    owner TEXT NOT NULL,
    tier TEXT NOT NULL,
    identity TEXT NOT NULL,
    seed INTEGER NOT NULL,
    progression REAL NOT NULL,
    milestone TEXT,
    ascended INTEGER NOT NULL,
    status TEXT NOT NULL,
    turns INTEGER NOT NULL,
    steps INTEGER NOT NULL,
    evaluator_image TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""
_LINEAGE_DDL = """CREATE TABLE IF NOT EXISTS lineage (
    child_digest TEXT NOT NULL REFERENCES solutions(digest),
    parent_digest TEXT NOT NULL,         -- may be an external/base solution: NO FK
    kind TEXT NOT NULL CHECK(kind IN ('parent','influence')),
    PRIMARY KEY(child_digest, parent_digest, kind)
);
"""
# Named for symmetry only: poll_votes is deliberately ABSENT from
# _PUBLIC_TABLE_DDL. The prophecy poll has nothing to do with the arena, so
# genesis must not archive it.
_POLL_VOTES_DDL = """CREATE TABLE IF NOT EXISTS poll_votes (
    voter_id   TEXT PRIMARY KEY,           -- one prophecy per browser
    method     TEXT NOT NULL,
    timeline   TEXT NOT NULL,
    roles      TEXT NOT NULL DEFAULT '[]', -- JSON array of role keys
    xp         TEXT,                        -- nullable
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""
_ATTAINMENT_DDL = """CREATE TABLE IF NOT EXISTS attainment (
    identity TEXT NOT NULL, milestone TEXT NOT NULL,
    first_solution TEXT NOT NULL, first_owner TEXT NOT NULL, first_at TEXT NOT NULL,
    PRIMARY KEY(identity, milestone)
);
"""
_ATTAINMENT_HOLDERS_DDL = """CREATE TABLE IF NOT EXISTS attainment_holders (
    identity TEXT NOT NULL, milestone TEXT NOT NULL,
    solution_digest TEXT NOT NULL, owner TEXT NOT NULL, reached_at TEXT NOT NULL,
    PRIMARY KEY(identity, milestone, solution_digest)
);
"""

# Keyed by table name so genesis() can look up exactly the one CREATE TABLE
# statement it needs after renaming that table away.
#
# INSERTION ORDER IS LOAD-BEARING: ``solutions`` must be renamed and recreated
# FIRST. sqlite's ALTER TABLE ... RENAME TO rewrites the REFERENCES clauses of
# OTHER tables when PRAGMA foreign_keys is ON (it is -- see Store._conn), so
# renaming ``solutions`` repoints ``atoms``/``lineage`` at ``solutions_v1``.
# Doing it first means the archive ends up self-consistent (atoms_v1 ->
# solutions_v1) and each freshly recreated child binds to the fresh
# ``solutions``. Renaming a child first would instead leave the fresh, live
# ``atoms`` pointing its foreign key at the ARCHIVE.
_PUBLIC_TABLE_DDL: dict[str, str] = {
    "solutions": _SOLUTIONS_DDL,
    "atoms": _ATOMS_DDL,
    "baseline_atoms": _BASELINE_ATOMS_DDL,
    "lineage": _LINEAGE_DDL,
    "attainment": _ATTAINMENT_DDL,
    "attainment_holders": _ATTAINMENT_HOLDERS_DDL,
}

# The whole DDL (task-5-context.md), verbatim -- composed from the per-table
# constants above rather than duplicating their text, so the two can never
# drift. CREATE TABLE IF NOT EXISTS throughout makes init_schema() idempotent.
_SCHEMA = (
    f"\n{_SOLUTIONS_DDL}{_ATOMS_DDL}{_BASELINE_ATOMS_DDL}"
    f"{_VERIFIED_ATOMS_DDL}{_VERIFIED_BASELINE_ATOMS_DDL}{_VERIFIED_ATTEMPTS_DDL}\n"
    f"{_LINEAGE_DDL}{_POLL_VOTES_DDL}"
    "-- derived views (schema only here; Tasks 7-8 populate)\n"
    f"{_ATTAINMENT_DDL}{_ATTAINMENT_HOLDERS_DDL}"
)

_SIDEBAR_COUNTERS_DDL = """
CREATE TABLE IF NOT EXISTS sidebar_counters (
    metric TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0,
    cached_revision INTEGER,
    scope TEXT,
    value INTEGER,
    refreshed_at REAL NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0
)
"""


def _init_homepage_snapshots(conn: sqlite3.Connection) -> None:
    # Both views depend on the same scores, baseline and program metadata.
    # Keep the existing revision counters on upgrade, but add owner changes
    # to the solutions trigger: frontier winners use solutions.owner.
    if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger'
                       AND name='recognition_solutions_update'
                       AND instr(sql, 'OLD.owner') = 0""").fetchone():
        conn.execute("DROP TRIGGER recognition_solutions_update")
    conn.execute("""CREATE TABLE IF NOT EXISTS recognition_revisions (
        tier TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0
    )""")
    snapshots = ("recognition_snapshots", "frontier_snapshots")
    for table in snapshots:
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            tier TEXT PRIMARY KEY, scope TEXT, revision INTEGER NOT NULL DEFAULT -1, payload TEXT
        )""")
    for name in ("self-reported", "verified"):
        conn.execute("INSERT OR IGNORE INTO recognition_revisions(tier) VALUES (?)", (name,))
        for table in snapshots:
            conn.execute(f"INSERT OR IGNORE INTO {table}(tier) VALUES (?)", (name,))

    # Genesis moves the public tables AND their triggers to the archive. Clear
    # both snapshots (verified also joins solutions) and fence out old replays.
    if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='trigger'
                       AND name='recognition_atoms_insert' AND tbl_name <> 'atoms'""").fetchone():
        conn.execute("UPDATE recognition_revisions SET revision = revision + 1")
        for table in snapshots:
            conn.execute(f"""UPDATE {table} SET scope=NULL, payload=NULL,
                revision=(SELECT revision FROM recognition_revisions r
                          WHERE r.tier={table}.tier)""")
        for table in ("atoms", "baseline_atoms", "solutions"):
            for event in ("insert", "delete", "update"):
                conn.execute(f"DROP TRIGGER IF EXISTS recognition_{table}_{event}")

    for table, tier in (("atoms", "self-reported"), ("baseline_atoms", "self-reported"),
                        ("verified_atoms", "verified"), ("verified_baseline_atoms", "verified"),
                        ("solutions", None)):
        where = f"WHERE tier = '{tier}'" if tier else ""
        for event in ("insert", "delete", "update"):
            when = ""
            if table == "solutions":
                # New registrations have no scores yet. Only replay tiers
                # whose join to a previously scored program could change.
                digests = {"insert": "NEW.digest", "delete": "OLD.digest",
                           "update": "OLD.digest, NEW.digest"}[event]
                where = f"""WHERE (tier='self-reported' AND EXISTS (
                    SELECT 1 FROM atoms WHERE solution_digest IN ({digests})
                )) OR (tier='verified' AND EXISTS (
                    SELECT 1 FROM verified_atoms WHERE solution_digest IN ({digests})
                ))"""
                if event == "update":
                    when = "WHEN " + " OR ".join(
                        f"OLD.{col} IS NOT NEW.{col}"
                        for col in ("digest", "repo", "commit_sha", "registered_at", "owner")
                    )
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS recognition_{table}_{event}
                AFTER {event} ON {table} {when} BEGIN
                    UPDATE recognition_revisions SET revision = revision + 1 {where};
                END""")


def _init_public_atom_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_atoms_owner ON atoms(owner)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_atoms_board ON atoms(identity)"
                 " WHERE identity <> ''")


def _init_sidebar_counters(conn: sqlite3.Connection) -> None:
    """Track changes even when another worker or a rolled-back hub writes the DB."""
    conn.execute(_SIDEBAR_COUNTERS_DDL)
    conn.execute(
        "INSERT OR IGNORE INTO sidebar_counters(metric) VALUES ('ascensions'), ('verified')"
    )
    # Genesis renames atoms and SQLite carries its triggers to the archive.
    # Reattach after a reset by this hub or by an older binary during rollback.
    archived = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'sidebar_ascensions_insert' AND tbl_name <> 'atoms'"
    ).fetchone()
    if archived:
        for event in ("insert", "delete", "update"):
            conn.execute(f"DROP TRIGGER IF EXISTS sidebar_ascensions_{event}")
        conn.execute("""
            UPDATE sidebar_counters
            SET revision = revision + 1, cached_revision = NULL, value = NULL, lease_until = 0
            WHERE metric = 'ascensions'
        """)
    for metric, table, predicates in (
        ("ascensions", "atoms", ("NEW.ascended = 1", "OLD.ascended = 1",
                                "(NEW.ascended = 1) != (OLD.ascended = 1)")),
        ("verified", "verified_atoms", ("1", "1", "1")),
    ):
        for event, when in zip(("INSERT", "DELETE", "UPDATE"), predicates, strict=True):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS sidebar_{metric}_{event.lower()}
                AFTER {event} ON {table} WHEN {when}
                BEGIN
                    UPDATE sidebar_counters SET revision = revision + 1 WHERE metric = '{metric}';
                END
            """)

_SOLUTION_COLUMNS: tuple[str, ...] = (
    "digest", "repo", "commit_sha", "owner", "root", "entrypoint", "registered_at",
)

# The 12 Atom columns, in Atom's declared field order. insert_atoms and
# iter_atoms both key off this single list so the SQL column order and
# Atom.to_dict()/from_dict() can never drift apart.
_ATOM_COLUMNS: tuple[str, ...] = (
    "solution_digest", "owner", "tier", "identity",
    "seed", "progression", "milestone", "ascended", "status",
    "turns", "steps", "evaluator_image",
)

_INSERT_ATOM_SQL = "INSERT OR IGNORE INTO atoms ({}) VALUES ({})".format(
    ", ".join(_ATOM_COLUMNS), ", ".join("?" for _ in _ATOM_COLUMNS)
)
_SELECT_ATOM_COLUMNS_SQL = ", ".join(_ATOM_COLUMNS)

# iter_atoms(**filters) whitelist: real atoms columns only, so an unknown
# kwarg can't silently no-op into an unfiltered scan, and only known-safe
# column names are ever spliced into the WHERE clause (values stay
# parametrized).
_ITER_ATOMS_FILTER_KEYS: frozenset[str] = frozenset(
    {
        "solution_digest", "owner", "tier", "identity",
        "seed", "ascended", "status", "milestone",
    }
)

_VERIFIED_EXTRA_COLUMNS = (
    "secret_fingerprint", "verifier_token_fingerprint", "arena_major")
_ITER_VERIFIED_FILTER_KEYS = _ITER_ATOMS_FILTER_KEYS | {
    "secret_fingerprint", "evaluator_image", "verifier_token_fingerprint",
    "arena_major",
}

_ATTEMPT_COLUMNS = ("solution_digest", "secret_fingerprint", "evaluator_image",
                    "arena_major", "verifier_token_fingerprint", "status",
                    "failure_kind", "message", "identities_done", "at")


def _migrate_drop_objective_digest(conn: sqlite3.Connection) -> None:
    """Convert a legacy ``atoms``/``baseline_atoms`` (carrying the dropped
    ``objective_digest`` column) to the identity-keyed shape via
    ``INSERT OR IGNORE ... ORDER BY rowid`` into the freshly (re)created
    table. No-op when the column is already absent (fresh or
    already-migrated DB).

    For ``atoms``, whose new shape has a real ``UNIQUE(solution_digest,
    identity, seed)`` index, this collapses any duplicate row to the
    EARLIEST (lowest ``rowid`` / insertion order). ``baseline_atoms`` has no
    such unique key in either shape (``insert_baseline_atoms`` is
    deliberately "no dedup" -- see its docstring), so nothing collides:
    every row is carried over losslessly, just minus the column.

    Ordered by ``rowid`` rather than the ``id`` column: ``atoms``' legacy
    ``id INTEGER PRIMARY KEY`` *is* its rowid (sqlite aliases the two), but
    ``baseline_atoms`` has never had an ``id`` column at all, even in its
    legacy shape -- ``rowid`` is the only insertion-order column both
    tables have.
    """
    for table in ("atoms", "baseline_atoms"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        if not cols or "objective_digest" not in cols:
            continue   # fresh/new-shape table -> nothing to migrate
        new_cols = [c for c in cols if c not in ("id", "objective_digest")]
        col_list = ", ".join(new_cols)
        with conn:
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
            conn.executescript(_SCHEMA)   # recreates the new-shape table (IF NOT EXISTS)
            conn.execute(
                f"INSERT OR IGNORE INTO {table} ({col_list}) "
                f"SELECT {col_list} FROM {table}_old ORDER BY rowid"
            )
            conn.execute(f"DROP TABLE {table}_old")


def _migrate_drop_objectives_table(conn: sqlite3.Connection) -> None:
    """Drop the legacy write-only ``objectives`` table. After random/all's
    retirement + identity-keying, every identity has exactly one canonical
    objective (held in the in-memory ``CATALOG``), atoms key on ``identity``,
    and nothing reads this table -- it is pure vestige. ``IF EXISTS`` makes
    this a no-op on a fresh or already-migrated DB."""
    conn.execute("DROP TABLE IF EXISTS objectives")
    conn.commit()


def _migrate_drop_elite_pool(conn: sqlite3.Connection) -> None:
    """Drop the legacy materialized ``elite_pool`` table. Part 2 of the hub
    API redesign made ``/elites`` a live query straight over ``atoms``
    (``views.elites.read_elites``) -- nothing writes ``elite_pool`` any
    more, so an existing DB just sheds it. ``IF EXISTS`` makes this a no-op
    on a fresh or already-migrated DB."""
    conn.execute("DROP TABLE IF EXISTS elite_pool")
    conn.commit()


def _migrate_add_program_id(conn: sqlite3.Connection) -> None:
    """Additively add the indexed ``program_id`` column and backfill every
    row by pure function of its ``digest`` (which is the ``repo@commit``
    reference). Idempotent: the ADD is guarded on the column's absence and
    the backfill only touches rows still NULL, so re-running init_schema is
    a no-op once every row is stamped. sqlite has no sha256(), so the
    backfill runs in Python."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(solutions)")]
    if "program_id" not in cols:
        conn.execute("ALTER TABLE solutions ADD COLUMN program_id TEXT")
    rows = conn.execute(
        "SELECT digest FROM solutions WHERE program_id IS NULL").fetchall()
    for (digest,) in rows:
        conn.execute("UPDATE solutions SET program_id = ? WHERE digest = ?",
                     (program_id(digest), digest))
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_solutions_program_id"
        " ON solutions(program_id)")
    conn.commit()


def _restore_program_id_shape(conn: sqlite3.Connection) -> None:
    """Re-apply to a freshly recreated ``solutions`` what
    ``_migrate_add_program_id`` applies to a legacy one. Takes no transaction of
    its own -- ``Store.genesis``, its only caller, owns one.

    ``_SCHEMA``'s ``solutions`` DDL is NOT the whole live shape: ``program_id``
    and its unique index are added additively, AFTER the CREATE, by
    ``_migrate_add_program_id``. Recreating the table from ``_PUBLIC_TABLE_DDL``
    alone therefore yields a ``solutions`` that ``upsert_solution`` cannot
    insert into at all (``table solutions has no column named program_id``):
    registration would break for every contributor the moment genesis
    committed. No backfill is needed here, unlike in the migration proper --
    the table genesis hands over is empty by construction.

    The index needs the same care for a quieter reason. ``ALTER TABLE ... RENAME
    TO`` carries a table's indexes across UNDER THEIR OWN NAMES, so
    ``idx_solutions_program_id`` follows the rows onto ``solutions_v1`` and the
    canonical name is taken. ``_migrate_add_program_id``'s ``CREATE UNIQUE INDEX
    IF NOT EXISTS`` would then silently no-op at every subsequent boot, and the
    live table would lose its uniqueness guarantee for good. Freeing the name,
    and handing the archive its index back as ``idx_solutions_v1_program_id``,
    leaves both tables indexed -- dropping an index moves no rows, so I8 holds.
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(solutions)")]
    if "program_id" not in cols:
        conn.execute("ALTER TABLE solutions ADD COLUMN program_id TEXT")
    conn.execute("DROP INDEX IF EXISTS idx_solutions_program_id")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_solutions_v1_program_id"
                 " ON solutions_v1(program_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_solutions_program_id"
                 " ON solutions(program_id)")


class _ArenaMajorCounts(NamedTuple):
    """What ``_migrate_add_arena_major`` could not carry over, by kind.

    Two different things, deliberately counted apart: ``dropped`` rows lost a
    collision to an equivalent row that is still present, while ``skipped``
    rows are gone outright. Both are reported so ``init_schema`` can log them
    distinctly and a test can assert on either.
    """

    dropped: int
    skipped: int


def _migrate_add_arena_major(conn: sqlite3.Connection) -> _ArenaMajorCounts:
    """Re-key the three verified tables from ``evaluator_image`` onto
    ``arena_major``, backfilling the major from each row's own digest.
    Returns what it could not carry over (``_ArenaMajorCounts``); the caller,
    currently only ``init_schema``, is expected to surface both non-zero
    counts -- see its call site. No-op (all-zero counts) on a fresh or
    already-migrated DB.

    Rename-and-copy rather than ``ALTER TABLE ADD COLUMN``: sqlite cannot add
    a NOT NULL column without a default to a non-empty table, and cannot alter
    a UNIQUE constraint at all. Same shape as
    ``_migrate_drop_objective_digest``, but EVERYTHING this function does to a
    table -- its stranded-``_old`` check, its shape guard, its ``SELECT`` of
    the rows, and then the rename, recreate, backfill and drop -- runs inside
    ONE EXPLICIT transaction (``BEGIN IMMEDIATE`` ... ``with conn:``'s
    implicit commit/rollback), rather than relying on ``with conn:`` alone:
    sqlite3's default implicit transaction handling never opens a transaction
    for a bare DDL statement (``ALTER TABLE`` / ``CREATE TABLE`` / ``DROP
    TABLE``), and ``executescript()`` -- used everywhere else in this module
    for ``_SCHEMA`` as a whole -- unconditionally COMMITs any open transaction
    before it runs. Combined, those two facts meant an earlier version's
    rename and its empty recreated table were ALREADY DURABLE before the
    insert loop even started, so a failure partway through the loop (disk
    full, ``database is locked``, a killed process) rolled back only the
    inserts, leaving the original data stranded in ``{table}_old`` behind a
    NEW, EMPTY ``{table}`` that already has the ``arena_major`` column --
    which the guard below reads as "already migrated" and will happily skip
    forever. Explicitly opening the transaction first (and recreating with a
    single ``conn.execute(_VERIFIED_TABLE_DDL[table])`` rather than
    ``executescript``, so nothing commits early) makes the whole per-table
    sequence atomic: any raise anywhere in it leaves that table exactly as it
    was found, under its original name, with nothing renamed or dropped.

    The guard and the ``SELECT`` are inside that transaction for a SECOND,
    independent reason: production runs N of these CONCURRENTLY. ``hub/server``
    forks one uvicorn worker PROCESS per core, each of which calls
    ``init_schema()``, so on the 4-vCPU hub four processes enter this function
    at once. With the guard outside, worker B could read the pre-migration
    shape and snapshot the rows, block on A's write lock, and then -- after A
    had committed a correct migration, and after a ``/verify`` POST had landed
    on the socket the parent bound before forking -- rename A's already-
    migrated table away, re-insert its own stale snapshot, and drop A's table,
    destroying any row written in between. Reading the shape only after
    ``BEGIN IMMEDIATE`` closes that window: B re-reads under the write lock,
    sees ``arena_major``, and no-ops. (``continue`` inside the ``with`` simply
    commits an empty transaction.)

    Rows are carried over in ``rowid`` order through ``INSERT OR IGNORE``, so
    when pooling two digests into one major collides a cell, the EARLIEST row
    wins -- arbitrary but deterministic, and harmless given the two digests are
    declared to score alike (design D7).

    **An unclassified digest is handled by what the row IS.** For
    ``verified_atoms`` and ``verified_baseline_atoms`` it raises: those rows
    are scored data, and storing one under a guessed major would silently
    place it on a board it was never measured for (design invariant I2). For
    ``verified_attempts`` the row is SKIPPED, counted and logged instead --
    never a boot failure. That table is an audit record, not scored data, and
    unlike the other two it never had an admission check: until this branch
    ``record_attempt`` stored whatever ``evaluator_image`` the caller sent, and
    ``eval/runner.py``'s ``_default_image_digest`` legitimately falls back to a
    bare image Id (``sha256:...`` with no ``@``) that ``major_for`` can never
    classify, no matter what is added to the map. Since ``init_schema`` runs in
    every uvicorn worker at boot, raising on one of those would wedge the whole
    hub over a row nothing scores.
    """
    dropped = 0
    skipped = 0
    for table in ("verified_atoms", "verified_baseline_atoms", "verified_attempts"):
        old_name = f"{table}_old"
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            stranded = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (old_name,),
            ).fetchone()
            if stranded:
                raise RuntimeError(
                    f"{old_name} already exists -- a previous arena_major "
                    f"migration attempt on {table} did not finish cleanly. "
                    f"Refusing to guess whether {table} already holds every row "
                    f"from it; inspect {old_name} by hand before retrying."
                )

            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            if not cols or "arena_major" in cols:
                continue   # fresh or already-migrated -> nothing to do
            carried = [c for c in cols if c != "id"]
            col_list = ", ".join(carried)
            rows = conn.execute(
                f"SELECT {col_list} FROM {table} ORDER BY rowid").fetchall()

            image_at = carried.index("evaluator_image")
            classified: list[tuple[tuple[Any, ...], int]] = []
            unclassifiable: list[str] = []
            for row in rows:
                major = major_for(row[image_at])
                if major is not None:
                    classified.append((row, major))
                elif table == "verified_attempts":
                    unclassifiable.append(row[image_at])
                else:
                    raise ValueError(
                        f"{table} holds an unclassified evaluator_image "
                        f"{row[image_at]!r}: it is absent from "
                        f"ARENA_MAJOR_BY_DIGEST, so this row has no arena "
                        f"major and the migration refuses to guess one "
                        f"(design invariant I2). THE HUB WILL NOT START until "
                        f"this is resolved -- classify the digest in "
                        f"src/nethackers/arena_version.py (deciding whether it "
                        f"scores like the current major or starts a new one) "
                        f"and redeploy."
                    )
            if unclassifiable:
                skipped += len(unclassifiable)
                # The count alone cannot tell an operator what to classify, so
                # name the distinct images too -- capped, because a sustained
                # misconfiguration could otherwise put thousands of identical
                # refs into one log line.
                distinct = sorted(set(unclassifiable))
                logger.warning(
                    "arena_major migration skipped %d %s row(s) whose "
                    "evaluator_image is unclassified (audit records, not "
                    "scored data -- dropping them cannot move a board); "
                    "distinct image(s): %s",
                    len(unclassifiable), table,
                    ", ".join(distinct[:5]) + (" ..." if len(distinct) > 5 else ""),
                )

            insert_cols = ", ".join([*carried, "arena_major"])
            placeholders = ", ".join("?" for _ in range(len(carried) + 1))
            conn.execute(f"ALTER TABLE {table} RENAME TO {old_name}")
            conn.execute(_VERIFIED_TABLE_DDL[table])   # this table only, not executescript
            for row, major in classified:
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO {table} ({insert_cols}) "
                    f"VALUES ({placeholders})",
                    (*row, major),
                )
                dropped += 1 - cur.rowcount
            conn.execute(f"DROP TABLE {old_name}")
    return _ArenaMajorCounts(dropped=dropped, skipped=skipped)


class Store:
    """A sqlite3 data layer over the hub's schema, with ONE CONNECTION PER
    THREAD.

    It used to hold a single connection shared by every caller. FastAPI runs
    this package's sync (``def``) handlers in a worker threadpool, so that
    connection was used concurrently by many threads -- and ``sqlite3``
    caches prepared statements *per connection*, so two threads running the
    same SQL got the same statement object and clobbered each other's
    results. In practice that surfaced as ``fetchone()`` returning ``None``
    for a ``SELECT COUNT(*)`` (``read_stats`` crashing with ``'NoneType' is
    not subscriptable``), short ``zip()``s, and ``InterfaceError: bad
    parameter or other API misuse``. It needed no load to trigger: the
    website's boot fans out four parallel requests, so a single visitor
    could race it.

    Every connection is therefore thread-local and created on first use in
    that thread. Callers are unaffected: transactions here are always
    ``with self._conn:`` *within one method call*, and a request is served
    on one thread, so no transaction ever spans threads. The threadpool is
    bounded, so the number of connections is too.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._local = threading.local()
        self._observer: sqlite3.Connection | None = None
        self._observer_lock = threading.Lock()

    def data_version(self) -> int:
        """Change token for this store, including commits by other workers.

        SQLite's data_version is comparable only on the same connection and
        excludes that connection's own commits. Keep one serialized observer
        separate from all the thread-local readers and writers.
        """
        with self._observer_lock:
            if self._observer is None:
                self._observer = sqlite3.connect(self._db_path, check_same_thread=False)
            return int(self._observer.execute("PRAGMA data_version").fetchone()[0])

    @property
    def _conn(self) -> sqlite3.Connection:
        """This thread's connection, opened (and PRAGMA'd) on first use.

        ``journal_mode=WAL`` matters now that there are concurrent
        connections: under the default rollback journal a writer locks out
        every reader, so one ``/register`` would stall the whole site.
        ``busy_timeout`` makes a contended write wait rather than raise
        ``SQLITE_BUSY`` immediately."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            # sqlite defaults foreign keys OFF, and it's a per-connection
            # setting -- required for insert_atoms' FK integrity behavior.
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            self._local.conn = conn
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        """This thread's live connection (PRAGMAs already set) -- the seam
        the derived views (Tasks 7-9) use to own their own SQL against the
        ``attainment``/``attainment_holders`` tables (plus the live
        ``/elites`` query straight over ``atoms``)."""
        return self._conn

    def init_schema(self) -> None:
        # A peer worker may spend several seconds indexing millions of rows.
        # Allow that at startup only, never on a visitor's writes.
        conn = self._conn
        previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            conn.execute("PRAGMA busy_timeout = 45000")
            self._init_schema()
        finally:
            conn.execute(f"PRAGMA busy_timeout = {previous}")

    def _init_schema(self) -> None:
        """Create every table (idempotent) -- including the derived-view
        tables, which Tasks 7-8 populate, not this class. Then migrate a
        legacy ``atoms``/``baseline_atoms`` (still carrying the dropped
        ``objective_digest`` column) to the identity-keyed shape -- a no-op
        on a fresh or already-migrated DB (Task A4) -- and drop the legacy
        ``elite_pool`` table (Part 2: ``/elites`` is now a live query, so an
        existing DB just sheds it; also a no-op once already dropped).
        Finally re-key the three verified tables from ``evaluator_image``
        onto ``arena_major``, backfilling each row's major from its own
        digest (again a no-op on a fresh or already-migrated DB). That last
        migration loses rows two ways, and both are logged at WARNING rather
        than silently discarded, since this runs once, unattended, over
        irreplaceable evaluation data: it can pool rows that collide once
        re-keyed, dropping the later duplicate, and it skips
        ``verified_attempts`` rows whose image cannot be classified at all
        (see ``_migrate_add_arena_major`` for why those are skipped rather
        than fatal)."""
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        _migrate_drop_objective_digest(self._conn)
        _migrate_drop_objectives_table(self._conn)
        _migrate_add_program_id(self._conn)
        _migrate_drop_elite_pool(self._conn)
        counts = _migrate_add_arena_major(self._conn)
        if counts.dropped:
            logger.warning(
                "arena_major migration pooled %d verified row(s) as "
                "duplicates once re-keyed off evaluator_image", counts.dropped,
            )
        if counts.skipped:
            logger.warning(
                "arena_major migration skipped %d verified_attempts row(s) "
                "whose evaluator_image is unclassified", counts.skipped,
            )
        # The arena-major migration can rebuild verified_attempts, so this
        # index must be created after it (including on existing hubs).
        with self._conn:
            self._conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_verified_attempts_latest
                ON verified_attempts(solution_digest, secret_fingerprint, arena_major, id DESC)
            """)
            # Replace 0.37.16's unrestricted indexes. Only board_page supplies
            # the partial predicate: full-grid GROUP BY queries must not use
            # identity seeks and spill millions of rows into temporary storage.
            self._conn.execute("DROP INDEX IF EXISTS idx_verified_atoms_identity")
            self._conn.execute("DROP INDEX IF EXISTS idx_atoms_identity")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_verified_atoms_board ON verified_atoms(identity)"
                " WHERE identity <> ''"
            )
            _init_public_atom_indexes(self._conn)
            _init_sidebar_counters(self._conn)
            _init_homepage_snapshots(self._conn)

    def genesis(self) -> dict[str, int]:
        """Archive the live PUBLIC tables and recreate them empty.

        The self-reported half of the arena-major-2 reset (design 2026-09-14,
        D3/D12, Sec 5.5). Scores measured before it were produced on mixed CPU
        architectures and are not comparable with anything measured after it.
        The verified tables are deliberately untouched: invariant I4 already
        makes old-major verified rows unreachable the moment ``ARENA_MAJOR`` is
        bumped, with no migration at all. ``poll_votes`` is unrelated.

        Archives; never deletes (I8). Idempotent (I8): guarded on the PRESENCE
        OF THE ARCHIVE, not on ``ARENA_MAJOR``, so a deploy that rolls back and
        redeploys cannot re-fire it and empty a board that has since refilled.
        Returns ``{table: rows_archived}``, empty on a no-op.

        Transaction handling follows ``_migrate_add_arena_major``'s hard-won
        shape (see its docstring). Two rules, both load-bearing. ``BEGIN
        IMMEDIATE`` is explicit because sqlite3 never opens a transaction for a
        bare DDL statement (``ALTER TABLE`` / ``CREATE TABLE``). And the
        recreate is a per-table ``conn.execute(_PUBLIC_TABLE_DDL[t])`` rather
        than ``conn.executescript(_SCHEMA)``, because ``executescript``
        unconditionally COMMITs any open transaction before it runs: using it
        here would make the renames durable ahead of the recreate, so a failure
        partway through would strand every public row behind a table that
        already looks migrated to the guard below.

        The guard is INSIDE the transaction for a second, independent reason:
        ``hub/server`` forks one uvicorn worker per core and, although genesis
        is an explicit one-shot command (D12), it runs against a live hub.
        Reading the guard only after ``BEGIN IMMEDIATE`` -- that is, under the
        write lock -- means a concurrent caller re-reads, sees the archive, and
        no-ops rather than archiving the archive.
        """
        conn = self._conn
        counts: dict[str, int] = {}
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            already = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                ("atoms_v1",),
            ).fetchone()
            if already is not None:
                logger.info("genesis: already applied, nothing to do")
                return {}
            for table, ddl in _PUBLIC_TABLE_DDL.items():
                counts[table] = conn.execute(
                    f"SELECT count(*) FROM {table}").fetchone()[0]
                conn.execute(f"ALTER TABLE {table} RENAME TO {table}_v1")
                conn.execute(ddl)
            _restore_program_id_shape(conn)
            # SQLite moved the indexes to atoms_v1 along with the table.
            conn.execute("DROP INDEX IF EXISTS idx_atoms_owner")
            conn.execute("DROP INDEX IF EXISTS idx_atoms_board")
            _init_public_atom_indexes(conn)
            _init_sidebar_counters(conn)
            _init_homepage_snapshots(conn)
        logger.info("genesis: archived %s", counts)
        return counts

    def has_archive(self) -> bool:
        """Whether ``genesis`` has run on this database -- that is, whether an
        earlier epoch's public rows are parked in the ``*_v1`` tables.

        The agent brief states the reset from this rather than from a
        timestamp: ``genesis`` records no time and has already run in
        production, so a column added now would be NULL exactly where it
        matters (design 2026-09-16, D7). Probes ``solutions_v1``, the archive
        of the table whose emptiness is the thing needing an explanation.
        """
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='solutions_v1'"
        ).fetchone()
        return row is not None

    def upsert_solution(
        self,
        digest: str,
        *,
        repo: str,
        commit_sha: str,
        owner: str,
        root: str,
        entrypoint: str,
        registered_at: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO solutions
                (digest, repo, commit_sha, owner, root, entrypoint, registered_at, program_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(digest) DO UPDATE SET
                repo = excluded.repo,
                commit_sha = excluded.commit_sha,
                owner = excluded.owner,
                root = excluded.root,
                entrypoint = excluded.entrypoint,
                registered_at = excluded.registered_at,
                program_id = excluded.program_id
            """,
            (digest, repo, commit_sha, owner, root, entrypoint, registered_at, program_id(digest)),
        )
        self._conn.commit()

    def get_solution(self, digest: str) -> dict[str, Any] | None:
        columns_sql = ", ".join(_SOLUTION_COLUMNS)
        cur = self._conn.execute(
            f"SELECT {columns_sql} FROM solutions WHERE digest = ?", (digest,)
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(zip(_SOLUTION_COLUMNS, row, strict=True))

    def digest_for_program_id(self, program_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT digest FROM solutions WHERE program_id = ?", (program_id,)).fetchone()
        return row[0] if row is not None else None

    def iter_solutions(self) -> list[dict[str, Any]]:
        """Every registered solution, as ``{digest, repo, commit_sha}`` --
        the source Task 7's ``verify_candidates`` scans to find programs
        still lacking full verified coverage."""
        rows = self._conn.execute("SELECT digest, repo, commit_sha FROM solutions").fetchall()
        return [{"digest": d, "repo": r, "commit_sha": c} for d, r, c in rows]

    def random_owners(self, n: int) -> list[str]:
        """Up to ``n`` random distinct hacker handles -- the ``owner``s in
        ``atoms`` (real *scored* submissions), the SAME source the leaderboard's
        ``hacker_board`` reads. That is what keeps it honest without an allowlist:
        the AutoAscend baseline lives in the isolated ``baseline_atoms`` table,
        and any seed/root that sits only in ``solutions`` was never scored into
        ``atoms`` -- so neither can appear. Cheap: a distinct-owner sample."""
        if n <= 0:
            return []
        # Seek directly past each handle's entire run of atoms in idx_atoms_owner.
        # Randomize the distinct names, not the atoms (which would weight prolific owners).
        rows = self._conn.execute(
            """WITH RECURSIVE names(owner) AS (
                   SELECT MIN(owner) FROM atoms WHERE owner > ''
                   UNION ALL
                   SELECT (SELECT MIN(owner) FROM atoms WHERE owner > names.owner)
                   FROM names WHERE owner IS NOT NULL
               )
               SELECT owner FROM names WHERE owner IS NOT NULL ORDER BY RANDOM() LIMIT ?""",
            (n,),
        ).fetchall()
        return [row[0] for row in rows]

    def add_lineage(self, child: str, parent: str, kind: str) -> None:
        """``kind`` must be ``"parent"`` or ``"influence"`` (DB CHECK
        constraint enforces this). Idempotent: the composite primary key
        dedups a re-added ``(child, parent, kind)`` triple."""
        self._conn.execute(
            "INSERT OR IGNORE INTO lineage (child_digest, parent_digest, kind) VALUES (?, ?, ?)",
            (child, parent, kind),
        )
        self._conn.commit()

    def insert_atoms(self, atoms: list[Atom]) -> int:
        """Insert each atom, deduping on ``UNIQUE(solution_digest, identity,
        seed)``. Returns the count of rows actually inserted (0 for atoms
        that already existed). Raises ``sqlite3.IntegrityError`` if an
        atom's ``solution_digest`` doesn't reference an existing row: ``OR
        IGNORE`` suppresses the UNIQUE dedup conflict, but sqlite always
        enforces FOREIGN KEY violations as ABORT regardless of the
        statement's own conflict-resolution clause.

        Atomic per call: ``with self._conn:`` commits once, only after
        every atom in the batch has inserted (or been dedup-skipped)
        without error. If any atom raises partway through (e.g. the FK
        case above), the connection's context-manager protocol rolls back
        everything this call did and re-raises -- so a raised call never
        leaves earlier-in-this-call rows pending on the long-lived
        connection for some later, unrelated commit to flush (fix round 1:
        a trailing manual ``commit()`` with no rollback allowed exactly
        that leak).
        """
        inserted = 0
        with self._conn:
            for atom in atoms:
                values = atom.to_dict()
                cur = self._conn.execute(
                    _INSERT_ATOM_SQL, tuple(values[column] for column in _ATOM_COLUMNS)
                )
                inserted += cur.rowcount
        return inserted

    def iter_atoms(self, **filters: Any) -> list[Atom]:
        """Return atoms matching every ``column=value`` filter (AND'ed).
        ``filters`` keys must be a subset of the real atoms columns listed
        in ``_ITER_ATOMS_FILTER_KEYS`` -- an unknown key raises rather than
        being silently ignored.
        """
        unknown = sorted(set(filters) - _ITER_ATOMS_FILTER_KEYS)
        if unknown:
            raise ValueError(f"unknown iter_atoms filter key(s): {unknown}")

        sql = f"SELECT {_SELECT_ATOM_COLUMNS_SQL} FROM atoms"
        params = list(filters.values())
        if filters:
            sql += " WHERE " + " AND ".join(f"{column} = ?" for column in filters)

        rows = self._conn.execute(sql, params).fetchall()
        atoms = []
        for row in rows:
            values = dict(zip(_ATOM_COLUMNS, row, strict=True))
            values["ascended"] = bool(values["ascended"])
            atoms.append(Atom.from_dict(values))
        return atoms

    def upsert_poll_vote(
        self, voter_id: str, *, method: str, timeline: str, roles: list[str], xp: str | None
    ) -> None:
        """Insert this browser's prophecy, or replace it if the voter_id
        already voted (one prophecy per browser; re-vote is last-wins).
        created_at is preserved across replacements; roles is stored as a
        JSON array."""
        self._conn.execute(
            """
            INSERT INTO poll_votes (voter_id, method, timeline, roles, xp)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(voter_id) DO UPDATE SET
                method = excluded.method,
                timeline = excluded.timeline,
                roles = excluded.roles,
                xp = excluded.xp,
                updated_at = datetime('now')
            """,
            (voter_id, method, timeline, json.dumps(roles), xp),
        )
        self._conn.commit()

    def iter_poll_votes(self) -> list[dict[str, Any]]:
        """Every vote, anonymized (no voter_id, no timestamps) -- the read
        shape GET /poll serves and the client aggregates over."""
        rows = self._conn.execute(
            "SELECT method, timeline, roles, xp FROM poll_votes ORDER BY created_at"
        ).fetchall()
        return [
            {"method": m, "timeline": t, "roles": json.loads(r), "xp": x}
            for (m, t, r, x) in rows
        ]

    def _insert_atom_rows(self, table: str, atoms: list[Atom], *,
                          extra: tuple[Any, ...] = ()) -> int:
        """``INSERT OR IGNORE`` ``atoms`` into ``table``, appending ``extra``
        (the major/attribution columns the verified tables carry beyond
        ``_ATOM_COLUMNS``) to every row. Returns rows actually inserted --
        dedup on the table's own UNIQUE key makes a re-submit a no-op.

        ``table`` is spliced into the SQL, so it is always a module-level
        literal from this file, never caller input; values stay parametrized.
        """
        columns = _ATOM_COLUMNS + _VERIFIED_EXTRA_COLUMNS[: len(extra)]
        cols = ", ".join(columns)
        placeholders = ", ".join("?" for _ in columns)
        inserted = 0
        with self._conn:
            for atom in atoms:
                values = atom.to_dict()
                row = tuple(values[c] for c in _ATOM_COLUMNS) + extra
                cur = self._conn.execute(
                    f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({placeholders})", row
                )
                inserted += cur.rowcount
        return inserted

    def _iter_atom_rows(self, table: str, allowed: frozenset[str], fname: str,
                        filters: dict[str, Any]) -> list[Atom]:
        """Return ``table``'s rows as ``Atom``s, filtered by ``column=value``
        (AND'ed). Unknown keys raise rather than silently no-op into an
        unfiltered scan; only whitelisted column names reach the WHERE clause.
        """
        unknown = sorted(set(filters) - allowed)
        if unknown:
            raise ValueError(f"unknown {fname} filter key(s): {unknown}")

        sql = f"SELECT {_SELECT_ATOM_COLUMNS_SQL} FROM {table}"
        params = list(filters.values())
        if filters:
            sql += " WHERE " + " AND ".join(f"{column} = ?" for column in filters)

        atoms = []
        for row in self._conn.execute(sql, params).fetchall():
            values = dict(zip(_ATOM_COLUMNS, row, strict=True))
            values["ascended"] = bool(values["ascended"])
            atoms.append(Atom.from_dict(values))
        return atoms

    def insert_baseline_atoms(self, atoms: list[Atom]) -> int:
        """Insert AutoAscend's computed baseline atoms into the isolated
        ``baseline_atoms`` table (no dedup, no FKs -- AutoAscend owns no
        ``solutions`` row). Returns the number of rows inserted."""
        cols = ", ".join(_ATOM_COLUMNS)
        placeholders = ", ".join("?" for _ in _ATOM_COLUMNS)
        with self._conn:
            for atom in atoms:
                values = atom.to_dict()
                self._conn.execute(
                    f"INSERT INTO baseline_atoms ({cols}) VALUES ({placeholders})",
                    tuple(values[column] for column in _ATOM_COLUMNS),
                )
        return len(atoms)

    def iter_baseline_atoms(self, **filters: Any) -> list[Atom]:
        """Return baseline atoms matching every ``column=value`` filter
        (AND'ed). Same filter whitelist as ``iter_atoms``."""
        unknown = sorted(set(filters) - _ITER_ATOMS_FILTER_KEYS)
        if unknown:
            raise ValueError(f"unknown iter_baseline_atoms filter key(s): {unknown}")

        sql = f"SELECT {_SELECT_ATOM_COLUMNS_SQL} FROM baseline_atoms"
        params = list(filters.values())
        if filters:
            sql += " WHERE " + " AND ".join(f"{column} = ?" for column in filters)

        rows = self._conn.execute(sql, params).fetchall()
        atoms = []
        for row in rows:
            values = dict(zip(_ATOM_COLUMNS, row, strict=True))
            values["ascended"] = bool(values["ascended"])
            atoms.append(Atom.from_dict(values))
        return atoms

    def insert_verified_atoms(
        self, atoms: list[Atom], *, secret_fingerprint: str,
        verifier_token_fingerprint: str, arena_major: int
    ) -> int:
        """Insert verified atoms into the isolated ``verified_atoms`` table
        (dedup on UNIQUE key, no FKs). Returns the number of rows inserted.
        """
        return self._insert_atom_rows(
            "verified_atoms", atoms,
            extra=(secret_fingerprint, verifier_token_fingerprint, arena_major),
        )

    def iter_verified_atoms(self, **filters: Any) -> list[Atom]:
        """Return verified atoms matching every ``column=value`` filter
        (AND'ed). Filter keys include solution_digest, identity, seed, plus
        secret_fingerprint, arena_major, verifier_token_fingerprint --
        ``arena_major`` being the one every production read scopes on, since
        it is half of the epoch key.

        ``evaluator_image`` is also accepted, but it is NOT a scope: it is the
        exact digest that produced the row, kept as provenance once the major
        took its place in the key (design D2/I1). Filtering on it asks "which
        bytes produced this", not "what is this comparable with", and a major
        can legitimately span several digests -- so a read that means to scope
        a board wants ``arena_major``, and only a provenance question wants
        this.
        """
        return self._iter_atom_rows(
            "verified_atoms", _ITER_VERIFIED_FILTER_KEYS, "iter_verified_atoms", filters,
        )

    def insert_verified_baseline_atoms(
        self, atoms: list[Atom], *, secret_fingerprint: str,
        verifier_token_fingerprint: str, arena_major: int
    ) -> int:
        """Insert AutoAscend's hidden-seed floor into the isolated
        ``verified_baseline_atoms`` table (dedup on UNIQUE key, no FKs).
        Returns the number of rows inserted.

        Isolated from ``verified_atoms`` for the same reason ``baseline_atoms``
        is isolated from ``atoms``: AutoAscend is the reference floor, never a
        participant, and a separate table makes that structural rather than
        dependent on every reader remembering a ``tier`` filter.

        The UNIQUE key omits ``solution_digest`` (which ``verified_atoms``
        needs to separate participants) because this table has exactly one
        logical author -- ``(identity, seed, epoch)`` is its natural key, so a
        recompute under the same epoch is an idempotent no-op no matter which
        box submits it.
        """
        return self._insert_atom_rows(
            "verified_baseline_atoms", atoms,
            extra=(secret_fingerprint, verifier_token_fingerprint, arena_major),
        )

    def iter_verified_baseline_atoms(self, **filters: Any) -> list[Atom]:
        """Return hidden-seed baseline atoms matching every ``column=value``
        filter (AND'ed). Same filter whitelist as ``iter_verified_atoms``."""
        return self._iter_atom_rows(
            "verified_baseline_atoms", _ITER_VERIFIED_FILTER_KEYS,
            "iter_verified_baseline_atoms", filters,
        )

    def insert_verified_attempt(self, *, solution_digest, secret_fingerprint,
                                evaluator_image, arena_major, verifier_token_fingerprint,
                                status, failure_kind, message, identities_done, at):
        """Insert an audit record of a verification attempt into the
        append-only ``verified_attempts`` table. Each call appends a new row.
        """
        cols = ", ".join(_ATTEMPT_COLUMNS)
        placeholders = ", ".join("?" for _ in _ATTEMPT_COLUMNS)
        vals = (solution_digest, secret_fingerprint, evaluator_image,
                arena_major, verifier_token_fingerprint, status, failure_kind,
                message, identities_done, at)
        with self._conn:
            self._conn.execute(f"INSERT INTO verified_attempts ({cols}) VALUES "
                               f"({placeholders})", vals)

    def latest_verified_attempt(self, solution_digest, *, secret_fingerprint,
                                arena_major):
        """Return the most recent (highest id) verification attempt for this
        solution within this secret + arena major, or None. Keyed on the major
        rather than the digest, so an attempt recorded under one digest is
        still found by a node running another digest of the same major."""
        cols = ", ".join(_ATTEMPT_COLUMNS)
        row = self._conn.execute(
            f"SELECT {cols} FROM verified_attempts"
            " WHERE solution_digest = ? AND secret_fingerprint = ? AND"
            " arena_major = ? ORDER BY id DESC LIMIT 1",
            (solution_digest, secret_fingerprint, arena_major)).fetchone()
        return dict(zip(_ATTEMPT_COLUMNS, row, strict=True)) if row else None
