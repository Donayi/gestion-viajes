"""3.E.1 en PostgreSQL 16. Admisión V2 sintética y simulador de 3.D, sin restauración."""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.crud import crud_respaldos as crud
from app.models.models import (
    BitacoraEvento as Log, ConfirmacionRestauracionControl as Challenge,
    OperacionRespaldoControl as Op, Usuario,
)
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services.restore_claim import RestoreClaimError
from app.services.restore_coordinator import CoordinationError, SimulatedResult, _Claim, _seal
from test_restore_admission_persistence import case, run_contenders, sandbox  # noqa: F401
from test_restore_claim_persistence import t1  # noqa: F401
from test_restore_coordinator_persistence import coordinator, inspect_state, run  # noqa: F401


TERMINAL = "RESTAURACION_RESULTADO_REGISTRADO"
REJECTED = (CoordinationError, RestoreClaimError)


def check_closed(run, pending, confirmed):
    assert confirmed.request == pending.request and confirmed.simulated_result == pending.result
    assert confirmed.state == "INTERRUMPIDA" and confirmed.outcome == "INDETERMINADA"
    assert confirmed.requires_review and run.spy.calls == [pending.request]
    with run.db() as db:
        op = db.get(Op, run.oid)
        doc = V2.leer_operacion(op)
        assert op.estado == "INTERRUMPIDA" and op.resultado_restauracion is None
        assert op.completed_at == confirmed.completed_at >= doc.inicio_fisico_autorizado_at
        assert op.worker_id == str(pending.request.claim_id)
        assert doc.fase_coordinador == "FINALIZADA" and doc.resultado_coordinador == "INDETERMINADA"
        assert doc.origen_resultado == "COORDINADOR" and doc.resultado_ejecutor is None
        assert doc.error_codigo == op.error_codigo == "RESTORE_OUTCOME_UNKNOWN"
        assert doc.requiere_revision and doc.motivo_revision == "RESULTADO_INCIERTO"
        assert not doc.reintento_automatico and crud.restore_blocked(db)
        assert doc.id_evento_resultado == confirmed.terminal_event_id
        assert len(db.scalars(select(Log)).all()) == 4
        [terminal] = db.scalars(select(Log).where(Log.accion == TERMINAL)).all()
        assert terminal.id_evento == doc.id_evento_resultado
        assert terminal.evento_relacionado_id == pending.request.authorization_event_id
        assert terminal.actor_tipo == "SISTEMA" and terminal.resultado == "FALLIDO"
        assert terminal.error_codigo == op.error_codigo and terminal.correlation_id == run.cid
        assert terminal.datos_evento["resultado_ejecutor"] is None
        assert terminal.datos_evento["requiere_revision"] is True
        assert terminal.datos_evento["cleanup_codes"] == []
        assert terminal.valores_posteriores["modo"] == "SIMULACION"
        expected = pending.result.model_dump(mode="json") if pending.result else None
        assert terminal.valores_posteriores["resultado_simulado"] == expected
        for private in (run.config.secret_key, run.config.restore_recovery_database_url.get_secret_value(),
                        pending.receipt, "private-marker"):
            assert private not in str(vars(terminal))


@pytest.mark.parametrize("result", [
    SimulatedResult(status="VERIFICADA"),
    SimulatedResult(status="VERIFICADA", cleanup_codes=("CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED")),
    SimulatedResult(status="REVERTIDA", code="PG_RESTORE_FAILED"),
    SimulatedResult(status="APLICADA_NO_VERIFICADA", code="RESTORE_VERIFICATION_FAILED"),
    SimulatedResult(status="INDETERMINADA", code="PG_RESTORE_TIMEOUT"),
    RuntimeError("private-marker"),
])
def test_B3_E1_simulation_is_never_physical(run, result):
    run.spy.result = result
    service = coordinator(run)
    pending = service.process(run.oid)
    confirmed = service.close(pending)
    check_closed(run, pending, confirmed)
    assert coordinator(run).reconcile(run.oid) == confirmed
    assert coordinator(run).close(pending) == confirmed
    with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
        coordinator(run).process(run.oid)
    check_closed(run, pending, confirmed)


