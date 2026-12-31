"""3.E.1 en memoria. Estas clasificaciones V2 no son pruebas de efectos físicos."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2, cierre_seguro_v2
from app.services.restore_coordinator import SimulatedResult, SimulationRequest, _Claim, _seal
from test_restauracion_v2 import caso, eventos


@pytest.mark.parametrize("outcome,state,sql,review", [
    ("NO_INICIADA", "FALLIDA_SIN_CAMBIOS", "FALLIDA_SIN_CAMBIOS", False),
    ("REVERTIDA", "FALLIDA_SIN_CAMBIOS", "FALLIDA_SIN_CAMBIOS", False),
    ("VERIFICADA", "EXITOSA", "EXITOSA", False),
    ("APLICADA_NO_VERIFICADA", "FALLIDA_CRITICA", "FALLIDA_CRITICA", True),
    ("INDETERMINADA", "INTERRUMPIDA", None, True),
])
def test_B3_E1_v2_classification(outcome, state, sql, review):
    _, op = caso(outcome)
    classification = V2.leer_operacion(op).clasificar()
    assert (classification.estado, classification.resultado_restauracion) == (state, sql)
    assert classification.revision_obligatoria is review


@pytest.mark.parametrize("outcome", ["VERIFICADA", "REVERTIDA"])
@pytest.mark.parametrize("position", [-1, -2])
def test_B3_E1_simulated_evidence_blocks_release(outcome, position):
    original, op = caso(outcome)
    logs = eventos(op)
    assert cierre_seguro_v2(op, original, logs)
    logs[position].valores_posteriores = {"modo": "SIMULACION"}
    assert not cierre_seguro_v2(op, original, logs)


@pytest.mark.parametrize("change", ["result", "cleanup", "start", "authorization", "completion", "missing"])
def test_B3_E1_separate_handoff_and_closure(change):
    config = SimpleNamespace(secret_key="a" * 64)
    request = SimulationRequest(*(uuid4() for _ in range(5)))
    start = datetime.now(UTC)
    claim = _Claim(request.claim_id, uuid4(), start)
    auth = start + timedelta(seconds=1)
    result = SimulatedResult(status="VERIFICADA")
    original = _seal(config, request, claim, auth, result)
    completed = None
    if change == "result":
        result = SimulatedResult(status="REVERTIDA", code="PG_RESTORE_FAILED")
    elif change == "cleanup":
        result = SimulatedResult(status="VERIFICADA", cleanup_codes=("CLEANUP_FAILED",))
    elif change == "start":
        claim = _Claim(request.claim_id, uuid4(), start)
    elif change == "authorization":
        auth += timedelta(seconds=1)
    elif change == "completion":
        completed = auth + timedelta(seconds=1)
    else:
        result = None
    assert _seal(config, request, claim, auth, result, completed) != original
