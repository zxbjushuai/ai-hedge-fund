from __future__ import annotations

import logging
from datetime import date, datetime

from fastapi import APIRouter, HTTPException, Query

from hedge_fund.simulation.resume import (
    ResumeError,
    ResumePoint,
    SimulationNotResumable,
)
from research_app.backend.config import settings

from .schemas import ResolvedSimulationLlm, SimRunRequest

router = APIRouter(prefix="/dashboard", tags=["simulations"])
logger = logging.getLogger(__name__)
_DB_PATH = str(settings.fund_db)

def _fund_path() -> str:
    return str(settings.fund_spec)


def _resolve_simulation_llm(data: SimRunRequest, required: bool):
    """Resolve one immutable client for this request/run."""
    return _resolve_llm(
        llm_connection_id=data.llm_connection_id,
        provider=data.provider,
        model=data.model,
        required=required,
    )


def _resolve_llm(
    *,
    llm_connection_id: int | None,
    provider: str | None,
    model: str | None,
    required: bool,
):
    """Resolve a persisted connection or legacy provider/model selection."""
    if llm_connection_id is not None:
        from research_app.backend.database.connection import SessionLocal
        from research_app.backend.services.llm_provider_service import resolve_connection
        from hedge_fund.llm import LlmProtocol, LlmRuntimeConfig, make_connection_llm
        from hedge_fund.llm.adapter_registry import get_vendor

        session = SessionLocal()
        try:
            snapshot = resolve_connection(session, llm_connection_id, model or "")
        finally:
            session.close()
        vendor = get_vendor(snapshot.vendor)
        session_id = vendor.new_session_id()
        client = make_connection_llm(LlmRuntimeConfig(
            vendor=snapshot.vendor,
            protocol=LlmProtocol(snapshot.protocol),
            model=model or "",
            base_url=snapshot.base_url,
            api_key=snapshot.api_key,
            session_id=session_id,
        ))
        return ResolvedSimulationLlm(
            client=client,
            provider=snapshot.vendor,
            protocol=snapshot.protocol,
            model=model or "",
            connection_id=snapshot.id,
            connection_name=snapshot.name,
            base_url=snapshot.base_url,
            session_id=session_id,
        )

    if provider is None:
        if not required:
            return None
        from hedge_fund.llm import get_llm
        client = get_llm()  # compatibility for older API callers and CLI-style setup
        return ResolvedSimulationLlm(
            client=client,
            provider=getattr(client, "provider", type(client).__name__),
            protocol=getattr(client, "protocol", None),
            model=client.model,
        )

    from research_app.backend.database.connection import SessionLocal
    from research_app.backend.services.v2_llm_service import resolve_credential
    from hedge_fund.llm import validate_selection
    from hedge_fund.llm.providers import make_llm

    provider, model = validate_selection(provider, model or "")
    session = SessionLocal()
    try:
        credential = resolve_credential(provider, session)
    finally:
        session.close()
    client = make_llm(provider, model, credential=credential)
    return ResolvedSimulationLlm(
        client=client,
        provider=provider,
        protocol=getattr(client, "protocol", None),
        model=model,
    )


def _resolve_resume_llm(point: ResumePoint):
    """Restore the exact persisted LLM identity before attaching a worker."""
    if point.llm_provider in (None, "none"):
        return None
    try:
        resolved = _resolve_llm(
            llm_connection_id=point.llm_connection_id,
            provider=(
                point.llm_provider
                if point.llm_connection_id is None
                else None
            ),
            model=point.llm_model,
            required=True,
        )
    except (LookupError, ValueError) as exc:
        raise ResumeError(f"could not restore persisted LLM client: {exc}") from exc
    if resolved is None:
        raise ResumeError("could not restore persisted LLM client")
    if resolved.provider != point.llm_provider:
        raise ResumeError("persisted LLM provider no longer matches the run")
    if (
        point.llm_protocol is not None
        and resolved.protocol is not None
        and point.llm_protocol != resolved.protocol
    ):
        raise ResumeError("persisted LLM protocol no longer matches the run")
    if point.llm_model not in (None, "none") and resolved.model != point.llm_model:
        raise ResumeError("persisted LLM model no longer matches the run")
    return resolved


