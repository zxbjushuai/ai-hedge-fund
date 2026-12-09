"""The one-shot paper-session workflow coordinates plan, cache and continuation."""

import json
from types import SimpleNamespace

import pytest
import requests

import scripts.aihf_ops as ops


def _plan(status: str = "ready", *, execution_date: str = "2024-01-08") -> dict:
    return {
        "status": status,
        "reason": None,
        "as_of": "2024-01-08T22:00:00+00:00",
        "market_timezone": "America/New_York",
        "target_date": execution_date,
        "parent_run": {
            "id": 12,
            "name": "paper-parent",
            "status": "completed",
            "valuation_date": "2024-01-05",
            "final_nav": 101_000.0,
            "initial_capital": 100_000.0,
            "tickers": ["AAA", "BBB"],
            "benchmark": "SPY",
            "carryable": True,
            "llm_provider": "custom",
            "llm_connection_id": 4,
            "llm_connection_name": "sub2api opencode go",
            "llm_model": "deepseek-v4.1-flash",
            "llm_protocol": "openai_chat_completions",
            "llm_base_url": "http://127.0.0.1:18080/v1",
        },
        "session": {
            "signal_date": "2024-01-05",
            "execution_date": execution_date,
            "valuation_date": execution_date,
            "market_open": False,
            "market_close_at": "2024-01-08T21:00:00+00:00",
        },
        "data": {
            "status": "ready",
            "force_refresh": False,
            "required_start": "2024-01-05",
            "required_end": execution_date,
            "required_sessions": ["2024-01-05", execution_date],
            "tickers": [],
        },
        "continuation": {
            "start_date": "2024-01-05",
            "end_date": execution_date,
            "carried_from_run_id": 12,
            "tickers": ["AAA", "BBB"],
            "benchmark": "SPY",
        },
        "next_action": "continue" if status == "ready" else "wait",
    }


