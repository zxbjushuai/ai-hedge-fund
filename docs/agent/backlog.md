# Agent backlog

One item per day. Pick the highest-priority unfinished item that can be completed
and verified in one run. Update status with the date and commit hash.

## Current behavior

- There is **no scheduled data/simulation timer**. The agent runs
  `scripts/aihf_ops.py` on demand: `fetch`, `backtest`, `simulate`,
  `paper-session`, `cumulative`, `continue`, `analyze`.
- `backtest` = historical range for strategy optimization.
- `cumulative` = interim continuous window from a fixed start (recomputed).
- `continue` = carried-book daily paper trading from a completed parent run.
  Continuation submissions carry a persisted idempotency key; retries return
  the existing child instead of creating a duplicate.
- `scripts/daily-pipeline.py` is a legacy/manual rolling-window tool (independent
  runs); it is not scheduled.
- Backend startup fails stale `pending` and `running` simulations, converts
  stale `cancelling` rows to `cancelled` with their last NAV, and reports
  recovery/runtime counts at `GET /dashboard/system/status`; cache jobs remain
  process-local.
- The Simulation page consumes `/dashboard/system/status` and shows startup
  recovery, simulation, and process-local cache-job counts with loading, error,
  retry, and manual-refresh states.
- Quarterly metrics prefer SEC `10-Q`/`10-K`/`20-F` acceptance dates within a
  bounded report-date match; unmatched rows retain `estimated_45d`. PEAD only
  uses dated Yahoo earnings announcements and abstains when none are available.
- Failed persona bootstrap attempts keep their original event identity, so
  retry backoff and non-retryable suppression apply until a genuinely new event.
- LLM persona eligibility requires `persona_refresh.minimum_history_periods`
  filed TTM periods (default 4, configurable per mandate from 1-20). Preflight,
  runtime abstention messages, and the Web policy display use the configured
  threshold; older persisted runs are backfilled with the default on read.
- Retention reads active simulation state read-only, protects
  `pending`/`running`/`cancelling` run logs, and rechecks state at apply time.
- Simulation lineage is resolved on demand through
  `/dashboard/sim/lineage/{sim_id}` (parent by id, newest 50 children with a
  truncation flag), so chains stay navigable beyond the 50-run history payload.
- `paper-session --status-file PATH` atomically writes a versioned scheduler
  outcome (`succeeded`, `busy`, or `failed`) with timestamps, exit code,
  duration, error summary, API endpoint, and non-secret command inputs. Status
  write failures are warnings and do not mask the process exit code.

## P0 — daily pipeline and reliability


### AIHF-024 — Daily continuous paper trading and decision reporting
Status: done (2026-12-09, `2ae429e`; backend 532 tests, frontend 58 tests +
lint/build) — increment 1 done (2026-12-03, `d35f974`): duplicate-safe
idempotent continuation; increment 2 done (2026-12-04, `af67188`): read-only
paper-session planner; increment 3 done (2026-12-05, `89e5069`): locked one-shot
paper-session workflow; increment 4 done (2026-12-07, `202983d`): daily account
report in the Web UI; increment 5a done (2026-12-06, `6e1abae`): bounded
missed-session catch-up; increment 5b done (2026-12-08, `47ac0e3`):
interrupted-run resume (AIHF-019); increment 6 done (2026-12-09, `2ae429e`):
transient-systemd scheduled acceptance with an atomic status artifact, run 17,
and an identical rerun that reused run 17 without creating another child.
Goal: provide continuous paper trading alongside historical backtesting. On each
US market trading day, acquire the latest available market data, continue an
existing simulated account using its prior cash and positions, and show the
day's simulated transactions and decision reasons in the Web UI. No real orders.

Scope and acceptance:
- Reuse carried-book continuation, market-data cache, cycle audit and Web views
  where appropriate. Define account initialization and selection of the last
  successfully completed parent.
- Design an opt-in scheduled workflow for data, preflight and continuation, with
  exchange calendar, timezone, data readiness, missed sessions, safe retries and
  idempotency. Prevent duplicate runs or trades. Expose completed, market-closed,
  waiting-for-data and failed states. Do not enable a timer without the user's
  explicit authorization, as required by the existing repository policy.
- Show daily account value, cash, positions, orders/fills and buy/sell decision
  reasons, with historical date navigation. Explain no-trade outcomes where
  supported by recorded evidence; do not fabricate a rationale.
