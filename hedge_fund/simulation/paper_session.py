"""Read-only planning for the next carried-book paper-trading session."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from hedge_fund.data.cache_service import (
    plan_price_fetch,
    us_session_hours,
    us_session_hours_range,
    us_sessions,
)
from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import PriceCache, SimNavSnapshot, SimRun
from hedge_fund.simulation.carried import CarrySourceError, load_carried_book

MARKET_TIMEZONE = "America/New_York"
_NY = ZoneInfo(MARKET_TIMEZONE)
DEFAULT_MAX_CATCH_UP_SESSIONS = 20
MAX_CATCH_UP_SESSIONS = 250


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_date(value: date | str | None) -> date | None:
    if value is None:
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _valuation_date(session, run_id: int) -> str | None:
    return session.execute(select(SimNavSnapshot.cycle_date).where(SimNavSnapshot.sim_run_id == run_id).order_by(SimNavSnapshot.cycle_date.desc()).limit(1)).scalar_one_or_none()


def _carry_error(db_path: str, run: SimRun, valuation_date: str | None) -> str | None:
    if run.status != "completed" or run.final_nav is None or valuation_date is None:
        return f"simulation run {run.id} has no completed closing book"
    try:
        load_carried_book(
            db_path,
            run.id,
            expected_start=valuation_date,
            expected_tickers=json.loads(run.tickers),
            expected_benchmark=(run.benchmark or "SPY"),
        )
    except CarrySourceError as exc:
        return str(exc)
    return None


def _parent_payload(run: SimRun, valuation_date: str | None, carryable: bool) -> dict:
    return {
        "id": run.id,
        "name": run.name,
        "status": run.status,
        "valuation_date": valuation_date,
        "final_nav": run.final_nav,
        "initial_capital": run.initial_capital,
        "tickers": json.loads(run.tickers),
        "benchmark": (run.benchmark or "SPY").strip().upper(),
        "carryable": carryable,
        "llm_provider": run.llm_provider,
        "llm_connection_id": run.llm_connection_id,
        "llm_connection_name": run.llm_connection_name,
        "llm_model": run.llm_model,
        "llm_protocol": run.llm_protocol,
        "llm_base_url": run.llm_base_url,
    }


def _select_parent(
    db_path: str,
    session,
    parent_run_id: int | None,
) -> tuple[SimRun | None, str | None, str | None]:
    if parent_run_id is not None:
        run = session.get(SimRun, parent_run_id)
        if run is None:
            return None, "parent_not_carryable", f"simulation run {parent_run_id} does not exist"
        valuation_date = _valuation_date(session, run.id)
        error = _carry_error(db_path, run, valuation_date)
        if error is not None:
            return run, "parent_not_carryable", error
        return run, None, None

    runs = session.execute(select(SimRun).where(SimRun.status == "completed", SimRun.final_nav.is_not(None)).order_by(SimRun.id.desc()).limit(50)).scalars().all()
    for run in runs:
        valuation_date = _valuation_date(session, run.id)
        if _carry_error(db_path, run, valuation_date) is None:
            return run, None, None
    return None, "no_parent", "no carryable completed simulation run is available"


def _next_session(after: date) -> str | None:
    probe_end = date.fromordinal(after.toordinal() + 31)
    sessions = [day for day in us_sessions(after.isoformat(), probe_end.isoformat()) if day > after.isoformat()]
    return sessions[0] if sessions else None


def _catch_up_sessions(
    observed_at: datetime,
    valuation_date: date,
    target: date,
) -> tuple[list[str], list[str], str | None, tuple[datetime, datetime] | None]:
    """Return eligible closed sessions, all candidates, and the first pending one."""
    probe_start = (valuation_date + timedelta(days=1)).isoformat()
    schedule = us_session_hours_range(probe_start, target.isoformat())
    candidates = [session_date for session_date, _, _ in schedule]
    eligible: list[str] = []
    for session_date, open_at, close_at in schedule:
        if observed_at < close_at:
            return candidates, eligible, session_date, (open_at, close_at)
        eligible.append(session_date)
    return candidates, eligible, None, None


def _price_status(
    db_path: str,
    ticker: str,
    required_sessions: list[str],
    *,
    benchmark: bool,
) -> dict:
    with get_session(db_path) as session:
        rows = (
            session.execute(
                select(PriceCache).where(
                    PriceCache.ticker == ticker,
                    PriceCache.date.in_(required_sessions),
                )
            )
            .scalars()
            .all()
        )
    present = {row.date for row in rows if row.price_mode == "raw" and row.open is not None and row.close is not None and (not benchmark or row.adjusted_close is not None)}
    missing = [day for day in required_sessions if day not in present]
    fetch_plan = plan_price_fetch(
        db_path,
        ticker,
        required_sessions[0],
        required_sessions[-1],
    )
    if missing:
        status = "missing"
        first_missing, last_missing = missing[0], missing[-1]
        covered = fetch_plan["status"] == "fetch" and fetch_plan["fetch_start"] is not None and fetch_plan["fetch_start"] <= first_missing and fetch_plan["fetch_end"] is not None and fetch_plan["fetch_end"] >= last_missing
        fetch_start = fetch_plan["fetch_start"] if covered else first_missing
        fetch_end = fetch_plan["fetch_end"] if covered else last_missing
        fetch_force = not covered
    elif fetch_plan["status"] == "fetch":
        status = "stale"
        fetch_start = fetch_plan["fetch_start"]
        fetch_end = fetch_plan["fetch_end"]
        fetch_force = False
    else:
        status = "ready"
        fetch_start = None
        fetch_end = None
        fetch_force = False
    return {
        "ticker": ticker,
        "status": status,
        "missing_dates": missing,
        "fetch_start": fetch_start,
        "fetch_end": fetch_end,
        "fetch_force": fetch_force,
    }


def _empty_data() -> dict:
    return {
        "status": "not_checked",
        "required_start": None,
        "required_end": None,
        "required_sessions": [],
        "tickers": [],
    }


def _data_plan(
    db_path: str,
    *,
    start: str,
    end: str,
    tickers: list[str],
    benchmark: str,
) -> dict:
    required_sessions = us_sessions(start, end)
    ordered = [benchmark, *[ticker for ticker in tickers if ticker != benchmark]]
    details = [_price_status(db_path, ticker, required_sessions, benchmark=ticker == benchmark) for ticker in ordered]
    statuses = {item["status"] for item in details}
    status = "missing" if "missing" in statuses else "stale" if "stale" in statuses else "ready"
    return {
        "status": status,
        "force_refresh": any(item["fetch_force"] for item in details),
        "required_start": start,
        "required_end": end,
        "required_sessions": required_sessions,
        "tickers": details,
    }


def plan_paper_session(
    db_path: str,
    *,
    as_of: datetime | None = None,
    target_date: date | str | None = None,
    parent_run_id: int | None = None,
    max_sessions: int = DEFAULT_MAX_CATCH_UP_SESSIONS,
) -> dict:
    """Return the next session plan without writing data or starting a run."""
    if type(max_sessions) is not int or not 1 <= max_sessions <= MAX_CATCH_UP_SESSIONS:
        raise ValueError(
            f"max_sessions must be an integer between 1 and {MAX_CATCH_UP_SESSIONS}"
        )
    init_db(db_path)
    observed_at = _as_utc(as_of)
    target = _as_date(target_date) or observed_at.astimezone(_NY).date()
    with get_session(db_path) as session:
        run, blocked_status, reason = _select_parent(db_path, session, parent_run_id)
        parent = _parent_payload(run, _valuation_date(session, run.id), blocked_status is None) if run is not None else None

    result = {
        "status": blocked_status or "ready",
        "reason": reason,
        "as_of": observed_at.isoformat(),
        "market_timezone": MARKET_TIMEZONE,
        "target_date": target.isoformat(),
        "parent_run": parent,
        "session": {
            "signal_date": None,
            "execution_date": None,
            "valuation_date": None,
            "market_open": False,
            "market_close_at": None,
        },
        "data": _empty_data(),
        "continuation": None,
        "catch_up": {
            "max_sessions": max_sessions,
            "eligible_sessions": [],
            "eligible_session_count": 0,
            "selected_sessions": [],
            "selected_session_count": 0,
            "pending_session": None,
            "limit_exceeded": False,
        },
        "next_action": "create_parent" if blocked_status == "no_parent" else "review_parent",
    }
    if blocked_status is not None:
        return result

    assert parent is not None
    valuation_date = date.fromisoformat(parent["valuation_date"])
    if target <= valuation_date:
        result["status"] = "already_current"
        result["reason"] = "parent valuation date is on or after the target date"
        result["next_action"] = "none"
        return result

    candidates, eligible, pending_session, pending_hours = _catch_up_sessions(
        observed_at,
        valuation_date,
        target,
    )
    if not candidates:
        execution_date = _next_session(target)
        if execution_date is None:
            result["status"] = "market_closed"
            result["reason"] = "no US trading session was found after the parent valuation date"
            result["next_action"] = "wait_for_market"
            return result
        session_hours = us_session_hours(execution_date)
        open_at, close_at = session_hours if session_hours is not None else (None, None)
        result["session"] = {
            "signal_date": parent["valuation_date"],
            "execution_date": execution_date,
            "valuation_date": execution_date,
            "market_open": bool(open_at is not None and close_at is not None and open_at <= observed_at < close_at),
            "market_close_at": close_at.isoformat() if close_at is not None else None,
        }
        result["status"] = "market_closed"
        result["reason"] = f"next US trading session is {execution_date}"
        result["next_action"] = "wait_for_market"
        return result

    if not eligible:
        execution_date = pending_session or candidates[0]
        if pending_hours is None:
            result["status"] = "market_closed"
            result["reason"] = f"could not resolve the US session close for {execution_date}"
            result["next_action"] = "wait_for_market"
            return result
        open_at, close_at = pending_hours
        result["session"] = {
            "signal_date": parent["valuation_date"],
            "execution_date": execution_date,
            "valuation_date": execution_date,
            "market_open": bool(open_at <= observed_at < close_at),
            "market_close_at": close_at.isoformat(),
        }
        result["catch_up"]["pending_session"] = execution_date
        result["status"] = "waiting_for_close"
        result["reason"] = f"US market closes at {close_at.isoformat()}"
        result["next_action"] = "wait_for_close"
        return result

    result["catch_up"].update(
        {
            "eligible_sessions": eligible,
            "eligible_session_count": len(eligible),
            "pending_session": pending_session,
        }
    )
    if len(eligible) > max_sessions:
        result["catch_up"]["limit_exceeded"] = True
        result["status"] = "catch_up_limit_exceeded"
        result["reason"] = (
            f"{len(eligible)} missed sessions exceed max_sessions={max_sessions}; "
            "rerun with a larger explicit --max-sessions after reviewing cost"
        )
        result["next_action"] = "raise_catch_up_limit"
        return result

    execution_date = eligible[-1]
    last_hours = us_session_hours(execution_date)
    if last_hours is None:
        result["status"] = "market_closed"
        result["reason"] = f"could not resolve the US session close for {execution_date}"
        result["next_action"] = "wait_for_market"
        return result
    _, close_at = last_hours
    result["session"] = {
        "signal_date": parent["valuation_date"],
        "execution_date": execution_date,
        "valuation_date": execution_date,
        "market_open": False,
        "market_close_at": close_at.isoformat(),
    }
    result["catch_up"].update(
        {
            "selected_sessions": eligible,
            "selected_session_count": len(eligible),
        }
    )

    data = _data_plan(
        db_path,
        start=parent["valuation_date"],
        end=execution_date,
        tickers=parent["tickers"],
        benchmark=parent["benchmark"],
    )
    result["data"] = data
    result["continuation"] = {
        "start_date": parent["valuation_date"],
        "end_date": execution_date,
        "carried_from_run_id": parent["id"],
        "tickers": parent["tickers"],
        "benchmark": parent["benchmark"],
    }
    if data["status"] == "ready":
        result["status"] = "ready"
        result["reason"] = None
        result["next_action"] = "continue"
    else:
        result["status"] = "waiting_for_data"
        session_label = "next session" if len(eligible) == 1 else f"{len(eligible)} missed sessions"
        result["reason"] = f"price cache is {data['status']} for the {session_label}"
        result["next_action"] = "fetch_prices"
    return result
