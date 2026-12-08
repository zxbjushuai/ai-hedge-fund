"""Restart-safe resume from the last committed cycle; deterministic, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from hedge_fund.persistence.database import get_session
from hedge_fund.persistence.models import (
    SimCycleRecord,
    SimNavSnapshot,
    SimRun,
    SimTradeLog,
)
from hedge_fund.simulation import runner as runner_module
from hedge_fund.simulation.carried import CarriedBook
from hedge_fund.simulation.resume import (
    load_resume_point,
    ResumeError,
    ResumePoint,
    SimulationNotResumable,
)
from hedge_fund.simulation.runner import SimRunner
from hedge_fund.simulation.test_carried_book import _seed_market, _write_spec


def _create_runner(tmp_path: Path) -> tuple[str, str, int, SimRunner]:
    db_path = str(tmp_path / "resume.db")
    spec_path = tmp_path / "fund.yaml"
    _write_spec(spec_path)
    _seed_market(db_path)
    sim_id = SimRunner.create(
        tickers=["AAA"],
        start_date="2024-01-04",
        end_date="2024-01-12",
        initial_capital=1000.0,
        benchmark="SPY",
        db_path=db_path,
        fund_spec_path=str(spec_path),
        fee_rate=0.0,
    )
    runner = SimRunner._get(sim_id)
    assert runner is not None
    return db_path, str(spec_path), sim_id, runner


def test_resume_continues_from_last_committed_book_without_duplicates(
    tmp_path: Path, monkeypatch,
):
    db_path, spec_path, sim_id, runner = _create_runner(tmp_path)
    original_run_cycle = runner_module.run_cycle

    def fail_on_second_execution(*args, **kwargs):
        if kwargs.get("execution_date") == "2024-01-09":
            raise RuntimeError("transient provider outage")
        return original_run_cycle(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_cycle", fail_on_second_execution)
    runner._run()

    with get_session(db_path) as session:
        failed = session.get(SimRun, sim_id)
        assert failed.status == "failed"
        cycles = session.execute(
            select(SimCycleRecord)
            .where(SimCycleRecord.sim_run_id == sim_id)
            .order_by(SimCycleRecord.cycle_number)
        ).scalars().all()
        navs = session.execute(
            select(SimNavSnapshot)
            .where(SimNavSnapshot.sim_run_id == sim_id)
            .order_by(SimNavSnapshot.cycle_date)
        ).scalars().all()
        assert failed.fee_rate == pytest.approx(0.0)
        assert [row.status for row in cycles] == ["completed", "completed", "failed"]
        assert [row.cycle_number for row in cycles] == [1, 2, 3]
        assert [row.cycle_date for row in navs] == [
            "2024-01-04", "2024-01-05", "2024-01-08",
        ]
        committed_book = json.loads(cycles[1].payload)
        committed_cash = committed_book["cash"]
        committed_positions = committed_book["positions"]

    point = load_resume_point(db_path, sim_id)
    assert point.book.cycle_number == 2
    assert point.book.valuation_date == "2024-01-08"
    assert point.book.cash == pytest.approx(committed_cash)
    assert point.book.positions == committed_positions
    assert point.next_cycle_number == 3

    monkeypatch.setattr(runner_module, "run_cycle", original_run_cycle)
    SimRunner.resume(point, db_path, spec_path)
    resumed = SimRunner._get(sim_id)
    assert resumed is not None
    resumed._run()

    with get_session(db_path) as session:
        run = session.get(SimRun, sim_id)
        cycles = session.execute(
            select(SimCycleRecord)
            .where(SimCycleRecord.sim_run_id == sim_id)
            .order_by(SimCycleRecord.cycle_number)
        ).scalars().all()
        navs = session.execute(
            select(SimNavSnapshot)
            .where(SimNavSnapshot.sim_run_id == sim_id)
            .order_by(SimNavSnapshot.cycle_date)
        ).scalars().all()
        trades = session.execute(
            select(SimTradeLog)
            .where(SimTradeLog.sim_run_id == sim_id)
            .order_by(SimTradeLog.cycle_date, SimTradeLog.ticker)
        ).scalars().all()

    assert run.status == "completed"
    assert run.current_day == run.total_days == 7
    assert run.final_nav == pytest.approx(navs[-1].nav)
    assert [row.cycle_number for row in cycles] == [1, 2, 3, 4, 5, 6]
    assert all(row.status == "completed" for row in cycles)
    assert all(row.payload is not None and row.error_message is None for row in cycles)
    assert [row.cycle_date for row in navs] == [
        "2024-01-04", "2024-01-05", "2024-01-08",
        "2024-01-09", "2024-01-10", "2024-01-11", "2024-01-12",
    ]
    assert len({row.cycle_date for row in navs}) == len(navs) == 7
    assert len({
        (row.cycle_date, row.ticker, row.side) for row in trades
    }) == len(trades)


def test_resume_point_rejects_runs_without_a_committed_cycle(tmp_path: Path):
    db_path = str(tmp_path / "status.db")
    with get_session(db_path) as session:
        failed = SimRun(
            tickers='["AAA"]', benchmark="SPY", start_date="2024-01-04",
            end_date="2024-01-12", initial_capital=1000.0, status="failed",
        )
        completed = SimRun(
            tickers='["AAA"]', benchmark="SPY", start_date="2024-01-04",
            end_date="2024-01-12", initial_capital=1000.0, status="completed",
        )
        session.add_all([failed, completed])
        session.commit()
        failed_id, completed_id = failed.id, completed.id

    with pytest.raises(SimulationNotResumable, match="has no committed cycle"):
        load_resume_point(db_path, failed_id)
    with pytest.raises(SimulationNotResumable, match="not failed"):
        load_resume_point(db_path, completed_id)
    with pytest.raises(LookupError):
        load_resume_point(db_path, completed_id + 1)


def test_resume_start_index_rejects_a_shifted_calendar():
    point = ResumePoint(
        run_id=1,
        tickers=("AAA",),
        benchmark="SPY",
        start_date="2024-01-04",
        end_date="2024-01-12",
        initial_capital=1000.0,
        fee_rate=0.0,
        fund_spec_hash="test-fingerprint",
        carried_from_run_id=None,
        llm_provider=None,
        llm_protocol=None,
        llm_model=None,
        llm_connection_id=None,
        llm_concurrency=1,
        opening_date="2024-01-04",
        book=CarriedBook(
            run_id=1,
            valuation_date="2024-01-08",
            cycle_number=2,
            nav=1010.0,
            cash=500.0,
            positions={"AAA": 50},
            tickers=("AAA",),
            benchmark="SPY",
        ),
    )
    runner = SimRunner(
        sim_run_id=1,
        tickers=["AAA"],
        start_date="2024-01-04",
        end_date="2024-01-12",
        initial_capital=1000.0,
        benchmark="SPY",
        db_path="unused.db",
        fund_spec_path="unused.yaml",
        resume_point=point,
    )

    with pytest.raises(ResumeError, match="calendar shifted"):
        runner._resume_start_index(["2024-01-04", "2024-01-08", "2024-01-09"])
    with pytest.raises(ResumeError, match="missing"):
        runner._resume_start_index(["2024-01-04", "2024-01-05"])


def test_resume_rejects_tampered_book_and_opening_nav(
    tmp_path: Path, monkeypatch,
):
    db_path, _, sim_id, runner = _create_runner(tmp_path)
    original_run_cycle = runner_module.run_cycle

    def fail_on_second_execution(*args, **kwargs):
        if kwargs.get("execution_date") == "2024-01-09":
            raise RuntimeError("transient provider outage")
        return original_run_cycle(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_cycle", fail_on_second_execution)
    runner._run()

    with get_session(db_path) as session:
        cycle = session.execute(
            select(SimCycleRecord).where(
                SimCycleRecord.sim_run_id == sim_id,
                SimCycleRecord.cycle_number == 2,
            )
        ).scalar_one()
        original_payload = cycle.payload
        payload = json.loads(original_payload)
        payload["cash"] = payload["cash"] + 50
        cycle.payload = json.dumps(payload)
        session.commit()

    with pytest.raises(ResumeError, match="payload cash"):
        load_resume_point(db_path, sim_id)

    with get_session(db_path) as session:
        cycle = session.execute(
            select(SimCycleRecord).where(
                SimCycleRecord.sim_run_id == sim_id,
                SimCycleRecord.cycle_number == 2,
            )
        ).scalar_one()
        cycle.payload = original_payload
        opening = session.execute(
            select(SimNavSnapshot)
            .where(SimNavSnapshot.sim_run_id == sim_id)
            .order_by(SimNavSnapshot.cycle_date)
            .limit(1)
        ).scalar_one()
        opening.nav = opening.nav + 10
        session.commit()

    with pytest.raises(ResumeError, match="opening NAV"):
        load_resume_point(db_path, sim_id)


def test_resume_rejects_a_changed_fund_spec(tmp_path: Path, monkeypatch):
    db_path, spec_path, sim_id, runner = _create_runner(tmp_path)
    original_run_cycle = runner_module.run_cycle

    def fail_on_second_execution(*args, **kwargs):
        if kwargs.get("execution_date") == "2024-01-09":
            raise RuntimeError("transient provider outage")
        return original_run_cycle(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_cycle", fail_on_second_execution)
    runner._run()

    point = load_resume_point(db_path, sim_id)
    assert point.fund_spec_hash
    Path(spec_path).write_text(
        Path(spec_path).read_text(encoding="utf-8").replace(
            "rebalance: daily", "rebalance: weekly",
        ),
        encoding="utf-8",
    )

    with pytest.raises(ResumeError, match="fund specification changed"):
        SimRunner.resume(point, db_path, spec_path)


def test_resume_rejects_legacy_runs_without_fee_rate(tmp_path: Path, monkeypatch):
    db_path, _, sim_id, runner = _create_runner(tmp_path)
    original_run_cycle = runner_module.run_cycle

    def fail_on_second_execution(*args, **kwargs):
        if kwargs.get("execution_date") == "2024-01-09":
            raise RuntimeError("transient provider outage")
        return original_run_cycle(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_cycle", fail_on_second_execution)
    runner._run()

    with get_session(db_path) as session:
        run = session.get(SimRun, sim_id)
        run.fee_rate = None
        session.commit()

    with pytest.raises(ResumeError, match="fee rate"):
        load_resume_point(db_path, sim_id)


def test_resume_rejects_legacy_runs_without_fund_spec_hash(
    tmp_path: Path, monkeypatch,
):
    db_path, _, sim_id, runner = _create_runner(tmp_path)
    original_run_cycle = runner_module.run_cycle

    def fail_on_second_execution(*args, **kwargs):
        if kwargs.get("execution_date") == "2024-01-09":
            raise RuntimeError("transient provider outage")
        return original_run_cycle(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_cycle", fail_on_second_execution)
    runner._run()

    with get_session(db_path) as session:
        run = session.get(SimRun, sim_id)
        run.fund_spec_hash = None
        session.commit()

    with pytest.raises(ResumeError, match="fund-spec fingerprint"):
        load_resume_point(db_path, sim_id)
