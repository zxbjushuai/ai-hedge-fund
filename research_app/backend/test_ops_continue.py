"""The agent ops CLI starts carried runs from the prior valuation date."""

from datetime import date
from types import SimpleNamespace
from urllib.parse import quote

import scripts.aihf_ops as ops


def test_continue_command_uses_parent_book(monkeypatch):
    parent = {
        "id": 12,
        "status": "completed",
        "tickers": ["AAA", "SPY"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "initial_capital": 100000.0,
    }

    def fake_api(method, path, payload=None):
        assert method == "GET"
        if path == "/dashboard/sim/runs":
            return {"runs": [parent]}
        if path == "/dashboard/sim/result/12":
            return {"valuation_date": "2024-01-10", "final_nav": 101250.0}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        if path.startswith("/dashboard/sim/idempotency"):
            return {"found": False, "sim_id": None}
        raise AssertionError(path)

    captured = {}

    def fake_run_simulation(**kwargs):
        captured.update(kwargs)
        return {"status": {"status": "completed"}}

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fake_run_simulation)
    args = SimpleNamespace(
        from_run=12,
        end="2024-01-12",
        connection=None,
        model=None,
        concurrency=2,
        name=None,
    )

    assert ops.cmd_continue(args) == 0
    expected_key = ops._continuation_idempotency_key(
        root_run_id=12,
        parent_run_id=12,
        end=date(2024, 1, 12),
        tickers=["AAA", "SPY"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )
    assert captured == {
        "tickers": ["AAA", "SPY"],
        "start": date(2024, 1, 10),
        "end": date(2024, 1, 12),
        "name": "continue-12-2024-01-12",
        "connection": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "capital": 100000.0,
        "concurrency": 2,
        "benchmark": "SPY",
        "carried_from_run_id": 12,
        "idempotency_key": expected_key,
    }


def test_continuation_key_is_stable_and_input_sensitive():
    kwargs = dict(
        root_run_id=12,
        parent_run_id=12,
        end=date(2024, 1, 12),
        tickers=["aaa", "SPY"],
        benchmark="spy",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )
    first = ops._continuation_idempotency_key(**kwargs)
    repeated = ops._continuation_idempotency_key(
        **{**kwargs, "tickers": ["AAA", "SPY"], "benchmark": "SPY"}
    )
    changed_model = ops._continuation_idempotency_key(**{**kwargs, "model": "another-model"})

    assert first == repeated
    assert first != changed_model
    assert first.startswith("continue:12:2024-01-12:")
    assert len(first) <= 128


def test_continue_retries_completed_child_via_covering_parent_key(
    tmp_path, monkeypatch
):
    child = {
        "id": 13,
        "status": "completed",
        "end_date": "2024-01-12",
        "carried_from_run_id": 12,
        "tickers": ["AAA", "SPY"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "initial_capital": 101250.0,
    }
    parent = {
        **child,
        "id": 12,
        "end_date": "2024-01-10",
        "carried_from_run_id": None,
        "initial_capital": 100000.0,
    }
    lookups = []

    def fake_api(method, path, payload=None):
        assert method == "GET"
        if path == "/dashboard/sim/runs":
            return {"runs": [child, parent]}
        if path == "/dashboard/sim/result/13":
            return {"valuation_date": "2024-01-12", "final_nav": 101250.0}
        if path == "/dashboard/sim/lineage/13":
            return {"run_id": 13, "parent": parent, "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        if path.startswith("/dashboard/sim/idempotency"):
            lookups.append(path)
            return (
                {"found": True, "sim_id": 13}
                if len(lookups) == 2
                else {"found": False, "sim_id": None}
            )
        if path == "/dashboard/sim/status/13":
            return {"status": "completed", "current_day": 2, "total_days": 2}
        if path == "/dashboard/sim/result/13":
            return {"valuation_date": "2024-01-12", "final_nav": 101250.0}
        raise AssertionError(path)

    def fail(*args, **kwargs):
        raise AssertionError("a saved child continuation must replay")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fail)
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path / "ops")
    args = SimpleNamespace(
        from_run=None,
        end="2024-01-12",
        connection=None,
        model=None,
        concurrency=2,
        name=None,
    )

    assert ops.cmd_continue(args) == 0
    expected_key = ops._continuation_idempotency_key(
        root_run_id=12,
        parent_run_id=12,
        end=date(2024, 1, 12),
        tickers=["AAA", "SPY"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )
    assert len(lookups) == 2
    assert lookups[1] == f"/dashboard/sim/idempotency?key={quote(expected_key, safe='')}"
    assert len(list((tmp_path / "ops").glob("*.json"))) == 1


def test_run_simulation_replays_before_provider_or_preflight(tmp_path, monkeypatch):
    calls = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        if path.startswith("/dashboard/sim/idempotency"):
            return {"found": True, "sim_id": 77}
        if path == "/dashboard/sim/status/77":
            return {"status": "completed", "current_day": 1, "total_days": 1}
        if path == "/dashboard/sim/result/77":
            return {"final_nav": 101000.0, "total_return_pct": 1.0}
        raise AssertionError(path)

    def fail(*args, **kwargs):
        raise AssertionError("replay must not resolve a provider or run preflight")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "resolve_connection", fail)
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path / "ops")

    record = ops.run_simulation(
        tickers=["AAA"],
        start=date(2024, 1, 10),
        end=date(2024, 1, 12),
        name="paper-replay",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
        capital=100000.0,
        concurrency=1,
        benchmark="SPY",
        carried_from_run_id=12,
        idempotency_key="continue:12:2024-01-12:abc12345",
    )

    assert record["sim_id"] == 77
    assert record["status"]["status"] == "completed"
    assert [call[1] for call in calls] == [
        "/dashboard/sim/idempotency?key=continue%3A12%3A2024-01-12%3Aabc12345",
        "/dashboard/sim/status/77",
        "/dashboard/sim/result/77",
    ]
    assert len(list((tmp_path / "ops").glob("*.json"))) == 1


