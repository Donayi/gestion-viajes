"""Eventos de restauración con datos permitidos explícitamente."""
import unicodedata
from uuid import UUID, uuid4

from app.schemas.audit_context import AuditContext
from app.schemas.bitacora import ActorBitacora
from app.schemas.respaldo import TERMINALES_RESTAURACION
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditedOperation

FAILED_REAUTH = "RESTAURACION_REAUTENTICACION_RECHAZADA"
RECONCILIATION = "RESTAURACION_ADMISION_RECONCILIADA"
ACCESS_DENIED = "RESTAURACION_ACCESO_POSTERIOR_RECHAZADO"


def actor_context(user, role: str, correlation_id: UUID, request_id: UUID) -> AuditContext:
    return AuditContext(
        request_id=request_id, correlation_id=correlation_id,
        actor=ActorBitacora(
            tipo="USUARIO", usuario_id=user.id_usuario, username_snapshot=user.username,
            nombre_snapshot=f"{user.nombre} {user.apellido}".strip(), rol_snapshot=role,
        ),
    )


def anonymous_context(request_id: UUID) -> AuditContext:
    return AuditContext(request_id=request_id, correlation_id=uuid4(), actor=ActorBitacora(tipo="ANONIMO"))


def authorization_evidence(active: bool, role: str) -> dict:
    # Clasificación exclusivamente histórica. Nunca se usa para autorizar.
    if role == "ADMIN":
        category = "ADMIN_LITERAL"
    else:
        normalized = unicodedata.normalize("NFKC", role).strip().casefold()
        # Incluye la A cirílica visualmente similar.
        category = ("ADMIN_NO_CANONICO" if normalized in ("admin", "\u0430dmin")
                    else "ROL_INSUFICIENTE")
    return {"usuario_activo": bool(active), "clasificacion_rol": category}


def rejection_event(audit: AuditedOperation, code: str, backup_id: UUID, *, evidence=None):
    security = code in {
        "AUTH_REQUIRED", "ADMIN_REQUIRED", "REAUTHENTICATION_LIMIT",
        "CONFIRMATION_INVALID", "CONFIRMATION_EXPIRED",
    }
    technical = code in {"RESTORE_UNAVAILABLE", "ADMISSION_OUTCOME_UNKNOWN"}
    return audit.control_outcome(
        categoria="SEGURIDAD" if security else "FUNCIONAL", modulo="RESPALDOS",
        accion="RESTAURACION_SOLICITUD_FALLIDA" if technical else "RESTAURACION_SOLICITUD_RECHAZADA",
        resultado="FALLIDO" if technical else "RECHAZADO", error_codigo=code, datos_evento=evidence,
        entidad_tipo="RESPALDO", entidad_id=str(backup_id),
    )


def challenge_event(audit: AuditedOperation, backup_id: UUID, *, failed_at=None):
    data = dict(categoria="SEGURIDAD", modulo="RESPALDOS",
                entidad_tipo="RESPALDO", entidad_id=str(backup_id))
    if failed_at is not None:
        return audit.control_outcome(
            resultado="RECHAZADO", accion=FAILED_REAUTH,
            error_codigo="REAUTHENTICATION_FAILED", evaluated_at=failed_at, **data,
        )
    return audit.success(accion="RESTAURACION_DESAFIO_EMITIDO",
                         datos_evento={"id_confirmacion": str(audit.context.correlation_id)}, **data)


def admission_event(audit: AuditedOperation, operation):
    return audit.success(
        categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_ADMITIDA",
        entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation.id_operacion),
        datos_evento={"id_respaldo": str(operation.id_respaldo), "estado": operation.estado,
                      "id_confirmacion": str(operation.correlation_id)},
    )


def admission_event_v2(audit: AuditedOperation, operation, evidence):
    return audit.restore_admitted_v2(
        admission_id=evidence.admision.id_evento_admision, occurred=evidence.operacion.created_at,
        categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_ADMITIDA",
        entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation.id_operacion),
        datos_evento={"id_respaldo": str(operation.id_respaldo), "estado": operation.estado,
                      "id_confirmacion": str(operation.correlation_id)},
        valores_posteriores=evidence.model_dump(mode="json"),
    )


def reconciliation_event(engine, db, correlation: UUID, outcome: str) -> None:
    """Acción del sistema, independiente del resultado de la admisión original."""
    data = dict(categoria="FUNCIONAL", modulo="RESPALDOS", accion=RECONCILIATION,
                datos_evento={"resultado_interno": outcome})
    with engine.operation(db, build_system_audit_context(correlation)) as audit:
        if outcome == "CONFIRMADO":
            audit.success(**data)
        else:
            audit.control_outcome(resultado="FALLIDO", error_codigo={
                "CONFLICTO": "IDEMPOTENCY_CONFLICT",
                "NO_CONFIRMADO": "ADMISSION_NOT_COMMITTED",
                "DESCONOCIDO": "ADMISSION_OUTCOME_UNKNOWN",
            }[outcome], **data)


def subsequent_denial(engine, db, original: AuditContext, correlation: UUID, code: str, *, evidence=None) -> None:
    # El actor es el solicitante autenticado al admitir, incluso si su JWT ya caducó.
    with engine.operation(db, original.model_copy(update={"correlation_id": correlation})) as audit:
        audit.control_outcome(resultado="RECHAZADO", categoria="SEGURIDAD", modulo="RESPALDOS",
                              accion=ACCESS_DENIED, error_codigo=code, datos_evento=evidence)


def simulated_terminal_event(audit: AuditedOperation, operation, authorization_id: UUID, evidence: dict):
    """T3 V2: mantener el resultado simulado fuera del resultado físico."""
    state, code = TERMINALES_RESTAURACION["INDETERMINADA"]
    return audit.control_outcome(
        categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_RESULTADO_REGISTRADO",
        entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation.id_operacion),
        evento_relacionado_id=authorization_id, resultado="FALLIDO", error_codigo=code,
        datos_evento={
            "id_respaldo": str(operation.id_respaldo), "id_reclamacion": operation.worker_id,
            "estado": state, "resultado_coordinador": "INDETERMINADA", "resultado_ejecutor": None,
            "origen_resultado": "COORDINADOR", "error_codigo": code, "prueba_no_inicio": None,
            "cleanup_codes": [], "requiere_revision": True, "motivo_revision": "RESULTADO_INCIERTO",
        },
        valores_posteriores=evidence,
    )


def terminal_event(audit: AuditedOperation, operation, outcome: str):
    """Contrato de auditoría únicamente. El llamador es dueño del cambio y del commit."""
    state, code = TERMINALES_RESTAURACION[outcome]
    if operation.tipo != "RESTAURACION" or operation.estado != state:
        raise ValueError("Estado de restauración incompatible")
    data = dict(
        categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_RESULTADO_REGISTRADO",
        entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation.id_operacion),
        datos_evento={"id_respaldo": str(operation.id_respaldo), "estado": state,
                      "resultado_ejecutor": outcome},
    )
    if code:
        return audit.control_outcome(resultado="FALLIDO", error_codigo=code, **data)
    return audit.success(**data)
