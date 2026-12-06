from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hedge_fund.data.cache_service import us_sessions
from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import (
    CacheCoverage,
    PriceCache,
    SimCycleRecord,
    SimNavSnapshot,
    SimRun,
)
from hedge_fund.simulation.paper_session import plan_paper_session

SIGNAL_DATE = "2024-01-05"
EXECUTION_DATE = "2024-01-08"


def _stamp(hours_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _seed_run(
    db: Path,
    *,
    valuation_date: str = SIGNAL_DATE,
    carryable: bool = True,
    name: str = "paper-parent",
) -> int:
    init_db(str(db))
    with get_session(str(db)) as session:
        run = SimRun(
            name=name,
            tickers=json.dumps(["AAA", "BBB"]),
            benchmark="SPY",
            llm_provider="custom",
            llm_connection_id=4,
            llm_connection_name="sub2api opencode go",
            llm_model="deepseek-v4.1-flash",
            llm_protocol="openai_chat_completions",
            llm_base_url="http://127.0.0.1:18080/v1",
            start_date="2024-01-02",
            end_date=valuation_date,
            initial_capital=100_000.0,
            final_nav=101_000.0,
            status="completed",
            completed_at=_stamp(),
        )
        session.add(run)
        session.flush()
        session.add(
            SimNavSnapshot(
                sim_run_id=run.id,
                cycle_date=valuation_date,
                nav=101_000.0,
                cash=90_000.0,
                equity=101_000.0,
                positions_json=json.dumps({"AAA": 10}),
            )
        )
        if carryable:
            session.add(
                SimCycleRecord(
                    sim_run_id=run.id,
                    cycle_number=1,
                    signal_date="2024-01-04",
                    execution_date=valuation_date,
                    status="completed",
                    universe=json.dumps(["AAA", "BBB"]),
                    payload=json.dumps({"cash": 90_000.0, "nav": 101_000.0, "positions": {"AAA": 10}}),
                )
            )
        session.commit()
        return run.id


def _seed_prices(
    db: Path,
    ticker: str,
    *,
    missing: tuple[str, ...] = (),
    fetched_hours_ago: int = 0,
    dates: tuple[str, ...] = (SIGNAL_DATE, EXECUTION_DATE),
) -> None:
    with get_session(str(db)) as session:
        for day in dates:
            if day in missing:
                continue
            session.add(
                PriceCache(
                    ticker=ticker,
                    date=day,
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.5,
                    adjusted_close=100.5,
                    volume=1000,
                    source="test",
                    price_mode="raw",
                )
            )
        session.add(
            CacheCoverage(
                market="US",
                ticker=ticker,
                data_kind="prices",
                requested_start=dates[0],
                requested_end=dates[-1],
                actual_start=dates[0],
                actual_end=dates[-1],
                row_count=len(dates) - len(missing),
                expected_sessions=len(dates),
                missing_sessions=len(missing),
                status="complete",
                fetched_at=_stamp(fetched_hours_ago),
            )
        )
        session.commit()


def _ready_db(tmp_path: Path) -> tuple[Path, int]:
    db = tmp_path / "paper.db"
    parent_id = _seed_run(db)
    for ticker in ("SPY", "AAA", "BBB"):
        _seed_prices(db, ticker)
    return db, parent_id


def test_plan_ready_uses_parent_close_as_signal_and_next_session_as_execution(tmp_path):
    db, parent_id = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "ready"
    assert plan["parent_run"]["id"] == parent_id
    assert plan["parent_run"]["llm_provider"] == "custom"
    assert plan["parent_run"]["llm_connection_id"] == 4
    assert plan["parent_run"]["llm_connection_name"] == "sub2api opencode go"
    assert plan["parent_run"]["llm_model"] == "deepseek-v4.1-flash"
    assert plan["parent_run"]["llm_protocol"] == "openai_chat_completions"
    assert plan["parent_run"]["llm_base_url"] == "http://127.0.0.1:18080/v1"
    assert plan["session"] == {
        "signal_date": SIGNAL_DATE,
        "execution_date": EXECUTION_DATE,
        "valuation_date": EXECUTION_DATE,
        "market_open": False,
        "market_close_at": "2024-01-08T21:00:00+00:00",
    }
    assert plan["continuation"] == {
        "start_date": SIGNAL_DATE,
        "end_date": EXECUTION_DATE,
        "carried_from_run_id": parent_id,
        "tickers": ["AAA", "BBB"],
        "benchmark": "SPY",
    }
    assert plan["data"]["status"] == "ready"
    assert plan["data"]["force_refresh"] is False
    assert plan["data"]["tickers"] == [
        {"ticker": "SPY", "status": "ready", "missing_dates": [], "fetch_start": None, "fetch_end": None, "fetch_force": False},
        {"ticker": "AAA", "status": "ready", "missing_dates": [], "fetch_start": None, "fetch_end": None, "fetch_force": False},
        {"ticker": "BBB", "status": "ready", "missing_dates": [], "fetch_start": None, "fetch_end": None, "fetch_force": False},
    ]
    assert plan["next_action"] == "continue"


def test_plan_catches_up_all_closed_sessions_in_one_bounded_run(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    sessions = us_sessions(SIGNAL_DATE, "2024-01-12")
    for ticker in ("SPY", "AAA", "BBB"):
        _seed_prices(db, ticker, dates=tuple(sessions))

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 12, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-12",
    )

    expected_sessions = [day for day in sessions if day > SIGNAL_DATE]
    assert plan["status"] == "ready"
    assert plan["session"]["execution_date"] == "2024-01-12"
    assert plan["continuation"]["start_date"] == SIGNAL_DATE
    assert plan["continuation"]["end_date"] == "2024-01-12"
    assert plan["data"]["required_start"] == SIGNAL_DATE
    assert plan["data"]["required_end"] == "2024-01-12"
    assert plan["data"]["required_sessions"] == sessions
    assert plan["catch_up"] == {
        "max_sessions": 20,
        "eligible_sessions": expected_sessions,
        "eligible_session_count": 5,
        "selected_sessions": expected_sessions,
        "selected_session_count": 5,
        "pending_session": None,
        "limit_exceeded": False,
    }


def test_plan_requires_explicit_limit_for_a_long_missed_session_gap(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    eligible = [day for day in us_sessions(SIGNAL_DATE, "2024-01-12") if day > SIGNAL_DATE]

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 12, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-12",
        max_sessions=2,
    )

    assert plan["status"] == "catch_up_limit_exceeded"
    assert plan["next_action"] == "raise_catch_up_limit"
    assert "2" in plan["reason"]
    assert "5" in plan["reason"]
    assert plan["continuation"] is None
    assert plan["data"]["status"] == "not_checked"
    assert plan["catch_up"] == {
        "max_sessions": 2,
        "eligible_sessions": eligible,
        "eligible_session_count": 5,
        "selected_sessions": [],
        "selected_session_count": 0,
        "pending_session": None,
        "limit_exceeded": True,
    }


def test_plan_excludes_an_unclosed_target_session_from_catch_up(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    sessions = us_sessions(SIGNAL_DATE, "2024-01-11")
    for ticker in ("SPY", "AAA", "BBB"):
        _seed_prices(db, ticker, dates=tuple(sessions))

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 12, 17, 0, tzinfo=timezone.utc),
        target_date="2024-01-12",
    )

    expected_sessions = [day for day in sessions if day > SIGNAL_DATE]
    assert plan["status"] == "ready"
    assert plan["session"]["execution_date"] == "2024-01-11"
    assert plan["continuation"]["end_date"] == "2024-01-11"
    assert plan["catch_up"]["selected_sessions"] == expected_sessions
    assert plan["catch_up"]["pending_session"] == "2024-01-12"
    assert "2024-01-12" not in plan["data"]["required_sessions"]