def test_explicit_continuation_key_distinguishes_parent_books():
    common = dict(
        root_run_id=12,
        end=date(2024, 1, 12),
        tickers=["AAA", "SPY"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="deepseek-v4.1-flash",
    )

    implicit = ops._continuation_idempotency_key(**common)
    parent_a = ops._continuation_idempotency_key(**common, parent_run_id=12)
    parent_b = ops._continuation_idempotency_key(**common, parent_run_id=13)

    assert len({implicit, parent_a, parent_b}) == 3
    assert parent_a == ops._continuation_idempotency_key(**common, parent_run_id=12)


def test_continue_replays_saved_end_after_chain_advanced(tmp_path, monkeypatch):
    latest = {
        "id": 14,
        "status": "completed",
        "end_date": "2024-01-15",
        "carried_from_run_id": 13,
        "tickers": ["AAA", "SPY"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "newer-model",
        "initial_capital": 102000.0,
    }
    expected_key = ops._continuation_idempotency_key(
        root_run_id=12,
        parent_run_id=12,
        end=date(2024, 1, 12),
        tickers=["AAA", "SPY"],
        benchmark="SPY",
        connection="sub2api opencode go",
        model="override-model",
    )
    paths = []
    lookups = []

    def fake_api(method, path, payload=None):
        paths.append(path)
        if path == "/dashboard/sim/runs":
            return {"runs": [latest]}
        if path == "/dashboard/sim/result/14":
            return {"valuation_date": "2024-01-15", "final_nav": 102000.0}
        if path == "/dashboard/sim/lineage/14":
            return {
                "run_id": 14,
                "parent": {
                    "id": 13,
                    "end_date": "2024-01-12",
                    "carried_from_run_id": 12,
                    "tickers": ["AAA", "SPY"],
                    "benchmark": "SPY",
                    "llm_connection_name": "sub2api opencode go",
                    "model": "override-model",
                },
                "children": [],
            }
        if path == "/dashboard/sim/lineage/13":
            return {
                "run_id": 13,
                "parent": {
                    "id": 12,
                    "end_date": "2024-01-10",
                    "carried_from_run_id": None,
                    "tickers": ["AAA", "SPY"],
                    "benchmark": "SPY",
                    "llm_connection_name": "sub2api opencode go",
                    "model": "parent-model",
                },
                "children": [],
            }
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        if path.startswith("/dashboard/sim/idempotency"):
            lookups.append(path)
            return (
                {"found": True, "sim_id": 13}
                if path
                == f"/dashboard/sim/idempotency?key={quote(expected_key, safe='')}"
                else {"found": False, "sim_id": None}
            )
        if path == "/dashboard/sim/status/13":
            return {"status": "completed", "current_day": 2, "total_days": 2}
        if path == "/dashboard/sim/result/13":
            return {"valuation_date": "2024-01-12", "final_nav": 101500.0}
        raise AssertionError(path)

    def fail(*args, **kwargs):
        raise AssertionError("a saved continuation must replay without a new submission")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fail)
    monkeypatch.setattr(ops, "OUT_DIR", tmp_path / "ops")
    args = SimpleNamespace(
        from_run=None,
        end="2024-01-12",
        connection=None,
        model=None,
        concurrency=1,
        name=None,
    )

    assert ops.cmd_continue(args) == 0
    assert "/dashboard/sim/preflight" not in paths
    assert lookups[-1] == f"/dashboard/sim/idempotency?key={quote(expected_key, safe='')}"
    assert len(list((tmp_path / "ops").glob("*.json"))) == 1


def test_continue_rejects_new_earlier_end_without_replay(monkeypatch):
    latest = {
        "id": 14,
        "status": "completed",
        "end_date": "2024-01-15",
        "carried_from_run_id": 13,
        "tickers": ["AAA", "SPY"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "initial_capital": 102000.0,
    }

    def fake_api(method, path, payload=None):
        if path == "/dashboard/sim/runs":
            return {"runs": [latest]}
        if path == "/dashboard/sim/result/14":
            return {"valuation_date": "2024-01-15", "final_nav": 102000.0}
        if path == "/dashboard/sim/lineage/14":
            return {
                "run_id": 14,
                "parent": {
                    "id": 13,
                    "end_date": "2024-01-12",
                    "carried_from_run_id": 12,
                },
                "children": [],
            }
        if path == "/dashboard/sim/lineage/13":
            return {
                "run_id": 13,
                "parent": {
                    "id": 12,
                    "end_date": "2024-01-10",
                    "carried_from_run_id": None,
                },
                "children": [],
            }
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": []}
        if path.startswith("/dashboard/sim/idempotency"):
            return {"found": False, "sim_id": None}
        raise AssertionError(path)

    def fail(*args, **kwargs):
        raise AssertionError("an earlier new end must not be submitted")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fail)
    args = SimpleNamespace(
        from_run=None,
        end="2024-01-12",
        connection=None,
        model=None,
        concurrency=1,
        name=None,
    )

    try:
        ops.cmd_continue(args)
    except ValueError as exc:
        assert "must be after parent valuation date" in str(exc)
    else:
        raise AssertionError("expected an earlier new end to be rejected")


def test_continue_rejects_new_same_day_continuation(monkeypatch):
    child = {
        "id": 13,
        "status": "completed",
        "end_date": "2024-01-12",
        "carried_from_run_id": 12,
        "tickers": ["AAA", "SPY"],
        "benchmark": "SPY",
        "llm_connection_name": "sub2api opencode go",
        "model": "deepseek-v4.1-flash",
        "initial_capital": 101250.0,
    }
    parent = {
        **child,
        "id": 12,
        "end_date": "2024-01-10",
        "carried_from_run_id": None,
        "initial_capital": 100000.0,
    }

    def fake_api(method, path, payload=None):
        if path == "/dashboard/sim/runs":
            return {"runs": [child, parent]}
        if path == "/dashboard/sim/result/13":
            return {"valuation_date": "2024-01-12", "final_nav": 101250.0}
        if path == "/dashboard/sim/lineage/13":
            return {"run_id": 13, "parent": parent, "children": []}
        if path == "/dashboard/sim/lineage/12":
            return {"run_id": 12, "parent": None, "children": [child]}
        if path.startswith("/dashboard/sim/idempotency"):
            return {"found": False, "sim_id": None}
        raise AssertionError(path)

    def fail(*args, **kwargs):
        raise AssertionError("a same-day new continuation must not be submitted")

    monkeypatch.setattr(ops, "api", fake_api)
    monkeypatch.setattr(ops, "run_simulation", fail)
    args = SimpleNamespace(
        from_run=None,
        end="2024-01-12",
        connection=None,
        model=None,
        concurrency=2,
        name=None,
    )

    try:
        ops.cmd_continue(args)
    except ValueError as exc:
        assert "must be after parent valuation date" in str(exc)
    else:
        raise AssertionError("expected a same-day new end to be rejected")


def test_continuation_covering_run_uses_exact_end():
    chain = [
        {"id": 14, "end_date": "2024-01-15"},
        {"id": 13, "end_date": "2024-01-12"},
        {"id": 12, "end_date": "2024-01-10"},
    ]

    assert ops._continuation_covering_run(chain, date(2024, 1, 12))["id"] == 13
    assert ops._continuation_covering_run(chain, date(2024, 1, 11)) is None


def test_continuation_rejects_sibling_branch_replay(monkeypatch):
    def fake_api(method, path, payload=None):
        if path == "/dashboard/sim/lineage/13":
            return {"run_id": 13, "parent": {"id": 12}, "children": []}
        raise AssertionError(path)

    monkeypatch.setattr(ops, "api", fake_api)

    assert not ops._is_selected_continuation(
        existing=13,
        selected_id=14,
        chain_ids={14, 12},
    )


def test_wait_sim_stops_on_cancelled_replay(monkeypatch):
    monkeypatch.setattr(ops, "api", lambda *args, **kwargs: {"status": "cancelled"})
    clock = iter(range(0, 10**9, 10))
    monkeypatch.setattr(ops.time, "time", lambda: next(clock))
    monkeypatch.setattr(ops.time, "sleep", lambda seconds: None)

    assert ops.wait_sim(5)["status"] == "cancelled"
