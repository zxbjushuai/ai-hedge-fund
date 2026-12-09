# Paper-session workflow

`aihf_ops.py paper-session` is the one-shot execution boundary for AIHF-024. One
invocation can now catch up several missed XNYS sessions in a single
carried-book run. It is safe to call repeatedly and is the intended entry point
for an external scheduler. The repository does not install or enable a timer.

## Manual run

```bash
.venv/bin/python scripts/aihf_ops.py plan
.venv/bin/python scripts/aihf_ops.py paper-session
```

The workflow:

1. acquires `logs/ops/paper-session.lock` without waiting;
2. asks the read-only planner for all closed sessions between the parent's
   valuation date and the target date, up to the safety limit;
3. fetches the minimum required raw-price range, forcing refresh when the plan
   reports an invalid bar hidden by fresh coverage;
4. replans after the cache job;
5. submits at most one carried-book continuation covering the selected range,
   inheriting the parent's universe, benchmark, capital, connection, and model.

The default catch-up limit is 20 closed sessions. If a longer gap exists, the
planner returns `catch_up_limit_exceeded` and the workflow exits `1` without
fetching data or starting a run. Increase `--max-sessions` only after reviewing
the LLM-call estimate and cost. The hard maximum is 250.

Useful deterministic or constrained invocations:

```bash
.venv/bin/python scripts/aihf_ops.py paper-session --date 2026-12-04
.venv/bin/python scripts/aihf_ops.py paper-session --from-run 16
.venv/bin/python scripts/aihf_ops.py paper-session --max-sessions 40
.venv/bin/python scripts/aihf_ops.py paper-session --max-attempts 1 --retry-delay 0
.venv/bin/python scripts/aihf_ops.py paper-session --status-file logs/ops/paper-session-last.json
```

## Exit codes

- `0`: already current, market closed/waiting for close, or the catch-up child
  completed.
- `1`: parent/action failure, catch-up limit exceeded, or a terminal
  failed/cancelled child.
- `75`: another paper-session process holds the lock.

`--status-file PATH` is intended for external schedulers. After the invocation
finishes, it atomically writes a versioned JSON object with `outcome`
(`succeeded`, `busy`, or `failed`), `exit_code`, timestamps, duration, the API
endpoint, and non-secret command inputs. The file is also written when the
workflow is busy or raises. A status-file write failure is reported as a warning
and does not mask the real exit code; the existing `logs/ops/*.json` simulation
record remains the source for run metrics and trades.

Simulation retries reuse the same session idempotency key. A completed or
in-flight child is replayed/monitored rather than submitted again. A terminal
failed/cancelled child is reported and is not silently re-run.

Duplicate detection compares the execution sessions in the complete desired date
range, not only the final execution date. A run's start date is its
signal/valuation day and executes no cycle, so a sibling child that ends on the
new continuation's start date is ignored. Only a direct child of the selected
parent counts as its continuation; an overlapping child of an ancestor is a
divergent branch and fails closed for operator review. A partial catch-up child
left in flight by an earlier invocation is monitored rather than duplicated,
and the workflow then replans from that child and submits the remaining
sessions. At most five such advance rounds are allowed per invocation;
exceeding that exits `1` and asks the operator to rerun.

The parent must carry a persisted LLM connection ID and model. Older runs that
predate those fields are rejected rather than resolving a name that could fall
back to another provider; use `continue --connection ... --model ...` or a newer
parent. If lineage history is truncated, the workflow also fails closed so it
cannot risk a duplicate continuation.

The current connection record must still match the parent's persisted vendor,
protocol, and base URL. If the connection was edited or disabled, the workflow
stops instead of continuing against a different LLM endpoint.

## Scheduling boundary

An operator may invoke this command from systemd, cron, or another scheduler
after explicit review. Do not add or enable a timer in the repository without
that authorization. Ordinary misses up to the configured limit are caught up in
one run. An interrupted/failed run can be resumed separately through AIHF-019;
the scheduled catch-up workflow does not silently resume it.

Before enabling a schedule, verify:

- the backend is healthy at `http://127.0.0.1:8000/health`;
- the parent chain is current or the missed-session gap is within the reviewed
  `--max-sessions` limit;
- the chosen execution time is after the XNYS close and after the data provider
  publishes the final daily bar;
- overlapping invocations return `75` rather than submitting duplicate work.