def test_B3_E1_disabled_after_authorization(run):
    pending = coordinator(run).process(run.oid)
    run.config.restore_coordinator_enabled = False
    run.config.restore_recovery_enabled = False
    with run.db.begin() as db:
        db.get(Usuario, 1).activo = False
    confirmed = coordinator(run).close(pending)
    assert coordinator(run).reconcile(run.oid) == confirmed
    check_closed(run, pending, confirmed)


def test_B3_E1_t4_never_infers_abandonment(run):
    pending = coordinator(run).process(run.oid)
    for _ in range(2):
        assert coordinator(run).reconcile(run.oid) is None
    inspect_state(run, "RESTAURANDO")
    assert run.spy.calls == [pending.request]


def test_B3_E1_t4_does_not_claim_or_dispatch(run):
    with pytest.raises(REJECTED):
        coordinator(run).reconcile(run.oid)
    inspect_state(run, "PENDIENTE")
    assert not run.spy.calls


def test_B3_E1_two_concurrent_closures(run, monkeypatch):
    pending = coordinator(run).process(run.oid)
    results = []

    def close():
        results.append(coordinator(run).close(pending))

    # run_contenders observa pg_blocking_pids antes de soltar el bloqueo asesor.
    run_contenders(run, monkeypatch, close, close)
    assert len(results) == 2 and results[0] == results[1]
    check_closed(run, pending, results[0])


def test_B3_E1_conflict_even_with_valid_second_receipt(run):
    pending = coordinator(run).process(run.oid)
    confirmed = coordinator(run).close(pending)
    other = SimulatedResult(status="REVERTIDA", code="PG_RESTORE_FAILED")
    # Inyección controlada de una entrega contradictoria con firma válida.
    with run.db() as db:
        op = db.get(Op, run.oid)
        doc = V2.leer_operacion(op)
        claim = _Claim(doc.id_reclamacion, doc.id_evento_inicio, op.started_at)
        receipt = _seal(run.config, pending.request, claim, doc.inicio_fisico_autorizado_at, other)
    with pytest.raises(CoordinationError, match="RESTORE_CLOSURE_CONFLICT"):
        coordinator(run).close(replace(pending, result=other, receipt=receipt))
    assert coordinator(run).reconcile(run.oid) == confirmed
    check_closed(run, pending, confirmed)


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("fault", ["owner", "backup", "correlation", "auth", "result", "absent", "receipt", "physical"])
def test_B3_E1_reject_incompatible_handoff(run, closed, fault):
    service = coordinator(run)
    pending = service.process(run.oid)
    confirmed = service.close(pending) if closed else None
    if fault == "result":
        altered = replace(pending, result=SimulatedResult(status="REVERTIDA", code="PG_RESTORE_FAILED"))
    elif fault == "absent":
        altered = replace(pending, result=None)
    elif fault == "receipt":
        altered = replace(pending, receipt="")
    elif fault == "physical":
        altered = replace(pending, result={"status": "VERIFICADA"})
    else:
        field = {"owner": "claim_id", "backup": "backup_id", "correlation": "correlation_id",
                 "auth": "authorization_event_id"}[fault]
        altered = replace(pending, request=replace(pending.request, **{field: uuid4()}))
    with pytest.raises(CoordinationError):
        service.close(altered)
    if closed:
        check_closed(run, pending, confirmed)
    else:
        inspect_state(run, "RESTAURANDO")
    assert run.spy.calls == [pending.request]


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("fault", [
    "owner", "actor", "admission", "challenge", "start", "start_link", "auth", "auth_link",
    "missing_auth", "duplicate", "source_lost", "source_changed", "v1", "document",
])
def test_B3_E1_damage_to_history(run, closed, fault):
    service = coordinator(run)
    pending = service.process(run.oid)
    if closed:
        service.close(pending)
    # Esquema efímero sin el trigger de producción para ensayar corrupción.
    with run.db.begin() as db:
        op = db.get(Op, run.oid)
        doc = V2.leer_operacion(op)
        auth = db.get(Log, doc.id_evento_autorizacion_fisica)
        if fault == "owner":
            op.worker_id = str(uuid4())
            op.resultado_json = dict(op.resultado_json, id_reclamacion=op.worker_id)
        elif fault == "actor":
            op.actor_nombre_snapshot = "otro"
        elif fault == "admission":
            db.get(Log, run.event).valores_posteriores = None
        elif fault == "challenge":
            db.get(Challenge, run.cid).consumed_at = None
        elif fault == "start":
            db.get(Log, doc.id_evento_inicio).datos_evento = {}
        elif fault == "start_link":
            db.get(Log, doc.id_evento_inicio).evento_relacionado_id = None
        elif fault == "auth":
            auth.valores_posteriores = {"modo": "FISICA"}
        elif fault == "auth_link":
            auth.evento_relacionado_id = run.event
        elif fault == "missing_auth":
            auth.accion = "OTRA_ACCION"
        elif fault == "duplicate":
            db.add(Log(categoria="FUNCIONAL", modulo="RESPALDOS", accion=auth.accion, actor_tipo="SISTEMA",
                       correlation_id=run.cid, resultado="EXITOSO", schema_version=1))
        elif fault == "source_lost":
            run.archive.clear()
        elif fault == "source_changed":
            run.archive[run.oid]["huella_respaldo"] = "e" * 64
        elif fault == "v1":
            run.archive[run.oid]["version"] = 1
        elif fault == "document":
            op.resultado_json = dict(op.resultado_json, huella_solicitud="e" * 64)
        else:
            pytest.fail(fault)
    with pytest.raises(REJECTED):
        service.close(pending)
    with pytest.raises(REJECTED):
        coordinator(run).reconcile(run.oid)
    with run.db() as db:
        assert crud.restore_blocked(db)
        assert len(db.scalars(select(Log).where(Log.accion == TERMINAL)).all()) == int(closed)
    assert run.spy.calls == [pending.request]


