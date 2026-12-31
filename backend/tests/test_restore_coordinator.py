"""3.D.1: contrato simulado en memoria. Sin PostgreSQL ni ejecutor físico."""
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.services.restore_coordinator import (
    PendingSimulatedClosure, RestoreCoordinator, SimulatedResult, SimulationRequest,
)


def test_B3_D1_disabled_by_default():
    assert Settings.model_fields["restore_coordinator_enabled"].default is False


@pytest.mark.parametrize("executor", [None, object(), lambda request: None])
def test_B3_D1_requires_explicit_simulator(executor):
    with pytest.raises(TypeError):
        RestoreCoordinator(config=None, session_factory=None, load_admission=lambda _: {}, executor=executor)


@pytest.mark.parametrize("status,code", [
    ("VERIFICADA", "PG_RESTORE_FAILED"), ("REVERTIDA", None),
    ("INDETERMINADA", "UNKNOWN"), ("APLICADA_NO_VERIFICADA", None), ("EXITOSA", None),
])
def test_B3_D1_incompatible_result(status, code):
    with pytest.raises(ValueError):
        SimulatedResult(status=status, code=code)


@pytest.mark.parametrize("codes", [("CLEANUP_FAILED", "CLEANUP_FAILED"), ("PRIVATE",)])
def test_B3_D1_invalid_cleanup(codes):
    with pytest.raises(ValueError):
        SimulatedResult(status="VERIFICADA", cleanup_codes=codes)


def test_B3_D1_pending_handoff():
    request = SimulationRequest(*(uuid4() for _ in range(5)))
    result = SimulatedResult(status="VERIFICADA", cleanup_codes=("CLEANUP_FAILED",))
    pending = PendingSimulatedClosure(request, result)
    assert pending.outcome == "VERIFICADA" and pending.result.cleanup_codes == ("CLEANUP_FAILED",)
    assert PendingSimulatedClosure(request, None).outcome == "INDETERMINADA"
