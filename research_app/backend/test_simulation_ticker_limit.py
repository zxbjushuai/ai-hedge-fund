"""Boundary coverage for the simulation ticker limit."""

from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

import scripts.aihf_ops as ops
from hedge_fund.simulation.runner import SimRunner
from research_app.backend.routes.schemas import SimRunRequest

LIMIT = 100
LEGACY_PIPELINE = Path(__file__).resolve().parents[2] / "scripts" / "daily-pipeline.py"


def _tickers(count: int) -> list[str]:
    return [f"T{index:03d}" for index in range(count)]


def _request(tickers: list[str]) -> SimRunRequest:
    return SimRunRequest(
        tickers=tickers,
        benchmark="SPY",
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 31),
        initial_capital=100_000,
    )


def test_simulation_request_accepts_the_limit_and_rejects_more():
    request = _request(_tickers(LIMIT))
    assert len(request.tickers) == LIMIT

    with pytest.raises(ValidationError):
        _request(_tickers(LIMIT + 1))


def test_engine_rejects_a_universe_over_the_limit_before_db_work(tmp_path: Path):
    db_path = tmp_path / "limit.db"
    with pytest.raises(ValueError, match=str(LIMIT)):
        SimRunner.create(
            tickers=_tickers(LIMIT + 1),
            start_date="2024-01-02",
            end_date="2024-01-31",
            initial_capital=100_000,
            db_path=str(db_path),
            fund_spec_path=str(tmp_path / "missing-fund.yaml"),
        )
    assert not db_path.exists()


def test_ops_loader_keeps_the_full_limit_and_never_truncates(monkeypatch):
    raw = ",".join(_tickers(LIMIT))
    assert ops.load_tickers(raw) == _tickers(LIMIT)

    with pytest.raises(SystemExit, match=str(LIMIT)):
        ops.load_tickers(",".join(_tickers(LIMIT + 1)))


def test_matrix_parser_accepts_the_limit_and_rejects_more():
    assert ops._matrix_tickers(_tickers(LIMIT), "limit-run") == _tickers(LIMIT)

    with pytest.raises(ValueError, match=str(LIMIT)):
        ops._matrix_tickers(_tickers(LIMIT + 1), "limit-run")


def test_legacy_daily_pipeline_keeps_the_limit_and_never_truncates(monkeypatch):
    spec = importlib.util.spec_from_file_location("legacy_daily_pipeline", LEGACY_PIPELINE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setenv("AIHF_TICKERS", ",".join(_tickers(LIMIT)))
    assert module.load_universe() == _tickers(LIMIT)

    monkeypatch.setenv("AIHF_TICKERS", ",".join(_tickers(LIMIT + 1)))
    with pytest.raises(SystemExit, match=str(LIMIT)):
        module.load_universe()
