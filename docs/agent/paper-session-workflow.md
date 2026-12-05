# Paper-session workflow

`aihf_ops.py paper-session` is the one-shot execution boundary for AIHF-024.
It is safe to call repeatedly and is the intended entry point for an external
scheduler. The repository does not install or enable a timer.

## Manual run

```bash
.venv/bin/python scripts/aihf_ops.py plan
.venv/bin/python scripts/aihf_ops.py paper-session
```

The workflow:

1. acquires `logs/ops/paper-session.lock` without waiting;
2. asks the read-only planner for the next session and carryable parent;
3. fetches the minimum required raw-price range, forcing refresh when the plan
   reports an invalid bar hidden by fresh coverage;
4. replans after the cache job;
5. submits at most one carried-book continuation, inheriting the parent's
   universe, benchmark, capital, connection, and model.

Useful deterministic or constrained invocations:

```bash
.venv/bin/python scripts/aihf_ops.py paper-session --date 2026-12-04
.venv/bin/python scripts/aihf_ops.py paper-session --from-run 16
.venv/bin/python scripts/aihf_ops.py paper-session --max-attempts 1 --retry-delay 0
```

## Exit codes

- `0`: already current, market closed/waiting for close, or the session child
  completed.
- `1`: parent/action failure or a terminal failed/cancelled child.
- `75`: another paper-session process holds the lock.

Simulation retries reuse the same session idempotency key. A completed or
in-flight child is replayed/monitored rather than submitted again. A terminal
failed/cancelled child is reported and is not silently re-run.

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
that authorization. The workflow currently advances exactly one session; it
does not catch up several missed sessions (AIHF-024 increment 5) or resume an
interrupted run (AIHF-019).

Before enabling a schedule, verify:

- the backend is healthy at `http://127.0.0.1:8000/health`;
- the parent chain is current or the missed-session gap is acceptable;
- the chosen execution time is after the XNYS close and after the data provider
  publishes the final daily bar;
- overlapping invocations return `75` rather than submitting duplicate work.
