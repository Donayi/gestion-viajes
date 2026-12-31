from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.crud import crud_bitacora
from app.models.models import BitacoraEvento, OperacionRespaldoControl
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditEngine
from app.services.audit_errors import AuditEngineError
from app.services.restore_audit import terminal_event
from test_restore_admission_persistence import sandbox  # noqa: F401


@pytest.mark.parametrize("outcome,state,expected", [
    ("VERIFICADA", "EXITOSA", "EXITOSO"),
    ("REVERTIDA", "FALLIDA_SIN_CAMBIOS", "FALLIDO"),
    ("APLICADA_NO_VERIFICADA", "FALLIDA_CRITICA", "FALLIDO"),
    ("INDETERMINADA", "INTERRUMPIDA", "FALLIDO"),
])
@pytest.mark.parametrize("failure", [None, "audit", "after_flush"])
def test_R51_R75_terminal_atomicity(sandbox, outcome, state, expected, failure, monkeypatch):
    engine = AuditEngine(config=SimpleNamespace(audit_enabled=True, audit_max_json_bytes=8192))
    correlation = uuid4()
    with sandbox.begin() as db:
        db.add(OperacionRespaldoControl(tipo="RESTAURACION", estado="RESTAURANDO",
                                       actor_source="SYSTEM", correlation_id=correlation))

    def finish():
        with sandbox.begin() as db:
            with engine.operation(db, build_system_audit_context(correlation)) as audit:
                op = db.scalar(select(OperacionRespaldoControl).with_for_update())
                op.estado = state
                db.flush()
                terminal_event(audit, op, outcome)
                if failure == "after_flush":
                    raise RuntimeError("rollback")

    if failure == "audit":
        def unavailable(*args):
            raise RuntimeError("unavailable")
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", unavailable)
        with pytest.raises(AuditEngineError):
            finish()
    elif failure:
        with pytest.raises(RuntimeError, match="rollback"):
            finish()
    else:
        finish()
    with sandbox() as db:
        stored = db.scalars(select(OperacionRespaldoControl)).one()
        assert stored.estado == ("RESTAURANDO" if failure else state)
        events = db.scalars(select(BitacoraEvento)).all()
        if failure:
            assert not events
        else:
            assert len(events) == 1
            event = events[0]
            assert event.resultado == expected
            assert event.correlation_id == correlation
            assert event.entidad_id == str(stored.id_operacion)
            assert bool(event.error_codigo) == (expected == "FALLIDO")
