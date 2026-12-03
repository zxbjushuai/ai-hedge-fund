"""Simulation submissions can be replayed without creating duplicate runs."""

import json
from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import SimRun
from hedge_fund.simulation.runner import SimRunner
from hedge_fund.simulation.test_carried_book import _run_parent
from research_app.backend.routes import simulations
from research_app.backend.routes.schemas import SimRunRequest


def _request(key: str) -> SimRunRequest:
    return SimRunRequest(
        tickers=["AAA"],
        benchmark="SPY",
        start_date=date(2024, 1, 10),
        end_date=date(2024, 1, 11),
        initial_capital=1000.0,
        idempotency_key=key,
        confirm_cost=True,
    )


def test_sim_run_replays_existing_key_before_preflight(tmp_path, monkeypatch):
    db_path = str(tmp_path / "idempotent.db")
    init_db(db_path)
    with get_session(db_path) as session:
        run = SimRun(
            name="paper:one",
            tickers=json.dumps(["AAA"]),
            benchmark="SPY",
            start_date="2024-01-10",
            end_date="2024-01-11",
            initial_capital=1000.0,
            status="completed",
            idempotency_key="paper:one",
        )
        session.add(run)
        session.commit()
        run_id = run.id

    monkeypatch.setattr(simulations, "_DB_PATH", db_path)

    def fail_preflight(*args, **kwargs):
        raise AssertionError("idempotent replay must not run preflight")

    monkeypatch.setattr(simulations, "_simulation_preflight", fail_preflight)

    assert simulations.sim_run(_request("paper:one")) == {
        "sim_id": run_id,
        "status": "deduplicated",
    }


def test_runner_persists_key_and_rejects_duplicate_insert(tmp_path):
    db_path, spec_path, _ = _run_parent(tmp_path)
    kwargs = dict(
        tickers=["AAA"],
        start_date="2024-01-10",
        end_date="2024-01-12",
        initial_capital=1000.0,
        benchmark="SPY",
        db_path=db_path,
        fund_spec_path=spec_path,
        fee_rate=0.0,
        idempotency_key="paper:duplicate",
    )

    sim_id = SimRunner.create(**kwargs)
    with get_session(db_path) as session:
        assert session.get(SimRun, sim_id).idempotency_key == "paper:duplicate"

    with pytest.raises(IntegrityError):
        SimRunner.create(**kwargs)

    second_id = SimRunner.create(**{**kwargs, "idempotency_key": "paper:duplicate-2"})
    assert second_id != sim_id


def test_sim_run_returns_winner_when_duplicate_insert_races(tmp_path, monkeypatch):
    db_path = str(tmp_path / "race.db")
    init_db(db_path)
    with get_session(db_path) as session:
        run = SimRun(
            name="paper:race",
            tickers=json.dumps(["AAA"]),
            benchmark="SPY",
            start_date="2024-01-10",
            end_date="2024-01-11",
            initial_capital=1000.0,
            status="pending",
            idempotency_key="paper:race",
        )
        session.add(run)
        session.commit()
        run_id = run.id

    monkeypatch.setattr(simulations, "_DB_PATH", db_path)
    monkeypatch.setattr(
        simulations,
        "_simulation_preflight",
        lambda *args, **kwargs: {
            "provider": "none",
            "model": "none",
            "estimated_llm_calls": 0,
            "estimate_kind": "test",
            "trading_days": 2,
        },
    )

    def lose_insert_race(self, *args, **kwargs):
        raise IntegrityError("INSERT INTO sim_run", {}, Exception("unique"))

    monkeypatch.setattr(SimRunner, "create", lose_insert_race)

    assert simulations.sim_run(_request("paper:race")) == {
        "sim_id": run_id,
        "status": "deduplicated",
    }


def test_idempotency_lookup_route_reports_existing_and_missing(tmp_path, monkeypatch):
    db_path = str(tmp_path / "lookup.db")
    init_db(db_path)
    with get_session(db_path) as session:
        run = SimRun(
            name="paper:lookup",
            tickers=json.dumps(["AAA"]),
            benchmark="SPY",
            start_date="2024-01-10",
            end_date="2024-01-11",
            initial_capital=1000.0,
            status="completed",
            idempotency_key="paper:lookup",
        )
        session.add(run)
        session.commit()
        run_id = run.id

    monkeypatch.setattr(simulations, "_DB_PATH", db_path)

    assert simulations.sim_idempotency("paper:lookup") == {
        "found": True,
        "sim_id": run_id,
    }
    assert simulations.sim_idempotency("paper:missing") == {
        "found": False,
        "sim_id": None,
    }
