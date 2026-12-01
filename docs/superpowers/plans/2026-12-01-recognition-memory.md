# Recognition memory fix implementation plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Restore private recognition without loading the complete episode corpus into Python memory.

**Architecture:** Stream SQLite results ordered by program and identity, retaining only one batch of episode values at a time. Preserve statistics.mean, timestamp normalization, epoch filtering, registration ordering and existing response shapes. Display failed recognition loads as retryable errors rather than caching empty results.

**Tech Stack:** Python, SQLite, FastAPI, inline browser JavaScript, pytest, jsdom.

**Spec:** User request in this thread: systematically debug, implement, verify locally, open PR and merge.

## Global constraints

- Preserve existing recognition scores and chronology.
- Keep hidden seeds out of responses.
- Leave unrelated workspace files and production deployment unchanged.

## Review focus

- Epoch and retired seed filtering stays intact.
- Mixed timezone representations still compare as instants.
- Floating point means retain existing threshold behavior.
- Failed loads can retry; successful empty responses remain valid.
- Independent tier switches remain independent after retries.

## Tasks

- [x] Reproduce memory growth with a synthetic corpus and a peak-memory regression test.
- [x] Stream ordered batches in `views/recognition.py`; run recognition and tier tests.
- [x] Add failing jsdom error/retry tests, implement retryable errors in `web/index.html`, rerun browser wiring tests.
- [x] Run the CI fast suite, mypy, ruff, and a production-sized synthetic benchmark.
- [ ] Obtain independent code review, resolve findings, create PR, wait for CI, merge.

## Execution ledger

- Production evidence: verified recognition returns 502 in 30–33 seconds; worker deaths and an OOM kill; 2.21 million verified atoms. Frontier endpoints succeed.
- Ruling: execute inline under the user's explicit implementation-and-merge authorization; use a fresh reviewer before merge.
- Ruling: stream batches instead of SQL AVG to preserve exact existing statistics.mean and timezone handling.

- Memory regression: old peak 15,621,793 traced bytes for 30,001 episodes in one batch; fixed test passes under 4 MB.
- Production-size synthetic corpus: 2,188,905 verified episodes, 145,927 program/identity groups. Old peak RSS 1,713,602,560 bytes / 3.95 s; fixed peak 141,721,600 bytes / 3.15 s. Returned ledgers are byte-identical excluding generated_at.
- FastAPI local request on the same corpus: HTTP 200 in 3.33 s, 100 recent events, 100 breakthroughs, six contributors, no seed fields.
- Verification: 2,130 passed, 11 skipped, 18 deselected; one existing Starlette deprecation warning. Mypy passed. Ruff passed excluding pre-existing untracked reports/ and sites/; unfiltered lint found 791 errors in unrelated reports.
- Independent review found a retry/tier-switch race. Added a failing deferred-response regression, restricted redraw to the retried tier, and reran browser tests successfully. Reviewer reports no remaining blockers.
