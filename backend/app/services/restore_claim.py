"""Primitiva T1. La transacción pertenece al llamador. No autoriza efectos físicos."""
from copy import copy
from datetime import UTC
import os
import hmac
import json
import re
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditEngine
from app.services.backup_package import is_safe_backup_filename
from app.services.restore_admission import backup_identity, configuration_identity
from app.services.restore_admission_t0 import LaboratoryT0, manifest_digest


class RestoreClaimError(RuntimeError):
    """Códigos de control sin datos de la operación ni de sus credenciales."""


def admission_seal(config: Settings, op, challenge) -> str:
    """Compromiso de T0 en valores_posteriores del evento inmutable de admisión.

    El UUID del evento se asigna en el flush y se contrasta directamente con la
    única fila histórica. No hay conversión, relleno ni firma retroactiva en T1.
    """
    if (op.tipo != "RESTAURACION" or op.estado != "PENDIENTE"
            or op.resultado_json.get("version") != 2 or op.resultado_json.get("fase_coordinador") != "ADMITIDA"
            or len(config.secret_key.strip()) < 32 or config.jwt_algorithm != "HS256"):
        raise RestoreClaimError("RESTORE_CLAIM_INVALID")
    return _seal_document(config, op, challenge, op.resultado_json)


def _seal_document(config, op, challenge, original):
    # En T2 el documento procede del archivo independiente de T0. El sello
    # también obliga a que los campos históricos de la fila sigan intactos.
    data = [
        str(op.id_operacion), str(op.id_respaldo), op.idempotency_key, str(op.correlation_id),
        op.actor_source, op.actor_original_id, op.actor_username_snapshot, op.actor_nombre_snapshot,
        op.actor_role_snapshot, op.actor_captured_at.astimezone(UTC).isoformat(),
        op.created_at.astimezone(UTC).isoformat(),
        {k: v for k, v in original.items() if k != "id_evento_admision"},
        str(challenge.id_confirmacion), challenge.created_at.astimezone(UTC).isoformat(),
        challenge.expires_at.astimezone(UTC).isoformat(), challenge.consumed_at.astimezone(UTC).isoformat(),
        challenge.token_hash, challenge.confirmation_phrase_hash,
    ]
    key = hmac.digest(config.secret_key.encode(), b"DAFREQ/restore-claim/admission/v2", "sha256")
    message = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hmac.digest(key, message.encode(), "sha256").hex()


def _validate_admission(db, config, op, doc, challenge, *, original=None):
    events = crud.restore_phase_events(db, op)
    if len(events) != (1 if original is None else 2):
        raise RestoreClaimError("RESTORE_ADMISSION_EVIDENCE_INVALID")
    event = next((e for e in events if e.id_evento == doc.id_evento_admision), None)
    if event is None:
        raise RestoreClaimError("RESTORE_ADMISSION_EVIDENCE_INVALID")
    return _check_admission_event(event, config, op, doc, challenge, original)


def _check_admission_event(event, config, op, doc, challenge, original):
    seal = (admission_seal(config, op, challenge) if original is None
            else _seal_document(config, op, challenge, original))
    evidence = event.valores_posteriores
    if (event.id_evento != doc.id_evento_admision or event.accion != "RESTAURACION_ADMITIDA"
            or event.categoria != "FUNCIONAL" or event.modulo != "RESPALDOS"
            or event.entidad_tipo != "OPERACION_RESPALDO" or event.entidad_id != str(op.id_operacion)
            or event.correlation_id != op.correlation_id or event.resultado != "EXITOSO"
            or event.error_codigo is not None or event.actor_tipo != "USUARIO"
            or str(event.usuario_id) != op.actor_original_id or event.actor_rol_snapshot != "ADMIN"
            or event.actor_username_snapshot != op.actor_username_snapshot
            or (event.actor_nombre_snapshot or "")[:200] != op.actor_nombre_snapshot
            or event.datos_evento != {"id_respaldo": str(op.id_respaldo), "estado": "PENDIENTE",
                                      "id_confirmacion": str(doc.id_confirmacion)}
            or not isinstance(evidence, dict) or set(evidence) != {"sello_admision_v2"}
            or not isinstance(evidence["sello_admision_v2"], str)
            or not hmac.compare_digest(evidence["sello_admision_v2"].encode(), seal.encode())):
        raise RestoreClaimError("RESTORE_ADMISSION_EVIDENCE_INVALID")
    return event.ocurrido_at


