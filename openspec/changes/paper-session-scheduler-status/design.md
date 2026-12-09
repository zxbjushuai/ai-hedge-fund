# Design: paper-session scheduler status

## Contract

`aihf_ops.py paper-session --status-file PATH` writes one JSON object after the
command finishes. `PATH` is expanded for `~` and missing parent directories are
created. The file is replaced atomically through a sibling temporary file, so a
scheduler never observes a partially written success or failure record.

The schema is versioned with `schema_version: 1` and contains:

- `pid`, `started_at`, `finished_at`, and `duration_seconds` in UTC;
- `outcome`: `succeeded` (exit 0), `busy` (exit 75), or `failed`;
- `exit_code` and the exception summary when one escaped the workflow;
- `api` and the non-secret command inputs (`as_of`, target date, parent run,
  catch-up limit, retry settings, and optional run name).

The status artifact deliberately does not duplicate the simulation result; the
existing `logs/ops/*.json` run record remains authoritative for metrics, trades,
NAV, and audit details.

## Failure behavior

The workflow still writes status on lock contention and on an exception before
re-raising it to the CLI. If the status file itself cannot be written, the CLI
prints a warning and preserves the real process exit code; scheduler plumbing
must not turn a completed paper session into a duplicate retry by masking it as
a workflow failure.

## Acceptance boundary

Acceptance uses one deterministic one-session plan from the current completed
parent and invokes the command through an ephemeral `systemd-run --user` service
without installing a timer. A second read-only `plan` invocation confirms that
the account is current and no duplicate child is needed. The installed daily
timer remains intentionally absent.

## Non-goals

- No scheduler unit is added to the repository.
- No automatic catch-up beyond the reviewed session limit.
- No production resume behavior changes; AIHF-019 remains available separately.
