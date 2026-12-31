"""H6.4.A. Espera real de FOR SHARE sobre la admisión histórica de PostgreSQL 16."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.crud import crud_respaldos as crud
from app.services import restore_audit
from app.services.restore_admission import Admission, AdmissionError
from test_restore_admission_persistence import (
    Challenge, Log, Op, case, expire_jwt, sandbox,  # noqa: F401
)
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_replay_v2 import _interrupt


def _snapshot(db):
    # one() exige una sola operación, un solo desafío y un solo evento original.
    op = db.scalars(select(Op)).one()
    challenge = db.scalars(select(Challenge)).one()
    row = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one()
    assert challenge.consumed_at == op.created_at and challenge.consumed_at is not None
    assert op.correlation_id == challenge.id_confirmacion == row.correlation_id
    assert row.entidad_id == str(op.id_operacion)
    assert op.resultado_json["id_evento_admision"] == str(row.id_evento)
    # Comparación completa, distinguiendo tipos JSON y sin imprimir los documentos.
    documents = [{c.name: getattr(item, c.name) for c in item.__table__.columns}
                 for item in (op, challenge, row)]
    return sha256(json.dumps(documents, sort_keys=True, default=str).encode()).digest()


@pytest.mark.parametrize("mode,expire", [
    ("v2", False), ("v2", True), ("v1", True), ("reconcile", True),
], ids=["v2_valid", "v2_expired", "v1_expired", "v2_reconciliation_expired"])
def test_H64A_history_lock(lab, monkeypatch, expire_jwt, mode, expire):
    service = lab.case if mode == "v1" else lab
    args = service.issue()
    reconcile = mode == "reconcile"
    if reconcile:
        # Falla la respuesta después del commit real. T0 entra en la consulta sin operación previa.
        sessions, pids, snapshots = _interrupt(lab, monkeypatch, committed=True)
    else:
        initial = service.admit(**args)
        assert initial.created
        args = dict(args, request_id=uuid4())

    reached, proceed = Event(), Event()
    waiters = []
    history = crud.admission_history

    def observe(db, key, op, **kwargs):
        if op is not None:
            assert (kwargs.get("attempted") is not None) == reconcile
            waiters.append(db.scalar(text("SELECT pg_backend_pid()")))
            reached.set()
            assert proceed.wait(10)
        return history(db, key, op, **kwargs)

    monkeypatch.setattr(crud, "admission_history", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(service.admit, **args)
        try:
            assert reached.wait(10)
            with lab.db.begin() as holder:
                row = holder.scalars(select(Log).where(
                    Log.accion == "RESTAURACION_ADMITIDA").with_for_update()).one()
                before = _snapshot(holder)
                correlation = row.correlation_id
                operation_id = holder.scalar(select(Op.id_operacion))
                assert holder.scalar(text("SELECT pg_backend_pid()")) != waiters[0]
                proceed.set()
                deadline = monotonic() + 5
                while not holder.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                        {"pid": waiters[0]}):
                    if pending.done() or monotonic() >= deadline:
                        pytest.fail("No se observó la espera de la consulta histórica")
                assert not pending.done()
                if expire:
                    expire_jwt()
                # El commit del holder libera la fila sólo después de verificar la espera.
        finally:
            proceed.set()
        if expire:
            with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$") as denied:
                pending.result(timeout=10)
            assert vars(denied.value) == {"code": "AUTH_REQUIRED"}
        else:
            assert pending.result(timeout=10) == Admission(initial.operation_id, False)

    assert len(waiters) == 1
    with lab.db() as reader:
        assert _snapshot(reader) == before
        outcomes = reader.scalars(select(Log).where(Log.accion == restore_audit.RECONCILIATION)).all()
        if reconcile:
            assert len(sessions) == 2 and sessions[0] is not sessions[1]
            assert len(pids) == 2 and pids[0] != pids[1] == waiters[0]
            assert snapshots[0][:2] == (operation_id, correlation)
            outcome, = outcomes
            assert outcome.correlation_id == correlation and outcome.resultado == "EXITOSO"
            assert outcome.datos_evento == {"resultado_interno": "CONFIRMADO"}
            denial = reader.scalars(select(Log).where(Log.accion == restore_audit.ACCESS_DENIED)).one()
            assert denial.correlation_id == correlation and denial.resultado == "RECHAZADO"
            assert denial.error_codigo == "AUTH_REQUIRED" and denial.usuario_id == args["actor_id"]
        else:
            assert not outcomes and operation_id == initial.operation_id
