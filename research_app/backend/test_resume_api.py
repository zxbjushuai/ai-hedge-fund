"""API contract for resuming a failed simulation."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from hedge_fund.simulation.resume import ResumeError, SimulationNotResumable
from hedge_fund.simulation.runner import SimRunner
from research_app.backend.routes import simulations


def _point():
    return SimpleNamespace(
        run_id=7,
        llm_provider=None,
        llm_model=None,
        book=SimpleNamespace(cycle_number=2),
    )


def test_resume_route_attaches_and_starts_the_same_run(monkeypatch):
    started = []
    fake_runner = SimpleNamespace(start=lambda: started.append(True))
    monkeypatch.setattr(
        simulations, "_resolve_resume_llm", lambda point: None,
    )
    monkeypatch.setattr(
        "hedge_fund.simulation.resume.load_resume_point",
        lambda db_path, sim_id: _point(),
    )
    monkeypatch.setattr(
        SimRunner, "resume",
        classmethod(lambda cls, point, db_path, fund_path, llm=None: point.run_id),
    )
    monkeypatch.setattr(
        SimRunner, "_get", classmethod(lambda cls, sim_id: fake_runner),
    )

    assert simulations.sim_resume(7) == {
        "sim_id": 7,
        "status": "started",
        "resumed_from_cycle": 2,
    }
    assert started == [True]


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (LookupError("missing"), 404),
        (SimulationNotResumable("not failed"), 409),
        (ResumeError("book is inconsistent"), 409),
    ],
)
def test_resume_route_maps_resume_errors(monkeypatch, error, status_code):
    def fail(db_path, sim_id):
        raise error

    monkeypatch.setattr(
        "hedge_fund.simulation.resume.load_resume_point", fail,
    )

    with pytest.raises(HTTPException) as exc_info:
        simulations.sim_resume(7)
    assert exc_info.value.status_code == status_code