def _simulation_preflight(data: SimRunRequest, resolved_llm=None) -> dict:
    from hedge_fund.fund import load_spec
    from hedge_fund.simulation.runner import (
        _trading_days,
        disable_unavailable_models,
        estimate_persona_event_schedule,
        validate_cached_data,
    )
    from hedge_fund.simulation.carried import load_carried_book

    tickers = data.tickers
    start_date, end_date = data.start_date.isoformat(), data.end_date.isoformat()
    benchmark = data.benchmark
    spec = load_spec(_fund_path())
    carried_book = None
    if data.carried_from_run_id is not None:
        carried_book = load_carried_book(
            _DB_PATH,
            data.carried_from_run_id,
            expected_start=start_date,
            expected_tickers=tickers,
            expected_benchmark=benchmark,
        )
    effective_initial_capital = (
        carried_book.nav if carried_book is not None else data.initial_capital
    )
    require_earnings = any(model.name == "pead" for strategy in spec.strategies for model in strategy.models)
    errors, warnings = validate_cached_data(
        _DB_PATH, tickers, benchmark, start_date, end_date, require_earnings,
        minimum_history_periods=spec.persona_refresh.minimum_history_periods,
    )
    if errors:
        raise HTTPException(status_code=422, detail={
            "message": "simulation data preflight failed", "errors": errors,
        })
    warnings.extend(disable_unavailable_models(spec, _DB_PATH, tickers, end_date))
    from hedge_fund.signals import ALPHA_MODEL_REGISTRY, LLMAgent
    persona_names = {
        model.name
        for strategy in spec.strategies
        for model in strategy.models
        if issubclass(ALPHA_MODEL_REGISTRY[model.name], LLMAgent)
    }
    provider = "none"
    model_name = "none"
    estimate = 0
    event_estimate = {
        "estimated_refresh_events": 0,
        "persona_count": len(persona_names),
        "event_reason_counts": {
            reason: 0 for reason in (
                "bootstrap", "new_filing", "actionable_earnings",
                "valuation_change", "max_age", "universe_entry",
            )
        },
    }
    trading_days = _trading_days(_DB_PATH, benchmark, start_date, end_date)
    llm = resolved_llm if resolved_llm is not None else _resolve_simulation_llm(
        data, required=bool(persona_names)
    )
    if llm is not None:
        provider = getattr(llm, "provider", type(llm).__name__)
        model_name = llm.model
    if persona_names:
        event_estimate = estimate_persona_event_schedule(
            _DB_PATH, tickers, trading_days, persona_names, spec.persona_refresh,
        )
        estimate = event_estimate["estimated_llm_calls"]
    result = {
        "estimated_llm_calls": estimate,
        "estimate_kind": "event_schedule_upper_bound",
        **event_estimate,
        "persona_refresh_policy": spec.persona_refresh.model_dump(),
        "provider": provider,
        "model": model_name,
        "initial_capital": effective_initial_capital,
        "carried_book": (
            {
                "run_id": carried_book.run_id,
                "valuation_date": carried_book.valuation_date,
                "nav": carried_book.nav,
                "cash": carried_book.cash,
                "positions": carried_book.positions,
            }
            if carried_book is not None else None
        ),
        "benchmark": benchmark,
        "trading_days": len(trading_days),
        "enabled_models": [model.name for strategy in spec.strategies for model in strategy.models],
        "warnings": warnings,
    }
    logger.info(
        "simulation preflight: tickers=%s benchmark=%s range=%s..%s calls=%d provider=%s model=%s warnings=%s",
        tickers, benchmark, start_date, end_date, estimate, provider, model_name, warnings,
    )
    return result