def test_plan_selects_newest_carryable_completed_run(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db, name="older")
    newest = _seed_run(db, name="newest")
    with get_session(str(db)) as session:
        session.add(
            SimRun(
                name="newer-but-not-carryable",
                tickers=json.dumps(["AAA"]),
                benchmark="SPY",
                start_date="2024-01-02",
                end_date="2024-01-09",
                initial_capital=100_000.0,
                final_nav=100_500.0,
                status="completed",
                completed_at=_stamp(),
            )
        )
        session.commit()

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 10, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-10",
    )

    assert plan["status"] == "waiting_for_data"
    assert plan["parent_run"]["id"] == newest


@pytest.mark.parametrize(
    "latest_payload",
    [None, json.dumps({"cash": 1.0, "nav": 1.0, "positions": {}})],
)
def test_plan_skips_newer_run_with_unusable_latest_cycle(tmp_path, latest_payload):
    db = tmp_path / "paper.db"
    older = _seed_run(db, name="older")
    newer = _seed_run(db, name="newer")
    with get_session(str(db)) as session:
        session.add(
            SimCycleRecord(
                sim_run_id=newer,
                cycle_number=2,
                signal_date=EXECUTION_DATE,
                execution_date=EXECUTION_DATE,
                status="completed",
                universe=json.dumps(["AAA", "BBB"]),
                payload=latest_payload,
            )
        )
        session.commit()

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 10, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-10",
    )

    assert plan["parent_run"]["id"] == older