@pytest.mark.parametrize("fault", [
    "removed", "simulation", "mode", "seal", "review", "cleanup", "parent", "completed",
    "timestamp", "identity", "physical", "reopen", "event_id",
])
def test_B3_E1_reconciliation_rejects_tampered_terminal(run, fault):
    pending = coordinator(run).process(run.oid)
    confirmed = coordinator(run).close(pending)
    with run.db.begin() as db:
        op = db.get(Op, run.oid)
        terminal = db.get(Log, confirmed.terminal_event_id)
        if fault == "removed":
            db.delete(terminal)
        elif fault == "simulation":
            terminal.valores_posteriores = dict(terminal.valores_posteriores, resultado_simulado=None)
        elif fault == "mode":
            terminal.valores_posteriores = dict(terminal.valores_posteriores, modo="FISICA")
        elif fault == "seal":
            terminal.valores_posteriores = dict(terminal.valores_posteriores, sello_cierre="0" * 64)
        elif fault == "review":
            terminal.datos_evento = dict(terminal.datos_evento, requiere_revision=False)
        elif fault == "cleanup":
            terminal.datos_evento = dict(terminal.datos_evento, cleanup_codes=["CLEANUP_FAILED"])
        elif fault == "parent":
            terminal.evento_relacionado_id = run.event
        elif fault == "completed":
            op.completed_at += timedelta(seconds=1)
        elif fault == "timestamp":
            op.claimed_at = op.started_at = op.created_at
        elif fault == "identity":
            terminal.entidad_id = str(uuid4())
        elif fault == "physical":
            op.estado = op.resultado_restauracion = "EXITOSA"
        elif fault == "reopen":
            op.estado = "RESTAURANDO"
            op.completed_at = op.error_codigo = None
            op.resultado_json = dict(op.resultado_json, fase_coordinador="INICIO_FISICO_AUTORIZADO",
                                      resultado_coordinador=None, origen_resultado=None, error_codigo=None,
                                      requiere_revision=False, motivo_revision=None, id_evento_resultado=None)
        elif fault == "event_id":
            op.resultado_json = dict(op.resultado_json, id_evento_resultado=str(uuid4()))
        else:
            pytest.fail(fault)
    with pytest.raises(REJECTED):
        coordinator(run).reconcile(run.oid)
    with pytest.raises(REJECTED):
        coordinator(run).close(pending)
    assert run.spy.calls == [pending.request]
    with run.db() as db:
        assert crud.restore_blocked(db)