@router.post("/sim/preflight")
def sim_preflight(data: SimRunRequest):
    """Always return the model-call estimate before starting a simulation."""
    try:
        return _simulation_preflight(data)
    except HTTPException:
        raise
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/sim/paper-session/plan")
def sim_paper_session_plan(
    as_of: datetime | None = None,
    target_date: date | None = None,
    parent_run_id: int | None = Query(default=None, gt=0),
    max_sessions: int = Query(default=20, ge=1, le=250),
):
    """Inspect the next carried-book session without starting or fetching."""
    try:
        from hedge_fund.simulation.paper_session import plan_paper_session

        return plan_paper_session(
            _DB_PATH,
            as_of=as_of,
            target_date=target_date,
            parent_run_id=parent_run_id,
            max_sessions=max_sessions,
        )
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("paper-session planning failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/sim/run")
def sim_run(data: SimRunRequest):
    """Start a backtest simulation using cached data.

    Body: {
        "tickers": ["AAPL"],
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
        "initial_capital": 100000,
        "name": ""
    }
    """
    from sqlalchemy.exc import IntegrityError
    from hedge_fund.simulation.runner import SimRunner, find_sim_by_idempotency_key

    if data.idempotency_key:
        existing = find_sim_by_idempotency_key(_DB_PATH, data.idempotency_key)
        if existing is not None:
            return {"sim_id": existing, "status": "deduplicated"}

    tickers, start_date, end_date = data.tickers, data.start_date.isoformat(), data.end_date.isoformat()
    capital, name = data.initial_capital, data.name

    try:
        resolved = (
            _resolve_simulation_llm(data, required=True)
            if data.llm_connection_id is not None or data.provider is not None
            else None
        )
        preflight = _simulation_preflight(data, resolved_llm=resolved)
        if not data.confirm_cost:
            raise HTTPException(status_code=409, detail={
                "message": "LLM call confirmation required",
                **preflight,
            })
        if resolved is None:
            resolved = _resolve_simulation_llm(data, required=preflight["provider"] != "none")
        llm = getattr(resolved, "client", resolved)
        sim_id = SimRunner.create(
            tickers=tickers,
            start_date=start_date,
            end_date=end_date,
            initial_capital=capital,
            benchmark=data.benchmark,
            db_path=_DB_PATH,
            fund_spec_path=_fund_path(),
            name=name,
            llm=llm,
            llm_provider=preflight["provider"],
            llm_protocol=getattr(resolved, "protocol", None),
            llm_model=preflight["model"],
            llm_connection_id=getattr(resolved, "connection_id", None),
            llm_connection_name=getattr(resolved, "connection_name", None),
            llm_base_url=getattr(resolved, "base_url", None),
            llm_concurrency=data.llm_concurrency,
            preflight_summary={key: preflight[key] for key in (
                "estimated_llm_calls", "estimate_kind", "trading_days",
            )},
            carried_from_run_id=data.carried_from_run_id,
            idempotency_key=data.idempotency_key,
        )
        runner = SimRunner._get(sim_id)
        if runner is None:
            raise HTTPException(status_code=500, detail="failed to create runner")
        runner.start()
        return {"sim_id": sim_id, "status": "started"}
    except HTTPException:
        raise
    except IntegrityError as exc:
        existing = (
            find_sim_by_idempotency_key(_DB_PATH, data.idempotency_key)
            if data.idempotency_key else None
        )
        if existing is not None:
            return {"sim_id": existing, "status": "deduplicated"}
        logger.exception("sim run idempotency conflict")
        raise HTTPException(status_code=409, detail="simulation submission conflict") from exc
    except Exception as e:
        logger.exception("sim run failed")
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/sim/status/{sim_id}")
def sim_status(sim_id: int):
    """Get simulation progress."""
    try:
        from hedge_fund.simulation.runner import get_sim_status
        result = get_sim_status(sim_id, _DB_PATH)
        if result is None:
            raise HTTPException(status_code=404, detail="sim not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sim/idempotency")
