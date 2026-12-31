"""H8.1. T4 experimental sin acceso al plan ni al escritor."""
from dataclasses import dataclass
import json
from uuid import UUID, uuid4

from sqlalchemy import event

from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services import restore_coordinator as control, restore_physical_history as history
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditEngine
from app.services.restore_admission_evidence import _mac, canonical
from app.services.restore_admission_t0 import require


@dataclass(frozen=True)
class Confirmed:
    document: V2
    recovered_response: bool


def _persist(db, op, keys, config, expected):
    t2, initial, _ = history._chain(db, op, keys, config, closed=False)
    require(type(expected) is bytes and len(expected) <= 8192)
    raw = json.loads(expected)
    require(canonical(raw) == expected)
    identifier = uuid4()
    doc = history.terminal(keys, t2, initial, raw, identifier)
    classification = doc.clasificar()
    now = crud.restore_now(db)
    body = history.envelope(doc, now, raw, keys.active.id_clave)
    proof = dict(body, sello_cierre_fisico=_mac(keys.active.evidence, b"physical-closure/1", body))
    document = doc.model_dump(mode="json")
    data = {k: document[k] for k in (
        "id_reclamacion", "resultado_coordinador", "resultado_ejecutor", "origen_resultado",
        "error_codigo", "prueba_no_inicio", "cleanup_codes", "requiere_revision", "motivo_revision")}
    with AuditEngine(config=config).operation(db, build_system_audit_context(op.correlation_id)) as audit:
        result = audit.restore_terminal_v2(
            terminal_id=identifier, occurred=now, categoria="FUNCIONAL", modulo="RESPALDOS",
            accion="RESTAURACION_RESULTADO_REGISTRADO", entidad_tipo="OPERACION_RESPALDO",
            entidad_id=str(op.id_operacion), evento_relacionado_id=doc.id_evento_autorizacion_fisica,
            datos_evento=dict(data, estado=classification.estado, id_respaldo=str(op.id_respaldo)),
            error_codigo=classification.codigo_auditoria, valores_posteriores=proof,
        )
        require(result.event_id == identifier and not result.skipped and not result.committed)
        crud._write_closure(db, op, doc.id_reclamacion, now, document, classification)
    return doc


def close(factory, keys, config, operation_id: UUID, evidence: bytes) -> Confirmed:
    """Sólo admite la entrega exacta de T3. Sin ella se conserva el bloqueo."""
    if type(evidence) is not bytes or not 0 < len(evidence) <= 8192:
        raise control.CoordinationError("H81_INVALID_HANDOFF")
    lost = False
    try:
        with control._control(factory, "H81_T4") as db:
            history.guard(db, keys)
            engine = db.get_bind()
            op = crud.lock_restore_candidate(db, operation_id)
            if V2.leer_operacion(op).fase_coordinador == "FINALIZADA":
                doc, _ = history.inspect_terminal(db, op, keys, config, evidence)
            else:
                doc = _persist(db, op, keys, config, evidence)

            def final(session):
                require(not session.dirty and not session.new and not session.deleted)
                session.refresh(op)
                require(history.inspect_terminal(session, op, keys, config, evidence)[0] == doc)

            event.listen(db, "before_commit", final, once=True)
            db.connection().detach()
    except control.CoordinationError as exc:
        if str(exc) != "H81_T4_COMMIT_UNKNOWN":
            raise
        lost = True

    # Sólo reconocimiento del mismo evento. Nunca repetir la escritura ni el cierre.
    with control._control(factory, "H81_CONFIRM") as fresh:
        require(fresh is not db and fresh.get_bind() is engine)
        history.guard(fresh, keys)
        stored = crud.lock_restore_candidate(fresh, operation_id)
        verified, _ = history.inspect_terminal(fresh, stored, keys, config, evidence)
        require(verified == doc)
    return Confirmed(verified, lost)