- Distinguish signal, execution and valuation dates; preserve point-in-time data
  and T signal / T+1 open execution. Surface unavailable or incomplete data.
- Split work into small reviewable increments with tests for calendar, missed
  runs, retries, account continuity and audit visibility. Describe dependencies
  on interrupted-run resume (AIHF-019) where needed; continuing a completed run
  differs from resuming a failed run. Document remaining gaps.

Priority: P0, above open P2 items. This is a multi-session feature: start with a
concrete design and split into one-run tasks; do not try to finish the entire
feature in one autonomous run. Beginner-oriented terminology and immediate
implementation are not required. This request does not authorize enabling a timer.

Progress:
- [x] Increment 1 — idempotent continuation (`d35f974`): optional
  `idempotency_key` on simulation submission, additive unique index, replay
  endpoint, race-safe route, and deterministic `aihf_ops.py continue` keys.
  Retries replay the covering run even after the chain advances or changes
  connection/model; cancelled replays return immediately. OpenSpec:
  `openspec/changes/idempotent-daily-continuation/`.
- [x] Increment 2 — paper-session planner (`af67188`): read-only planner at
  `hedge_fund/simulation/paper_session.py`, exposed through
  `GET /dashboard/sim/paper-session/plan` and `aihf_ops.py plan`. Resolves the
  next XNYS session, reuses `load_carried_book` for carryability, reports
  signal/execution/valuation dates, and classifies `ready`,
  `waiting_for_close`, `waiting_for_data`, `market_closed`, `already_current`,
  `no_parent`, or `parent_not_carryable`. Readiness distinguishes missing bars,
  stale coverage, and bars that need a forced refresh because a fresh coverage
  interval would make a normal incremental fetch skip them. At that increment it
  did not fetch, submit, schedule, or catch up missed sessions (increments 3–5
  add those). OpenSpec:
  `openspec/changes/paper-session-planner/`.
- Increment 5a resolves the live planner limitation: parent run 16 is valued
  2026-08-18 while the New York target is 2026-12-06. With the default 20-session
  cap the planner reports `catch_up_limit_exceeded` for the 76 eligible closed
  sessions; an explicit `--max-sessions 250` selects 2026-08-18 → 2026-12-04 and
  reports `waiting_for_data` without fetching or submitting.
- [x] Increment 3 — one-shot opt-in workflow (`89e5069`):
  `aihf_ops.py paper-session` acquires a non-blocking process lock, plans,
  fetches the minimum missing raw-price range, replans, and submits at most one
  carried-book continuation. Stable session idempotency keys, pinned plans
  across retries, coverage-date duplicate detection, monitoring of in-flight
  children, bounded `429`/`5xx` retries, and terminal-failure handling. It
  inherits and verifies the parent's persisted LLM connection ID/model/vendor/
  protocol/base URL; missing or edited identity fails closed. No timer is
  installed or enabled. OpenSpec:
  `openspec/changes/daily-paper-session-workflow/`.
- Operational gap from increment 3: a truncated lineage response blocks
  submission until an operator inspects the run. Increment 5a still fails closed
  on truncation, even when a direct child is present in the run list.
- [x] Increment 4 — daily Web reporting (`202983d`): a Daily account report on a
  simulation result shows account value, cash, invested equity, daily change,
  positions valued at the execution-day close, orders/fills, and recorded
  produced-signal reasoning, with previous/next and date-selector navigation.
  It fetches the cycle audit by `execution_date`, labels the first NAV row as an
  opening snapshot, keeps values visible without an audit, and only states a
  no-trade reason the audit can prove (skips, clamps, all-abstained/failed
  signals, or matched risk-adjusted share targets). The frontend audit service
  exposes the existing `execution_date` filter; a backend regression test locks
  it. Remaining gap: no chain-wide timeline across carried-book child runs.
  OpenSpec: `openspec/changes/daily-account-report/`.
