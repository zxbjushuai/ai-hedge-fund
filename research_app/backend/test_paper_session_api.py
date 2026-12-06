from datetime import date, datetime, timezone

import pytest
from fastapi import HTTPException

from research_app.backend.routes import simulations


def test_paper_session_route_forwards_optional_filters(monkeypatch):
    captured = {}

    def fake_plan(db_path, **kwargs):
        captured["db_path"] = db_path
        captured.update(kwargs)
        return {"status": "ready"}

    monkeypatch.setattr(simulations, "_DB_PATH", "/tmp/test-fund.db")
    monkeypatch.setattr(
        "hedge_fund.simulation.paper_session.plan_paper_session",
        fake_plan,
    )

    result = simulations.sim_paper_session_plan(
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date=date(2024, 1, 8),
        parent_run_id=12,
        max_sessions=25,
    )

    assert result == {"status": "ready"}
    assert captured == {
        "db_path": "/tmp/test-fund.db",
        "as_of": datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        "target_date": date(2024, 1, 8),
        "parent_run_id": 12,
        "max_sessions": 25,
    }


def test_paper_session_route_maps_validation_errors_to_422(monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("bad target")

    monkeypatch.setattr(
        "hedge_fund.simulation.paper_session.plan_paper_session",
        fail,
    )

    with pytest.raises(HTTPException) as exc:
        simulations.sim_paper_session_plan(parent_run_id=999)

    assert exc.value.status_code == 422
    assert exc.value.detail == "bad target"
