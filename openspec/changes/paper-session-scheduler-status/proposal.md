# Proposal: paper-session scheduler status

## Why

AIHF-024 has a locked, idempotent `paper-session` command and deterministic
planner/workflow tests, but the final scheduled acceptance evidence is only
human-readable stdout and the process exit code. An external scheduler needs a
durable, machine-readable record of the last attempt, including whether it
succeeded, was busy, or failed before a run could be submitted.

## What Changes

- Add an optional `--status-file PATH` to `aihf_ops.py paper-session`.
- Write a versioned JSON attempt record atomically on success, lock contention,
  and exceptions.
- Include timestamps, duration, outcome, exit code, error text, API endpoint,
  and non-secret command inputs.
- Document the scheduler contract and use the artifact to record one real
  one-session acceptance invocation through a transient systemd unit.

## Compatibility

The flag is additive. Existing manual and scheduled invocations keep their exit
codes and stdout behavior. Status-file write failures are warnings and do not
replace the command's actual outcome.

## Non-goals

- Installing, enabling, or changing a systemd timer.
- Changing simulation, planner, continuation, or idempotency semantics.
- Recording prompts, API keys, or other secrets in the status artifact.

## Impact

- Backlog: AIHF-024 scheduled acceptance evidence.
- Schedulers gain a stable file to inspect after each one-shot invocation.