def test_plan_reports_missing_execution_bar(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    _seed_prices(db, "SPY")
    _seed_prices(db, "AAA", missing=(EXECUTION_DATE,))
    _seed_prices(db, "BBB")

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "waiting_for_data"
    assert plan["data"]["status"] == "missing"
    aaa = next(item for item in plan["data"]["tickers"] if item["ticker"] == "AAA")
    assert aaa == {
        "ticker": "AAA",
        "status": "missing",
        "missing_dates": [EXECUTION_DATE],
        "fetch_start": EXECUTION_DATE,
        "fetch_end": EXECUTION_DATE,
        "fetch_force": True,
    }
    assert plan["data"]["force_refresh"] is True
    assert plan["next_action"] == "fetch_prices"


def test_plan_reports_missing_bar_without_coverage_as_normal_fetch(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    _seed_prices(db, "SPY")
    _seed_prices(db, "BBB")

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    aaa = next(item for item in plan["data"]["tickers"] if item["ticker"] == "AAA")
    assert aaa == {
        "ticker": "AAA",
        "status": "missing",
        "missing_dates": [SIGNAL_DATE, EXECUTION_DATE],
        "fetch_start": SIGNAL_DATE,
        "fetch_end": EXECUTION_DATE,
        "fetch_force": False,
    }
    assert plan["data"]["force_refresh"] is False
    assert plan["next_action"] == "fetch_prices"


def test_plan_reports_stale_complete_coverage(tmp_path):
    db = tmp_path / "paper.db"
    _seed_run(db)
    for ticker in ("SPY", "AAA", "BBB"):
        _seed_prices(db, ticker, fetched_hours_ago=48)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "waiting_for_data"
    assert plan["data"]["status"] == "stale"
    assert plan["data"]["force_refresh"] is False
    assert {item["status"] for item in plan["data"]["tickers"]} == {"stale"}
    assert {item["fetch_start"] for item in plan["data"]["tickers"]} == {SIGNAL_DATE}
    assert {item["fetch_force"] for item in plan["data"]["tickers"]} == {False}


def test_plan_reports_market_closed_before_next_session(tmp_path):
    db, _ = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 6, 15, 0, tzinfo=timezone.utc),
        target_date="2024-01-06",
    )

    assert plan["status"] == "market_closed"
    assert plan["session"]["execution_date"] == EXECUTION_DATE
    assert plan["data"]["status"] == "not_checked"
    assert plan["next_action"] == "wait_for_market"


def test_plan_waits_for_session_close(tmp_path):
    db, _ = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 17, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "waiting_for_close"
    assert plan["session"]["market_close_at"] == "2024-01-08T21:00:00+00:00"
    assert plan["data"]["status"] == "not_checked"
    assert plan["next_action"] == "wait_for_close"


def test_plan_waits_when_session_close_cannot_be_resolved(tmp_path, monkeypatch):
    db, _ = _ready_db(tmp_path)
    monkeypatch.setattr(
        "hedge_fund.simulation.paper_session.us_session_hours",
        lambda session_date: None,
    )

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "market_closed"
    assert plan["data"]["status"] == "not_checked"
    assert plan["next_action"] == "wait_for_market"


def test_plan_waits_for_close_even_when_target_is_later(tmp_path):
    db, _ = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 15, 0, tzinfo=timezone.utc),
        target_date="2024-01-10",
    )

    assert plan["status"] == "waiting_for_close"
    assert plan["session"]["market_open"] is True
    assert plan["session"]["market_close_at"] == "2024-01-08T21:00:00+00:00"
    assert plan["data"]["status"] == "not_checked"


def test_plan_does_not_call_the_market_open_before_the_opening_bell(tmp_path):
    db, _ = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 12, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "waiting_for_close"
    assert plan["session"]["market_open"] is False
    assert plan["session"]["market_close_at"] == "2024-01-08T21:00:00+00:00"


def test_plan_reports_already_current_parent(tmp_path):
    db, parent_id = _ready_db(tmp_path)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 5, 22, 0, tzinfo=timezone.utc),
        target_date=SIGNAL_DATE,
    )

    assert plan["status"] == "already_current"
    assert plan["parent_run"]["id"] == parent_id
    assert plan["session"]["execution_date"] is None
    assert plan["next_action"] == "none"


def test_plan_requires_a_carryable_parent(tmp_path):
    db = tmp_path / "paper.db"
    parent_id = _seed_run(db, carryable=False)

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
        parent_run_id=parent_id,
    )

    assert plan["status"] == "parent_not_carryable"
    assert plan["parent_run"]["id"] == parent_id
    assert plan["session"]["execution_date"] is None
    assert plan["data"]["status"] == "not_checked"


def test_plan_reports_no_parent(tmp_path):
    db = tmp_path / "empty.db"
    init_db(str(db))

    plan = plan_paper_session(
        str(db),
        as_of=datetime(2024, 1, 8, 22, 0, tzinfo=timezone.utc),
        target_date="2024-01-08",
    )

    assert plan["status"] == "no_parent"
    assert plan["parent_run"] is None
    assert plan["next_action"] == "create_parent"