def _durable(db, config, op, t0):
    try:
        t0.guard(db)
        rows = crud.admission_history(db, op.idempotency_key, op)
        if len(rows) != 1:
            raise ValueError()
        verifier, verified, _ = t0.recover(db, config, op, rows[0], op.idempotency_key)
        original = verified.evidence
        actor = crud.restore_actor(db, int(original.operacion.actor_original_id))
        if (not actor or not actor[0].activo or actor[1] != "ADMIN"
                or actor[0].username != original.operacion.actor_username_snapshot):
            raise RestoreClaimError("ADMIN_REQUIRED")
        record = crud.lock_restore_backup(db, original.operacion.id_respaldo)
        if (not record or t0.check(db, config, record) != original.respaldo
                or manifest_digest(record) != original.manifiesto_sha256):
            raise RestoreClaimError("RESTORE_IDENTITY_MISMATCH")
        effective = copy(config)
        effective.secret_key = t0.base_secret(original.id_clave_base, config)
        verifier.check_configuration(verified, base_key_id=original.id_clave_base,
                                     configuration_digest=configuration_identity(effective))
        return verifier, verified
    except RestoreClaimError:
        raise
    except Exception:
        raise RestoreClaimError("RESTORE_ADMISSION_EVIDENCE_INVALID") from None


def _candidate(db, operation_id, config, t0):
    op = crud.lock_restore_candidate(db, operation_id)
    if op is None:
        raise RestoreClaimError("RESTORE_NOT_FOUND")
    if (op.tipo != "RESTAURACION" or op.estado != "PENDIENTE" or op.worker_id is not None
            or op.claimed_at is not None or op.id_respaldo_seguridad is not None or op.error_detalle is not None):
        raise RestoreClaimError("RESTORE_NOT_PENDING")
    try:
        doc = ResultadoRestauracionInternoV2.leer_operacion(op)
    except ValueError:
        raise RestoreClaimError("RESTORE_CLAIM_INVALID") from None
    if doc.fase_coordinador != "ADMITIDA":
        raise RestoreClaimError("RESTORE_CLAIM_INVALID")
    durable = _durable(db, config, op, t0) if t0 is not None else None
    admitted_at = None if durable else _validate_conditions(db, config, op, doc)
    if crud._restore_history_blocked(db, candidate=op, laboratory_t0=t0, config=config):
        raise RestoreClaimError("RESTORE_BLOCKED")
    return op, admitted_at, durable


def _validate_conditions(db, config, op, doc, *, original=None):
    if len(op.actor_original_id) > 10 or int(op.actor_original_id) > 2147483647:
        raise RestoreClaimError("RESTORE_CLAIM_INVALID")
    actor = crud.restore_actor(db, int(op.actor_original_id))
    if (not actor or not actor[0].activo or actor[1] != "ADMIN"
            or actor[0].username != op.actor_username_snapshot):
        raise RestoreClaimError("ADMIN_REQUIRED")
    backup = crud.lock_restore_backup(db, op.id_respaldo)
    if (not backup or backup.estado != "DISPONIBLE" or backup.eliminado_at is not None
            or not re.fullmatch("[0-9a-f]{64}", backup.sha256 or "")
            or backup.ruta_relativa != backup.nombre_archivo or not is_safe_backup_filename(backup.nombre_archivo)
            or not hmac.compare_digest(doc.huella_respaldo, backup_identity(config, backup))
            or not hmac.compare_digest(doc.huella_configuracion, configuration_identity(config))):
        raise RestoreClaimError("RESTORE_IDENTITY_MISMATCH")
    challenge = _validated_challenge(db, op, doc)
    return _validate_admission(db, config, op, doc, challenge, original=original)


def _validated_challenge(db, op, doc):
    challenge = crud.lock_consumed_challenge(db, doc.id_confirmacion)
    if (not challenge or challenge.id_respaldo != op.id_respaldo
            or challenge.actor_original_id != op.actor_original_id
            or challenge.actor_username_snapshot != op.actor_username_snapshot
            or challenge.actor_role_snapshot != "ADMIN" or challenge.consumed_at is None
            or not challenge.created_at <= challenge.consumed_at < challenge.expires_at
            or challenge.consumed_at != op.created_at or op.actor_captured_at != op.created_at):
        raise RestoreClaimError("RESTORE_CHALLENGE_MISMATCH")
    return challenge