- [x] Increment 5a — bounded missed-session catch-up (`6e1abae`): planner selects
  every closed XNYS session from the parent valuation date through the target,
  defaulting to 20 and capped at 250. One carried-book run spans the selected
  range with the existing daily T signal / T+1 execution loop. `catch_up`
  metadata exposes eligible/selected sessions, the first pending session, and a
  `catch_up_limit_exceeded` fail-closed state checked before any fetch or
  submission. `plan`/`paper-session` accept `--max-sessions`; the API validates
  1..250. Duplicate detection uses execution-session overlap, accepts only a
  direct child of the selected parent as its continuation, and fails closed on
  an overlapping divergent sibling. A partial in-flight child is monitored,
  then the workflow replans from it and submits the remainder (at most five
  advance rounds per invocation). Range-wide session-close lookup uses one
  calendar, keeping a 76-session plan under 0.2 s. OpenSpec:
  `openspec/changes/paper-session-catch-up/`.
- [x] Increment 5b — interrupted-run resume (AIHF-019), 2026-12-08,
  `47ac0e3`.
- [x] Increment 6 — scheduled acceptance (2026-12-09, `2ae429e`): optional
  `--status-file` writes an atomic scheduler outcome for success, busy, and
  failure; a transient `systemd-run --user` service (no installed timer) fetched
  the one-session gap and completed run 17 (2026-08-18 → 2026-08-19,
  AAPL/MSFT/SPY, one carried-book continuation). Replaying the identical command
  reused run 17 in 0.093 s and created no run 18; `plan --from-run 17 --date
  2026-08-19` returned `already_current`. Evidence:
  `logs/ops/paper-session-acceptance-20261209.json`,
  `logs/ops/paper-session-acceptance-rerun-20261209.json`, and
  `logs/ops/20261209-091345-paper-acceptance-20261209.json`. OpenSpec:
  `openspec/changes/paper-session-scheduler-status/`.
- Known catch-up gaps: gaps above 250 sessions require a manual workflow change;
  overlapping divergent branches stop for operator review; a missed session is
  still not resumed from its last committed cycle by the scheduled command.
  The daily report has no chain-wide timeline across carried-book children yet.