def _args(**overrides) -> SimpleNamespace:
    values = {
        "as_of": None,
        "target_date": None,
        "from_run": None,
        "max_sessions": None,
        "max_attempts": 2,
        "retry_delay": 0,
        "name": None,
        "status_file": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _parent_run() -> dict:
    return {
        "id": 12,
        "status": "completed",
        "end_date": "2024-01-05",
        "carried_from_run_id": None,
        "tickers": ["AAA", "BBB"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "initial_capital": 100_000.0,
    }


@pytest.fixture
def verified_connection(monkeypatch):
    monkeypatch.setattr(
        ops,
        "_verify_paper_session_connection",
        lambda parent, connection_id: None,
    )


def _provider(**overrides) -> dict:
    value = {
        "id": 4,
        "name": "sub2api opencode go",
        "vendor": "custom",
        "protocol": "openai_chat_completions",
        "base_url": "http://127.0.0.1:18080/v1",
        "enabled": True,
    }
    value.update(overrides)
    return value


def test_paper_session_returns_success_without_side_effects_when_already_current(
    monkeypatch,
):
    calls = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        assert path.startswith("/dashboard/sim/paper-session/plan")
        return _plan("already_current")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "wait_cache", lambda job_id: pytest.fail("no cache"))
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    assert ops.cmd_paper_session(_args()) == 0
    assert len(calls) == 1


def test_paper_session_writes_scheduler_status_file_on_success(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ops, "api", lambda *args, **kwargs: _plan("already_current"))
    status_path = tmp_path / "reports" / "paper-session.json"

    assert ops.cmd_paper_session(
        _args(status_file=str(status_path), from_run=16, max_sessions=1)
    ) == 0

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == ops.PAPER_SESSION_STATUS_SCHEMA_VERSION
    assert payload["outcome"] == "succeeded"
    assert payload["exit_code"] == 0
    assert payload["error"] is None
    assert payload["command"] == {
        "as_of": None,
        "target_date": None,
        "from_run": 16,
        "max_sessions": 1,
        "max_attempts": 2,
        "retry_delay": 0.0,
        "name": None,
    }
    assert payload["duration_seconds"] >= 0
    assert payload["started_at"].endswith("+00:00")
    assert payload["finished_at"].endswith("+00:00")
    assert list(status_path.parent.glob(".*.tmp")) == []


def test_paper_session_writes_scheduler_status_file_on_exception(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    status_path = tmp_path / "paper-session.json"

    def fail(_args):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(ops, "_run_locked_paper_session", fail)

    with pytest.raises(RuntimeError, match="provider unavailable"):
        ops.cmd_paper_session(_args(status_file=str(status_path)))

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["outcome"] == "failed"
    assert payload["exit_code"] == 1
    assert payload["error"] == "RuntimeError: provider unavailable"


def test_paper_session_status_records_the_original_command_inputs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    status_path = tmp_path / "paper-session.json"

    def advance(args):
        args.from_run = 99
        return 0

    monkeypatch.setattr(ops, "_run_locked_paper_session", advance)

    assert ops.cmd_paper_session(_args(status_file=str(status_path), from_run=16)) == 0

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["command"]["from_run"] == 16


def test_paper_session_status_write_failure_does_not_mask_success(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ops, "_run_locked_paper_session", lambda args: 0)

    assert ops.cmd_paper_session(
        _args(status_file="~aihf-no-such-user/status.json")
    ) == 0

    assert "could not write paper-session status file" in capsys.readouterr().err


def test_paper_session_writes_scheduler_status_file_on_lock_contention(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    status_path = tmp_path / "paper-session.json"

    with ops.paper_session_lock():
        assert ops.cmd_paper_session(_args(status_file=str(status_path))) == 75

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["outcome"] == "busy"
    assert payload["exit_code"] == 75
    assert payload["error"] is None


def test_paper_session_reports_lock_contention_without_submitting(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ops, "api", lambda *args, **kwargs: _plan())
    monkeypatch.setattr(ops, "wait_cache", lambda job_id: pytest.fail("no cache"))
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    with ops.paper_session_lock():
        assert ops.cmd_paper_session(_args()) == 75


def test_paper_session_fetches_planned_gap_and_replans_before_continue(tmp_path, monkeypatch, verified_connection):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    waiting = _plan("waiting_for_data")
    waiting["data"]["status"] = "missing"
    waiting["data"]["force_refresh"] = True
    plans = [waiting, _plan()]
    paths = []
    cache_payloads = []
    captured = {}

    def fake_api(method, path, payload=None):
        paths.append((method, path, payload))
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plans.pop(0)
        if method == "GET" and path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if method == "GET" and path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        if method == "POST" and path == "/dashboard/cache/jobs":
            cache_payloads.append(payload)
            return {"id": "job-1"}
        raise AssertionError((method, path, payload))

    def fake_wait_cache(job_id):
        assert job_id == "job-1"
        return {"status": "completed"}

    def fake_run_simulation(**kwargs):
        captured.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "wait_cache", fake_wait_cache)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args()) == 0
    assert cache_payloads == [
        {
            "selection": {"tickers": ["AAA", "BBB"]},
            "benchmark": "SPY",
            "start_date": "2024-01-05",
            "end_date": "2024-01-08",
            "data_types": ["prices"],
            "force": True,
        }
    ]
    assert captured["start"].isoformat() == "2024-01-05"
    assert captured["end"].isoformat() == "2024-01-08"
    assert captured["connection"] == "sub2api opencode go"
    assert captured["model"] == "deepseek-v4.1-flash"
    assert [path for _, path, _ in paths].count("/dashboard/sim/runs") == 1


def test_paper_session_submits_one_child_with_stable_session_identity(tmp_path, monkeypatch, verified_connection):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    calls = []
    captured = {}

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if method == "GET" and path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if method == "GET" and path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        raise AssertionError((method, path, payload))

    def fake_run_simulation(**kwargs):
        captured.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args()) == 0
    expected_key = ops._paper_session_idempotency_key(
        root_run_id=12,
        start_date="2024-01-05",
        execution_date="2024-01-08",
        tickers=["AAA", "BBB"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )
    assert captured == {
        "tickers": ["AAA", "BBB"],
        "start": ops.date(2024, 1, 5),
        "end": ops.date(2024, 1, 8),
        "name": "paper-12-2024-01-08",
        "connection": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "capital": 100_000.0,
        "concurrency": 1,
        "benchmark": "SPY",
        "carried_from_run_id": 12,
        "idempotency_key": expected_key,
        "connection_id": 4,
    }
    assert expected_key.startswith("paper:12:2024-01-08:")
    assert len(expected_key) <= 128
    assert len([path for _, path, _ in calls if path.startswith("POST")]) == 0


def test_paper_session_identity_includes_the_full_continuation_range():
    base = dict(
        root_run_id=12,
        execution_date="2024-01-08",
        tickers=["AAA", "BBB"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )

    first = ops._paper_session_idempotency_key(start_date="2024-01-05", **base)
    second = ops._paper_session_idempotency_key(start_date="2024-01-04", **base)

    assert first != second


def test_paper_session_submits_one_run_for_all_eligible_missed_sessions(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    captured = {}

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan(execution_date="2024-01-12")
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        raise AssertionError((method, path, payload))

    def fake_run_simulation(**kwargs):
        captured.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args(max_sessions=20)) == 0
    assert captured["start"] == ops.date(2024, 1, 5)
    assert captured["end"] == ops.date(2024, 1, 12)
    assert captured["carried_from_run_id"] == 12


def test_paper_session_fails_before_fetching_or_submitting_when_limit_is_exceeded(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan = _plan("catch_up_limit_exceeded", execution_date="2024-01-12")
    plan["reason"] = "5 missed sessions exceed max_sessions=2"
    plan["next_action"] = "raise_catch_up_limit"

    monkeypatch.setattr(ops, "api", lambda *args, **kwargs: plan)
    monkeypatch.setattr(ops, "wait_cache", lambda job_id: pytest.fail("no cache"))
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    assert ops.cmd_paper_session(_args(max_sessions=2)) == 1


def test_paper_session_replays_existing_child_for_session_without_resubmitting(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 13,
        "start_date": "2024-01-05",
        "end_date": "2024-01-09",
        "carried_from_run_id": 12,
    }

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/13":
            return {"run_id": 13, "parent": _parent_run(), "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("duplicate"))

    assert ops.cmd_paper_session(_args()) == 0


def test_paper_session_pins_the_first_ready_plan_across_submission_retries(tmp_path, monkeypatch, verified_connection):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan_calls = 0
    runs_calls = 0
    submitted = False
    child = {
        **_parent_run(),
        "id": 13,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
    }

    def fake_api(method, path, payload=None):
        nonlocal plan_calls, runs_calls
        if path.startswith("/dashboard/sim/paper-session/plan"):
            plan_calls += 1
            return _plan()
        if path == "/dashboard/sim/runs":
            runs_calls += 1
            return {"runs": [child, _parent_run()] if submitted else [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {
                "run_id": 12,
                "parent": None,
                "children": [child] if submitted else [],
            }
        raise AssertionError((method, path, payload))

    def submit_once(**kwargs):
        nonlocal submitted
        submitted = True
        raise ops.SimulationSubmissionError("submission outcome unknown")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", submit_once)

    assert ops.cmd_paper_session(_args(max_attempts=2)) == 0
    assert plan_calls == 1
    assert runs_calls >= 2


def test_paper_session_monitors_an_in_flight_existing_child(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 13,
        "status": "running",
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
    }
    monitored = []

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [child, _parent_run()]}
        if path == "/dashboard/sim/result/13":
            return {"final_nav": 101_000.0, "total_return_pct": 1.0}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        raise AssertionError((method, path, payload))

    def fake_wait_sim(sim_id):
        monitored.append(sim_id)
        return {"status": "completed", "current_day": 1, "total_days": 1}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "wait_sim", fake_wait_sim)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("duplicate"))

    assert ops.cmd_paper_session(_args()) == 0
    assert monitored == [13]


def test_paper_session_continues_after_monitoring_an_overlapping_partial_child(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 13,
        "status": "running",
        "start_date": "2024-01-05",
        "end_date": "2024-01-09",
        "carried_from_run_id": 12,
        "llm_connection_id": 4,
    }
    completed_child = {**child, "status": "completed"}
    first_plan = _plan(execution_date="2024-01-12")
    second_plan = _plan(execution_date="2024-01-12")
    second_plan["parent_run"].update({"id": 13, "valuation_date": "2024-01-09"})
    second_plan["session"].update(
        {
            "signal_date": "2024-01-09",
            "execution_date": "2024-01-12",
            "valuation_date": "2024-01-12",
        }
    )
    second_plan["continuation"].update(
        {
            "start_date": "2024-01-09",
            "end_date": "2024-01-12",
            "carried_from_run_id": 13,
        }
    )
    plans = [first_plan, second_plan]
    run_lists = [
        {"runs": [child, _parent_run()]},
        {"runs": [completed_child, _parent_run()]},
    ]
    plan_paths = []
    monitored = []
    submitted = {}

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            plan_paths.append(path)
            return plans.pop(0)
        if path == "/dashboard/sim/runs":
            return run_lists.pop(0)
        if path == "/dashboard/sim/result/13":
            return {"final_nav": 101_000.0, "total_return_pct": 1.0}
        if path == "/dashboard/sim/lineage/13":
            return {"run_id": 13, "parent": _parent_run(), "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [completed_child]}
        raise AssertionError((method, path, payload))

    def fake_wait_sim(sim_id):
        monitored.append(sim_id)
        return {"status": "completed", "current_day": 3, "total_days": 3}

    def fake_run_simulation(**kwargs):
        submitted.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "wait_sim", fake_wait_sim)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args(max_sessions=20, from_run=12)) == 0
    assert plan_paths == [
        "/dashboard/sim/paper-session/plan?parent_run_id=12&max_sessions=20",
        "/dashboard/sim/paper-session/plan?parent_run_id=13&max_sessions=20",
    ]
    assert monitored == [13]
    assert submitted["start"] == ops.date(2024, 1, 9)
    assert submitted["end"] == ops.date(2024, 1, 12)
    assert submitted["carried_from_run_id"] == 13


def test_paper_session_ignores_a_sibling_ending_on_the_parent_valuation_date(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 17,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
        "llm_connection_id": 4,
    }
    sibling = {
        **_parent_run(),
        "id": 18,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
    }
    plan = _plan(execution_date="2024-01-09")
    plan["parent_run"].update({"id": 17, "valuation_date": "2024-01-08"})
    plan["session"].update(
        {
            "signal_date": "2024-01-08",
            "execution_date": "2024-01-09",
            "valuation_date": "2024-01-09",
        }
    )
    plan["continuation"].update(
        {
            "start_date": "2024-01-08",
            "end_date": "2024-01-09",
            "carried_from_run_id": 17,
        }
    )
    submitted = {}

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plan
        if path == "/dashboard/sim/runs":
            return {"runs": [sibling, child, _parent_run()]}
        if path == "/dashboard/sim/lineage/17":
            return {"run_id": 17, "parent": _parent_run(), "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [sibling, child]}
        raise AssertionError((method, path, payload))

    def fake_run_simulation(**kwargs):
        submitted.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args()) == 0
    assert submitted["start"] == ops.date(2024, 1, 8)
    assert submitted["end"] == ops.date(2024, 1, 9)
    assert submitted["carried_from_run_id"] == 17


def test_paper_session_refuses_a_divergent_sibling_overlapping_the_catch_up(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 17,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
        "llm_connection_id": 4,
    }
    sibling = {
        **_parent_run(),
        "id": 18,
        "status": "running",
        "start_date": "2024-01-05",
        "end_date": "2024-01-10",
        "carried_from_run_id": 12,
    }
    plan = _plan(execution_date="2024-01-12")
    plan["parent_run"].update({"id": 17, "valuation_date": "2024-01-08"})
    plan["session"].update(
        {
            "signal_date": "2024-01-08",
            "execution_date": "2024-01-12",
            "valuation_date": "2024-01-12",
        }
    )
    plan["continuation"].update(
        {
            "start_date": "2024-01-08",
            "end_date": "2024-01-12",
            "carried_from_run_id": 17,
        }
    )

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plan
        if path == "/dashboard/sim/runs":
            return {"runs": [sibling, child, _parent_run()]}
        if path == "/dashboard/sim/lineage/17":
            return {"run_id": 17, "parent": _parent_run(), "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [sibling, child]}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("divergent branch"))

    with pytest.raises(ValueError, match="sibling of parent run 17"):
        ops.cmd_paper_session(_args())


def test_paper_session_refuses_a_divergent_sibling_even_with_a_direct_child(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 17,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
        "llm_connection_id": 4,
    }
    direct = {
        **_parent_run(),
        "id": 19,
        "status": "running",
        "start_date": "2024-01-08",
        "end_date": "2024-01-10",
        "carried_from_run_id": 17,
    }
    sibling = {
        **_parent_run(),
        "id": 18,
        "status": "completed",
        "start_date": "2024-01-05",
        "end_date": "2024-01-10",
        "carried_from_run_id": 12,
    }
    plan = _plan(execution_date="2024-01-12")
    plan["parent_run"].update({"id": 17, "valuation_date": "2024-01-08"})
    plan["session"].update(
        {
            "signal_date": "2024-01-08",
            "execution_date": "2024-01-12",
            "valuation_date": "2024-01-12",
        }
    )
    plan["continuation"].update(
        {
            "start_date": "2024-01-08",
            "end_date": "2024-01-12",
            "carried_from_run_id": 17,
        }
    )

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plan
        if path == "/dashboard/sim/runs":
            return {"runs": [direct, sibling, child, _parent_run()]}
        if path == "/dashboard/sim/lineage/17":
            return {"run_id": 17, "parent": _parent_run(), "children": [direct]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [sibling, child]}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("divergent branch"))
    monkeypatch.setattr(ops, "wait_sim", lambda sim_id: pytest.fail("divergent branch"))

    with pytest.raises(ValueError, match="sibling of parent run 17"):
        ops.cmd_paper_session(_args())


def test_paper_session_advances_past_a_parent_that_is_its_ancestors_child(
    tmp_path, monkeypatch, verified_connection
):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 17,
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
        "llm_connection_id": 4,
    }
    plan = _plan(execution_date="2024-01-09")
    plan["parent_run"].update({"id": 17, "valuation_date": "2024-01-08"})
    plan["session"].update(
        {
            "signal_date": "2024-01-08",
            "execution_date": "2024-01-09",
            "valuation_date": "2024-01-09",
        }
    )
    plan["continuation"].update(
        {
            "start_date": "2024-01-08",
            "end_date": "2024-01-09",
            "carried_from_run_id": 17,
        }
    )
    captured = {}

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plan
        if path == "/dashboard/sim/runs":
            return {"runs": [child, _parent_run()]}
        if path == "/dashboard/sim/lineage/17":
            return {"run_id": 17, "parent": _parent_run(), "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        raise AssertionError((method, path, payload))

    def fake_run_simulation(**kwargs):
        captured.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)

    assert ops.cmd_paper_session(_args()) == 0
    assert captured["start"] == ops.date(2024, 1, 8)
    assert captured["end"] == ops.date(2024, 1, 9)
    assert captured["carried_from_run_id"] == 17


def test_paper_session_retries_transient_submission_with_same_key(tmp_path, monkeypatch, verified_connection):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        raise AssertionError((method, path, payload))

    attempts = []

    def flaky_run_simulation(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise ops.SimulationSubmissionError("transient")
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", flaky_run_simulation)

    assert ops.cmd_paper_session(_args(max_attempts=2)) == 0
    assert len(attempts) == 2
    assert attempts[0]["idempotency_key"] == attempts[1]["idempotency_key"]


def test_paper_session_fails_cleanly_when_refresh_leaves_data_unready(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    waiting = _plan("waiting_for_data")
    waiting["data"]["status"] = "missing"
    plans = [waiting, waiting]

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plans.pop(0)
        if method == "POST" and path == "/dashboard/cache/jobs":
            return {"id": "job-1"}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "wait_cache", lambda job_id: {"status": "partial"})
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    assert ops.cmd_paper_session(_args(max_attempts=1)) == 1


def test_run_simulation_prefers_an_explicit_persisted_connection_id(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    calls = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        if path.startswith("/dashboard/sim/idempotency"):
            return {"found": False, "sim_id": None}
        if path == "/dashboard/sim/preflight":
            return {"ok": True}
        if path == "/dashboard/sim/run":
            return {"sim_id": 9}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "resolve_connection", lambda name: pytest.fail("name lookup"))
    monkeypatch.setattr(
        ops,
        "_monitor_simulation",
        lambda sim_id, name, payload, preflight: {"status": {"status": "completed"}},
    )

    result = ops.run_simulation(
        tickers=["AAA"],
        start=ops.date(2024, 1, 5),
        end=ops.date(2024, 1, 8),
        name="paper",
        connection="renamed-connection",
        model="deepseek-v4.1-flash",
        capital=100_000.0,
        concurrency=1,
        benchmark="SPY",
        carried_from_run_id=12,
        idempotency_key="paper:12:2024-01-08:1234567890abcdef",
        connection_id=4,
    )

    assert result == {"status": {"status": "completed"}}
    assert calls[2][2]["llm_connection_id"] == 4


def test_paper_session_retries_the_initial_plan_request(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan_calls = 0

    def fake_api(method, path, payload=None):
        nonlocal plan_calls
        if path.startswith("/dashboard/sim/paper-session/plan"):
            plan_calls += 1
            if plan_calls == 1:
                raise requests.Timeout("temporary")
            return _plan("already_current")
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)

    assert ops.cmd_paper_session(_args(max_attempts=2)) == 0
    assert plan_calls == 2


def test_paper_session_retries_a_retryable_api_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan_calls = 0

    def fake_api(method, path, payload=None):
        nonlocal plan_calls
        if path.startswith("/dashboard/sim/paper-session/plan"):
            plan_calls += 1
            if plan_calls == 1:
                raise ops.ApiError("temporarily unavailable", 503)
            return _plan("already_current")
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)

    assert ops.cmd_paper_session(_args(max_attempts=2)) == 0
    assert plan_calls == 2


def test_paper_session_does_not_retry_a_client_api_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan_calls = 0

    def fake_api(method, path, payload=None):
        nonlocal plan_calls
        plan_calls += 1
        raise ops.ApiError("invalid request", 422)

    monkeypatch.setattr(ops, "api", fake_api)

    with pytest.raises(ops.ApiError):
        ops.cmd_paper_session(_args(max_attempts=2))
    assert plan_calls == 1


def test_paper_session_does_not_retry_a_wrapped_client_submission_error(tmp_path, monkeypatch, verified_connection):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        raise AssertionError((method, path, payload))

    attempts = []

    def reject_submission(**kwargs):
        attempts.append(kwargs)
        try:
            raise ops.ApiError("invalid paper session", 422)
        except ops.ApiError as exc:
            raise ops.SimulationSubmissionError("submission rejected") from exc

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", reject_submission)

    with pytest.raises(ops.SimulationSubmissionError):
        ops.cmd_paper_session(_args(max_attempts=2))
    assert len(attempts) == 1


def test_verify_paper_session_connection_accepts_matching_identity(monkeypatch):
    monkeypatch.setattr(
        ops,
        "api",
        lambda method, path, payload=None: {"providers": [_provider()]},
    )

    assert ops._verify_paper_session_connection(_plan()["parent_run"], 4) is None


def test_paper_session_fails_when_connection_changed_since_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    changed = _provider(protocol="openai_responses")

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        if path == "/dashboard/llm/providers":
            return {"providers": [changed]}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    with pytest.raises(ValueError, match="changed since parent run"):
        ops.cmd_paper_session(_args())


def test_paper_session_reports_a_terminal_failed_child_without_resubmitting(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    child = {
        **_parent_run(),
        "id": 13,
        "status": "failed",
        "start_date": "2024-01-05",
        "end_date": "2024-01-08",
        "carried_from_run_id": 12,
    }

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [child, _parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("duplicate"))

    assert ops.cmd_paper_session(_args()) == 1


def test_paper_session_fails_closed_when_lineage_children_are_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return _plan()
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {
                "run_id": 12,
                "parent": None,
                "children": [],
                "children_truncated": True,
            }
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("duplicate"))

    with pytest.raises(ValueError, match="children are truncated"):
        ops.cmd_paper_session(_args())


def test_paper_session_refuses_a_legacy_parent_without_connection_id(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path)
    plan = _plan()
    plan["parent_run"]["llm_connection_id"] = None

    def fake_api(method, path, payload=None):
        if path.startswith("/dashboard/sim/paper-session/plan"):
            return plan
        if path == "/dashboard/sim/runs":
            return {"runs": [_parent_run()]}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        raise AssertionError((method, path, payload))

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", lambda **kwargs: pytest.fail("no run"))

    with pytest.raises(ValueError, match="persisted LLM connection ID/model identity"):
        ops.cmd_paper_session(_args())


def test_paper_session_plan_forwards_catch_up_limit(monkeypatch):
    calls = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        return _plan()

    monkeypatch.setattr(ops, "api", fake_api)

    ops._paper_session_plan(_args(max_sessions=30))

    assert calls == [
        ("GET", "/dashboard/sim/paper-session/plan?max_sessions=30", None)
    ]


def test_paper_session_parser_accepts_a_catch_up_limit():
    args = ops.build_parser().parse_args(["paper-session", "--max-sessions", "30"])

    assert args.max_sessions == 30


def test_paper_session_parser_accepts_a_status_file():
    args = ops.build_parser().parse_args(
        ["paper-session", "--status-file", "logs/ops/paper-session.json"]
    )

    assert args.status_file == "logs/ops/paper-session.json"