def _verify_start(db, op, admitted_at, claim_id, start_id):
    events = crud.restore_phase_events(db, op)
    by_id = {e.id_evento: e for e in events}
    admission_id = UUID(op.resultado_json["id_evento_admision"])
    if len(events) != 2 or set(by_id) != {admission_id, start_id}:
        raise RestoreClaimError("RESTORE_START_AUDIT_INVALID")
    start = by_id[start_id]
    return _check_start_event(start, op, admitted_at, claim_id, admission_id)


def _check_start_event(start, op, admitted_at, claim_id, admission_id):
    if (start.accion != "RESTAURACION_INICIADA" or start.evento_relacionado_id != admission_id
            or start.actor_tipo != "SISTEMA" or start.usuario_id is not None
            or start.categoria != "FUNCIONAL" or start.modulo != "RESPALDOS"
            or start.entidad_tipo != "OPERACION_RESPALDO" or start.entidad_id != str(op.id_operacion)
            or start.correlation_id != op.correlation_id or start.ocurrido_at < admitted_at
            or start.resultado != "EXITOSO" or start.error_codigo is not None
            or start.datos_evento != {"id_respaldo": str(op.id_respaldo), "id_reclamacion": str(claim_id)}):
        raise RestoreClaimError("RESTORE_START_AUDIT_INVALID")
    return start.ocurrido_at


def claim_restore(db: Session, operation_id: UUID, *, config: Settings,
                  laboratory_t0: LaboratoryT0 | None = None) -> UUID:
    """Solo T1. El UUID devuelto es provisional hasta el commit externo."""
    if not config.restore_recovery_enabled or not config.audit_enabled:
        raise RestoreClaimError("RESTORE_DISABLED")
    if not isinstance(operation_id, UUID) or not operation_id.int:
        raise RestoreClaimError("RESTORE_CLAIM_INVALID")
    if laboratory_t0 is not None and (type(laboratory_t0) is not LaboratoryT0
                                      or os.getenv("RUN_H65_T1") != "1"):
        raise RestoreClaimError("RESTORE_DISABLED")
    op, admitted_at, durable = _candidate(db, operation_id, config, laboratory_t0)
    claim_id = uuid4()
    now = crud.restore_now(db)
    if now < op.created_at or (durable and crud.claim_recorded(db, claim_id)):
        raise RestoreClaimError("RESTORE_CLAIM_INVALID")
    context = build_system_audit_context(op.correlation_id)
    try:
        with AuditEngine(config=config).operation(db, context) as audit:
            fields = dict(
                categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_INICIADA",
                entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation_id),
                evento_relacionado_id=UUID(op.resultado_json["id_evento_admision"]),
                datos_evento={"id_respaldo": str(op.id_respaldo), "id_reclamacion": str(claim_id)},
            )
            if durable:
                verifier, verified = durable
                start_id = uuid4()
                proof = verifier.sign_claim(verified, claim_id, start_id, context.request_id, now)
                result = audit.restore_claimed_v2(claim_event_id=start_id, occurred=now,
                                                  valores_posteriores=proof, **fields)
                if result.event_id != start_id:
                    raise RestoreClaimError("RESTORE_START_AUDIT_INVALID")
            else:
                result = audit.success(**fields)
            if result.event_id is None or result.skipped or result.committed:
                raise RestoreClaimError("RESTORE_START_AUDIT_INVALID")
            document = dict(op.resultado_json, fase_coordinador="RECLAMADA",
                            id_reclamacion=str(claim_id), id_evento_inicio=str(result.event_id))
            crud._write_restore_claim(db, op, claim_id, now, document)
            ResultadoRestauracionInternoV2.leer_operacion(op)
            if op.resultado_json != document or op.worker_id != str(claim_id):
                raise RestoreClaimError("RESTORE_CLAIM_INVALID")
            if durable:
                _, persisted = _durable(db, config, op, laboratory_t0)
                if persisted != verified:
                    raise RestoreClaimError("RESTORE_START_AUDIT_INVALID")
            else:
                _verify_start(db, op, admitted_at, claim_id, result.event_id)
    except BaseException:
        # Si se capturase el error dentro del bloque del llamador, tampoco
        # debe poder confirmarse un evento huérfano ni una reclamación parcial.
        db.rollback()
        raise
    return claim_id