### AIHF-001 — Daily data + simulation pipeline
Status: done (2026-11-05, `17b97a0`; verified with AAPL/MSFT/SPY, sim #12 direct and sim #13 via Sub2API). Scheduled timer disabled by design; kept as a manual tool behind `scripts/aihf_ops.py`.
Goal: implement `scripts/daily-pipeline.py` that syncs/pulls US prices for the
configured universe, waits for the cache job, preflights, runs a simulation with
`llm_connection_id=1` / `deepseek-v4.1-flash`, polls to completion, and writes
`logs/daily/YYYY-MM-DD.json` + a short Markdown summary.
Acceptance: a manual end-to-end run succeeds; `aihf-daily.timer` enabled; failures
exit non-zero and are visible in logs.

### AIHF-002 — Incremental cache updates
Status: done (2026-11-06, a9479be; 343 tests)
Goal: stop refetching the full requested range when only the end date changes.
Fetch the gap since the last `actual_end` per ticker/kind and update coverage.
Acceptance: two consecutive daily runs fetch only the new sessions; tests cover
gap detection and no-data days.

### AIHF-003 — Stale run/job recovery
Status: done (2026-11-08, `4f0148b`; backend 347 tests, frontend 28 tests + lint/build). Startup recovery fails orphaned running simulations, clears their runner registry entries, cancels process-local cache jobs, and exposes `/dashboard/system/status`.
Goal: on backend startup, mark orphaned `sim_run.status='running'` rows as failed
or resumable; restore or clean in-memory cache jobs. Add a status endpoint/field.
Acceptance: restart during a run no longer leaves a permanently running row;
tests cover recovery.
Follow-up: pre-start pending rows were covered by AIHF-020, and the Simulation
page now consumes the status endpoint (AIHF-021).

### AIHF-004 — Tests for the daily path
Status: done (2026-11-10, `108b3c3`; backend 348 tests, frontend 28 tests + lint/build). Adds a deterministic no-network integration test spanning catalog selection, cache-job prices, preflight, background simulation, status/result, benchmark NAV, trade isolation, and cycle audit persistence.
Goal: deterministic tests for catalog → cache job → preflight → run → result,
using fixtures/mocks (no network).
Acceptance: tests run in CI/locally with `-m 'not live'`.

## P1 — correctness and operations

### AIHF-016 — Carried-book daily simulation (paper trading)
Status: done (2026-11-05, `1173976`; verified run #15 → #16 carried AAPL/MSFT/SPY final cash and positions).
Goal: make the daily run continue from the previous run instead of starting
fresh. Seed the next run's broker with the prior run's closing cash/positions
(including corporate actions), advance one trading day, and persist a
continuous NAV/position history.
Acceptance: a multi-day chain of runs shows carried cash/positions; NAV
continuity tests; no lookahead; docs updated.
Notes: ROADMAP "persistent ledger read half"; `nav_snapshot`,
`position_snapshot`, and `sim_*` tables already stored state; the completed
change seeds `SimBroker` only when `carried_from_run_id` is explicitly set.
Follow-up: expose the chain in the Web UI (AIHF-018) and support resuming an
interrupted run from its last committed cycle (AIHF-019).

### AIHF-017 — Backtest / optimization harness
Status: done (2026-11-10, `60354fe`; backend 366 tests, frontend 28 tests + lint/build). Adds a reproducible JSON matrix command with API-aligned validation, persisted per-run metrics, ranked Markdown comparison, and safe stop behavior for ambiguous submission or lost monitoring.
Goal: make historical backtests first-class: run a matrix of date ranges,
universes, personas/risk settings, persist metrics, compare runs, and feed the
best candidates into the agent's decisions. `scripts/aihf_ops.py
backtest/analyze` is the starting point.
Acceptance: reproducible command; metrics persisted; comparison report; tests.
Follow-up: persona/risk axes still require per-run simulation API support; the
current matrix varies dates, universes, connection/model, capital, concurrency,
and benchmark.

### AIHF-005 — Provider bootstrap script
Status: done (2026-11-12, `8aec3bc`; backend 375 tests, frontend 28 tests + lint/build). Adds `scripts/bootstrap_llm_provider.py`, an idempotent API-backed create/update/rotate flow that reads secrets only from env or env files, re-syncs remote models invalidated by credential changes, and verifies `/dashboard/llm/options`; includes a fresh isolated `providers.db` integration test and key-rotation runbook.
Goal: idempotent script/API flow to create/update the `opencode_go` connection
and `deepseek-v4.1-flash` model without manual DB edits; document key rotation.
Acceptance: running it on a fresh `providers.db` yields a usable connection.

### AIHF-006 — Simulation cancel/resume
Status: done (2026-11-13, `93c58df`; backend 383 tests, frontend 29 tests + lint/build). Adds `POST /dashboard/sim/{sim_id}/cancel` and cooperative checkpoints before each cycle, during persona preparation, and before/after order execution. Accepted requests move `pending`/`running` to `cancelling` and finish as `cancelled`; committed NAV snapshots and trades are preserved, no failed-cycle audit is written, and terminal runs reject further cancellation. Startup recovery converts stale `cancelling` rows to `cancelled` with their last NAV, and the Web Running/History views expose Cancel/Track controls. Resume remains AIHF-019.
Goal: add cancellation and optional resume for simulations; clean up threads and
status safely.
Acceptance: API + UI; tests for cancel during signals/execution.
Follow-up: cancellation is cooperative. Queued persona calls are cancelled before
they reach the provider, but a request already in flight may finish; the runner
then stops at the next checkpoint. All Web/ops runs are created through the
backend API, so the process-local signal covers them. Cancelled runs are not
valid carried-book parents (`load_carried_book` requires `completed`).

### AIHF-007 — Auth/reverse-proxy hardening
Status: done (2026-11-14, `2cf3a15`; backend 397 tests, frontend 32 tests + lint/build). Adds a loopback-only backend bind guard, same-origin API resolution for remote pages, a Tailscale Serve plan/apply helper, and an operator runbook. No live Serve mapping was applied and services remain on loopback.
Goal: document and implement a safe remote access path (Caddy + Basic Auth or
Tailscale-only) without weakening localhost defaults.
Acceptance: no unauthenticated route exposed beyond localhost; docs updated.
Follow-up: the tailnet ACL/grant is the authentication boundary; there is no
per-user authorization inside the Web app. Serve mappings are an explicit
operator action and are not installed or reset automatically.

### AIHF-008 — Filing-date data quality (PEAD)
Status: done (2026-11-15, `8c6c195`; backend 407 tests, frontend 32 tests + lint/build). Adds SEC submissions-based filing-date enrichment with explicit `sec_submissions` provenance, preserves the estimated fallback for unmatched rows, stops fabricating earnings filing dates, and keeps provider failures retryable.
Goal: replace estimated `report_period + 45d` filing visibility with
source-aware timestamps where available; abstain when uncertain.
Acceptance: no lookahead; fixtures for before/after-market releases; PEAD
behavior documented.
Follow-up: SEC enrichment reads the recent submissions feed only; older cached
quarters may remain `estimated_45d` until a paginated filing history is added.
Forced metrics refreshes are required to upgrade existing rows.

### AIHF-009 — Cache/job retention and observability
Status: done (2026-11-16, `e058cf2`; backend 421 tests, frontend 32 tests + lint/build). Adds `scripts/aihf_retention.py`, a dry-run-first planner and guarded apply helper for simulation, ops, and legacy daily artifacts; `aihf_ops.py retention` and an enriched `status`; safety tests and an operator runbook.
Goal: retention policy for simulation JSONL/logs, heartbeat/metrics for the
daily pipeline, and a simple failure summary.
Acceptance: disk usage bounded; last-run status visible.
Follow-up: `--apply` consumes a saved, reviewed plan and revalidates each file, but it does not inspect `sim_run` rows, so an active/pending simulation log can only be protected by the dry-run-first operator workflow. Tracked in AIHF-022. Retention remains manual and is not wired into the daily wrapper.

## P2 — scale and features

### AIHF-010 — Raise the simulation ticker cap
Status: done (2026-12-10, commit pending; backend 538 tests, frontend 60 tests + lint/build). Raises the shared simulation limit to 100 tickers across the API schema, engine, ops CLI/matrix parser, legacy daily-pipeline loader, and Web selector. Over-limit requests now fail explicitly instead of being silently truncated. A deterministic 100-ticker no-LLM run completes in the backend suite; the existing preflight and `confirm_cost` gate remain the cost-control boundary for larger universes.
Goal: support larger universes with batching and cost controls.
Acceptance: schema/engine/UI updated; performance measured; tests.
Follow-up: 100 is a bounded increase, not an unbounded universe. Raising it
again requires a new runtime, memory, and LLM-cost review; cache jobs retain
their separate larger batched selection path.

### AIHF-011 — Universe screening
Status: open
Goal: deterministic liquidity/eligibility filter (and optional top-K) to replace
the ad-hoc cached universe.
Acceptance: reproducible universe; documented; tests.

### AIHF-012 — Persona bootstrap retry defect
Status: done (2026-11-20, `dd67319`; backend 434 tests, frontend 35 tests + lint/build). Stores the initial `bootstrap` or `universe_entry` reason in run-scoped persona state so failed cycle-1 attempts keep their fingerprint through backoff and non-retryable suppression; three deterministic regression tests cover retry, terminal failure, and genuine later entry. Durable restoration remains part of AIHF-019.
Goal: fix cycle-2 relabeling that bypasses retry backoff; add regression test.
Files: `hedge_fund/simulation/persona_state.py`.

### AIHF-013 — Newly listed / partial-history eligibility
Status: done (2026-11-21, `620a139`; backend 440 tests, frontend 35 tests + lint/build). Adds a per-mandate `persona_refresh.minimum_history_periods` threshold (default 4, range 1-20), applies it consistently to snapshot construction, persona abstention, event estimation, and cached-data preflight, and exposes it in the Web policy display. Older persisted policies are backfilled with the default on read. The threshold is per mandate, not per ticker; lowering it is an explicit research decision and does not bypass point-in-time filing filtering.
Goal: define and implement eligibility when fewer than four quarters exist;
avoid silent abstention surprises.
Acceptance: docs + tests.

### AIHF-018 — Carried-run chain UI
Status: done (2026-11-22, `d5baed0`; backend 443 tests, frontend 41 tests + lint/build). Simulation history offers Continue for completed runs whose closing book is usable, inherits universe/benchmark/connection/model/capital, starts on the parent's actual `valuation_date` (not the requested `end_date`), sends `carried_from_run_id`, shows the preflight carried-book summary and parent/child lineage, and blocks incomplete or bookless parents. Run summaries now expose `valuation_date` and `carryable`; nullable/missing books and partial coverage have backend and component regressions.
Goal: expose `carried_from_run_id` in the Web simulation form, offer continuing
a selected completed run, and show parent/child links in history.
Acceptance: users can create and identify carried runs without the ops CLI;
tests cover the form/preflight/result states.
Follow-up: lineage is derived from the 50 newest runs; older children are not
linked (AIHF-023). `carryable` is an optimistic pre-check and preflight remains
authoritative for NAV/cash consistency.

### AIHF-019 — Resume interrupted simulation
Status: done (2026-12-08, `47ac0e3`; backend 526 tests, frontend 58 tests +
lint/build). A failed run with contiguous committed cycles can be resumed in
place from its exact persisted book, without a child run or a duplicate opening
NAV. Resume restores durable persona state, upgrades a failed cycle audit in
place, rejects duplicate completed cycles/NAV/trades, revalidates the cached
benchmark calendar, and fails closed when the persisted fee rate or fund-spec
fingerprint is missing or the current mandate differs. The API exposes
`POST /dashboard/sim/{sim_id}/resume` and History offers `Resume Sim #N`.
Goal: resume an interrupted or orphaned run from its last committed cycle with
its exact book, rather than only starting a child from a completed parent.
Acceptance: restart-safe recovery with no duplicate trades or NAV points;
tests cover resume after partial completion.

### AIHF-014 — Production frontend serving
Status: open
Goal: serve the built frontend and API from one origin (Caddy) as an optional
deployment, keeping the Vite dev setup for development.
Acceptance: documented and tested; CORS unchanged for dev.

### AIHF-015 — Upstream sync report
Status: open
Goal: daily check of `origin/main` (upstream) and a report of new commits and
conflicts; never auto-merge into `agent/daily`.
Acceptance: report section in the daily doc; manual merge workflow documented.

### AIHF-020 — Recover pre-start pending simulations
Status: done (2026-11-18, `58686df`; backend 431 tests, frontend 32 tests + lint/build). Startup recovery now includes `pending` rows left between row creation and worker start, marks them failed with a pending-specific restart message, preserves the day counter and absent NAV, and covers both the runner and FastAPI lifespan paths. Resume remains AIHF-019.
Goal: handle `sim_run.status='pending'` rows left by a crash after row creation
but before the background runner starts.
Acceptance: startup recovery fails or resumes pending rows safely; regression
test covers the create-before-start crash window.

### AIHF-021 — Surface runtime recovery in the Web UI
Status: done (2026-11-19, `7a09cc3`; backend 431 tests, frontend 35 tests + lint/build). Adds a typed system-status service, a Simulation-page runtime panel with loading/error/retry/manual-refresh states, startup recovery and simulation counts, and process-local cache-job status. Component and workspace tests cover the new behavior; the panel is snapshot-based and does not poll.
Goal: display startup recovery counts and current running/failed simulation plus
cache-job status from `/dashboard/system/status`.
Acceptance: status is visible with loading/error states; frontend tests cover it.

### AIHF-022 — Exclude active simulation logs from retention apply
Status: done (2026-11-17, `97a6f88`; backend 429 tests, frontend 32 tests + lint/build). Retention loads `sim_run` state read-only using the backend-equivalent `FUND_DB_PATH`, protects pending/running/cancelling `sim-{id}.log` files during age and budget planning, and revalidates state before applying a saved plan. Database read failures abort cleanup.
Goal: join retention candidates to `sim_run` state so `--apply` cannot remove
telemetry belonging to an active or pending simulation.
Acceptance: active/pending run logs are rejected or protected even from a stale
approved plan; tests cover a run starting after plan approval; docs updated.

### AIHF-023 — Lineage beyond the 50-run history window
Status: done (2026-11-23, `3356a82`; backend 448 tests, frontend 43 tests + lint/build). Adds `GET /dashboard/sim/lineage/{sim_id}`, which resolves the parent by id and returns up to 50 children with an explicit `children_truncated` flag. The Simulation result panel fetches lineage on demand, falls back to the visible-window map while loading, refetches after history refreshes, and shows loading/error/retry states. Run summaries were extracted into one shared helper so history and lookup payloads stay identical. Backend regression tests cover a parent outside the window, children outside the window, truncation, and unknown runs; the component test covers the lookup plus refresh invalidation.
Goal: let history link parents/children that fall outside `list_sim_runs`'s
50-newest window, without increasing the default payload.
Acceptance: a child whose parent is older than the window still shows a working
parent link; the solution is bounded and covered by a backend/frontend test.
Follow-up: children are capped at 50 per run; the response reports truncation
but does not paginate. History itself still shows only the 50 newest runs.
