import json
from types import SimpleNamespace

import scripts.aihf_ops as ops


def test_plan_command_prints_json_and_forwards_filters(monkeypatch, capsys):
    calls = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        return {
            "status": "waiting_for_data",
            "parent_run": {"id": 12},
            "session": {"execution_date": "2024-01-08"},
            "data": {"status": "stale"},
            "next_action": "fetch_prices",
        }

    monkeypatch.setattr(ops, "api", fake_api)
    args = SimpleNamespace(
        as_of="2024-01-08T22:00:00+00:00",
        target_date="2024-01-08",
        from_run=12,
        max_sessions=None,
        json=True,
    )

    assert ops.cmd_plan(args) == 0
    assert calls == [
        (
            "GET",
            "/dashboard/sim/paper-session/plan?as_of=2024-01-08T22%3A00%3A00%2B00%3A00&target_date=2024-01-08&parent_run_id=12",
            None,
        )
    ]
    assert json.loads(capsys.readouterr().out)["next_action"] == "fetch_prices"


def test_plan_command_human_summary_identifies_wait_reason(monkeypatch, capsys):
    monkeypatch.setattr(
        ops,
        "api",
        lambda *args, **kwargs: {
            "status": "market_closed",
            "reason": "next US trading session is 2024-01-08",
            "parent_run": {"id": 12},
            "session": {
                "signal_date": "2024-01-05",
                "execution_date": "2024-01-08",
                "valuation_date": "2024-01-08",
            },
            "data": {
                "status": "missing",
                "force_refresh": True,
                "tickers": [{"ticker": "AAA", "fetch_force": True}],
            },
            "next_action": "wait_for_market",
        },
    )
    args = SimpleNamespace(
        as_of=None,
        target_date=None,
        from_run=None,
        max_sessions=None,
        json=False,
    )

    assert ops.cmd_plan(args) == 0
    output = capsys.readouterr().out
    assert "paper session: market_closed" in output
    assert "signal 2024-01-05 -> execute/value 2024-01-08" in output
    assert "force refresh: AAA" in output
    assert "next action: wait_for_market" in output