def sim_idempotency(
    key: str = Query(min_length=8, max_length=128),
):
    """Look up an existing submission without creating or starting a run."""
    from hedge_fund.simulation.runner import find_sim_by_idempotency_key

    existing = find_sim_by_idempotency_key(_DB_PATH, key)
    return {"found": existing is not None, "sim_id": existing}


@router.post("/sim/{sim_id}/cancel")
def sim_cancel(sim_id: int):
    """Request cooperative cancellation of a pending or running simulation."""
    try:
        from hedge_fund.simulation.cancellation import SimulationNotCancellable
        from hedge_fund.simulation.runner import SimRunner

        result = SimRunner.cancel(sim_id, _DB_PATH)
        if result is None:
            raise HTTPException(status_code=404, detail="sim not found")
        return result
    except HTTPException:
        raise
    except SimulationNotCancellable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("simulation cancellation failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/sim/{sim_id}/resume")
def sim_resume(sim_id: int):
    """Resume a failed run from its last committed cycle and exact book."""
    from hedge_fund.simulation.resume import load_resume_point
    from hedge_fund.simulation.runner import SimRunner

    try:
        point = load_resume_point(_DB_PATH, sim_id)
        resolved = _resolve_resume_llm(point)
        SimRunner.resume(
            point,
            _DB_PATH,
            _fund_path(),
            llm=getattr(resolved, "client", None),
        )
        runner = SimRunner._get(sim_id)
        if runner is None:
            raise HTTPException(status_code=500, detail="failed to attach resume runner")
        runner.start()
        return {
            "sim_id": sim_id,
            "status": "started",
            "resumed_from_cycle": point.book.cycle_number,
        }
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SimulationNotResumable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ResumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("simulation resume failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/sim/result/{sim_id}")
def sim_result(sim_id: int):
    """Get full simulation results."""
    try:
        from hedge_fund.simulation.runner import get_sim_result
        result = get_sim_result(sim_id, _DB_PATH)
        if result is None:
            raise HTTPException(status_code=404, detail="sim not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sim/{sim_id}/cycles")
def sim_cycles(
    sim_id: int,
    date: str | None = None,
    signal_date: str | None = None,
    execution_date: str | None = None,
    ticker: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    """List indexed decision-cycle audit summaries for one simulation."""
    if not 1 <= limit <= 500 or offset < 0:
        raise HTTPException(status_code=422, detail="invalid audit pagination")
    try:
        from hedge_fund.simulation.audit import list_cycle_audits

        result = list_cycle_audits(
            sim_id,
            _DB_PATH,
            date=date,
            signal_date=signal_date,
            execution_date=execution_date,
            ticker=ticker,
            limit=limit,
            offset=offset,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="sim not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("cycle audit list failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sim/{sim_id}/cycles/{cycle_id}")
def sim_cycle_detail(sim_id: int, cycle_id: int):
    """Return one full serialized cycle after run ownership validation."""
    try:
        from hedge_fund.simulation.audit import get_cycle_audit

        result = get_cycle_audit(sim_id, cycle_id, _DB_PATH)
        if result is None:
            raise HTTPException(status_code=404, detail="cycle not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("cycle audit detail failed")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sim/runs")
def sim_runs():
    """List all simulation runs."""
    try:
        from hedge_fund.simulation.runner import list_sim_runs
        return {"runs": list_sim_runs(_DB_PATH)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sim/lineage/{sim_id}")
def sim_lineage(sim_id: int):
    """Resolve one run's parent and children beyond the history window."""
    try:
        from hedge_fund.simulation.runner import get_sim_lineage

        result = get_sim_lineage(_DB_PATH, sim_id)
        if result is None:
            raise HTTPException(status_code=404, detail="sim not found")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("simulation lineage lookup failed")
        raise HTTPException(status_code=500, detail=str(e))
