"""T1–T4 de simulación. Sin acceso al ejecutor físico ni reintentos."""
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hmac
import json
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2, _CODIGOS_FISICOS, _eventos_coherentes
from app.services import restore_audit, restore_claim
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditEngine
from app.services.restore_admission import AdmissionError, configuration_identity


class CoordinationError(RuntimeError):
    """Error de control sin información sensible. Nunca implica autorización de reintento."""


@dataclass(frozen=True)
class SimulationRequest:
    operation_id: UUID
    backup_id: UUID
    correlation_id: UUID
    claim_id: UUID
    authorization_event_id: UUID


class SimulatedResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    status: str
    code: str | None = None
    cleanup_codes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_result(self):
        if (self.code not in _CODIGOS_FISICOS.get(self.status, set())
                or len(set(self.cleanup_codes)) != len(self.cleanup_codes)
                or not set(self.cleanup_codes) <= {"CLEANUP_FAILED", "RECOVERY_UNLOCK_FAILED"}):
            raise ValueError("Resultado simulado incompatible")
        return self


class SimulatedExecutor(ABC):
    @abstractmethod
    def simulate(self, request: SimulationRequest) -> SimulatedResult:
        """Solo simulación. El contrato no recibe credenciales, conexiones ni rutas."""


@dataclass(frozen=True)
class PendingSimulatedClosure:
    request: SimulationRequest
    result: SimulatedResult | None
    receipt: str = field(default="", repr=False)

    @property
    def outcome(self) -> str:
        return self.result.status if self.result is not None else "INDETERMINADA"


@dataclass(frozen=True)
class _Claim:
    owner: UUID
    start_id: UUID
    started_at: datetime


@dataclass(frozen=True)
class ConfirmedSimulatedClosure:
    """Confirmación del registro en control, sin atribuir éxito al destino."""
    request: SimulationRequest
    simulated_result: SimulatedResult | None
    terminal_event_id: UUID
    completed_at: datetime
    state: str
    outcome: str
    requires_review: bool


def _seal(config, request, claim, authorized_at, result, completed_at=None):
    # Distinguir la entrega del simulador de la evidencia persistida. La entrega
    # pública de 3.D por sí sola no debe permitir inventar un resultado en T3.
    data = [
        "DAFREQ/simulation/v2", str(request.operation_id), str(request.backup_id),
        str(request.correlation_id), str(request.claim_id), str(claim.start_id),
        str(request.authorization_event_id), claim.started_at.astimezone(UTC).isoformat(),
        authorized_at.astimezone(UTC).isoformat(), result.model_dump(mode="json") if result else None,
        completed_at.astimezone(UTC).isoformat() if completed_at else None,
    ]
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hmac.digest(config.secret_key.encode(), payload.encode(), "sha256").hex()


def _require_enabled(config):
    if (getattr(config, "restore_coordinator_enabled", False) is not True
            or config.restore_recovery_enabled is not True or config.audit_enabled is not True):
        raise CoordinationError("RESTORE_DISABLED")


@contextmanager
def _control(factory, stage):
    # Un fallo de commit, incluso después de recibir la respuesta del servidor,
    # impide avanzar. No se intenta deducir el resultado mediante otro despacho.
    committing = False
    confirmed = False

    def acknowledge(session):
        nonlocal confirmed
        if committing and not session.in_nested_transaction() and session.get_transaction() is root:
            confirmed = True

    try:
        with factory() as db:
            if db.in_transaction() or not isinstance(db.get_bind(), Engine):
                raise CoordinationError("RESTORE_TRANSACTION_INVALID")
            with db.begin() as root:
                db.connection(execution_options={"isolation_level": "READ COMMITTED"})
                event.listen(db, "after_commit", acknowledge, once=True)
                yield db
                if not root.is_active or db.in_nested_transaction():
                    raise CoordinationError("RESTORE_TRANSACTION_INVALID")
                committing = True
    except Exception as error:
        if committing:
            raise CoordinationError(f"{stage}_COMMIT_UNKNOWN") from None
        if isinstance(error, (CoordinationError, restore_claim.RestoreClaimError)):
            raise
        raise CoordinationError(f"{stage}_FAILED") from None
    if not confirmed:
        raise CoordinationError(f"{stage}_COMMIT_UNKNOWN")


def _check_claim(op, original, claim):
    if (op is None or op.estado != "VALIDANDO" or op.worker_id != str(claim.owner)
            or op.claimed_at != claim.started_at or op.started_at != claim.started_at
            or op.heartbeat_at is not None or op.id_respaldo_seguridad is not None or op.error_detalle is not None):
        raise CoordinationError("RESTORE_CLAIM_MISMATCH")
    doc = V2.leer_operacion(op)
    expected = dict(original, fase_coordinador="RECLAMADA", id_reclamacion=str(claim.owner),
                    id_evento_inicio=str(claim.start_id))
    if op.resultado_json != expected:
        raise CoordinationError("RESTORE_ADMISSION_MISMATCH")
    return doc


def _check_authorization(db, op, claim, event_id, started):
    events = crud.restore_phase_events(db, op)
    by_id = {e.id_evento: e for e in events}
    if len(events) != 3 or set(by_id) != {UUID(op.resultado_json["id_evento_admision"]), claim.start_id, event_id}:
        raise CoordinationError("RESTORE_AUTHORIZATION_AUDIT_INVALID")
    _check_authorization_event(by_id[event_id], op, claim, started)


def _check_authorization_event(auth, op, claim, started):
    if (auth.accion != "RESTAURACION_EJECUCION_AUTORIZADA" or auth.evento_relacionado_id != claim.start_id
            or auth.categoria != "FUNCIONAL" or auth.modulo != "RESPALDOS" or auth.actor_tipo != "SISTEMA"
            or auth.usuario_id is not None or auth.resultado != "EXITOSO" or auth.error_codigo is not None
            or auth.entidad_tipo != "OPERACION_RESPALDO" or auth.entidad_id != str(op.id_operacion)
            or auth.correlation_id != op.correlation_id or auth.ocurrido_at < started
            or auth.valores_posteriores != {"modo": "SIMULACION"}
            or auth.datos_evento != {"id_respaldo": str(op.id_respaldo), "id_reclamacion": str(claim.owner)}):
        raise CoordinationError("RESTORE_AUTHORIZATION_AUDIT_INVALID")


def _authorize(db, config, operation_id, original, claim):
    op = crud.lock_restore_candidate(db, operation_id)
    _require_enabled(config)
    doc = _check_claim(op, original, claim)
    admitted = restore_claim._validate_conditions(db, config, op, doc, original=original)
    started = restore_claim._verify_start(db, op, admitted, claim.owner, claim.start_id)
    if crud._restore_history_blocked(db, candidate=op, owner=claim.owner):
        raise CoordinationError("RESTORE_BLOCKED")
    now = crud.restore_now(db)
    if now < claim.started_at:
        raise CoordinationError("RESTORE_TIME_INVALID")
    with AuditEngine(config=config).operation(db, build_system_audit_context(op.correlation_id)) as audit:
        result = audit.success(
            categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_EJECUCION_AUTORIZADA",
            entidad_tipo="OPERACION_RESPALDO", entidad_id=str(operation_id),
            evento_relacionado_id=claim.start_id, valores_posteriores={"modo": "SIMULACION"},
            datos_evento={"id_respaldo": str(op.id_respaldo), "id_reclamacion": str(claim.owner)},
        )
        if result.skipped or result.committed or result.event_id is None:
            raise CoordinationError("RESTORE_AUTHORIZATION_AUDIT_INVALID")
        document = V2.model_validate(dict(
            op.resultado_json, fase_coordinador="INICIO_FISICO_AUTORIZADO",
            inicio_fisico_autorizado_at=now, id_evento_autorizacion_fisica=result.event_id,
        )).model_dump(mode="json")
        crud._write_simulated_authorization(db, op, claim.owner, document)
        V2.leer_operacion(op)
        if op.resultado_json != document or op.estado != "RESTAURANDO":
            raise CoordinationError("RESTORE_AUTHORIZATION_INVALID")
        _check_authorization(db, op, claim, result.event_id, started)
        _require_enabled(config)
        if configuration_identity(config) != doc.huella_configuracion:
            raise CoordinationError("RESTORE_IDENTITY_MISMATCH")
        request = SimulationRequest(operation_id, op.id_respaldo, op.correlation_id, claim.owner, result.event_id)
        return request, now


class RestoreCoordinator:
    """La fuente inyectada entrega el JSONB original archivado en T0, nunca la operación actual."""

    def __init__(self, *, config: Settings, session_factory: Callable[[], Session],
                 load_admission: Callable[[UUID], dict], executor: SimulatedExecutor):
        if not isinstance(executor, SimulatedExecutor) or not callable(load_admission):
            raise TypeError("Se requieren simulador y fuente independiente de admisión")
        self.config = config
        self.sessions = session_factory
        self.load_admission = load_admission
        self.executor = executor

    def _original(self, operation_id):
        try:
            raw = self.load_admission(operation_id)
            doc = V2.model_validate(raw)
            canonical = doc.model_dump(mode="json")
            if doc.fase_coordinador == "ADMITIDA" and canonical == raw:
                return canonical
        except Exception:
            pass
        raise CoordinationError("RESTORE_ORIGINAL_UNAVAILABLE")

    def process(self, operation_id: UUID) -> PendingSimulatedClosure:
        _require_enabled(self.config)
        original = self._original(operation_id)
        with _control(self.sessions, "T1") as first:
            engine = first.get_bind()
            owner = restore_claim.claim_restore(first, operation_id, config=self.config)
            row = crud.get_operacion_by_id(first, operation_id)
            claim = _Claim(owner, UUID(row.resultado_json["id_evento_inicio"]), row.started_at)
            _check_claim(row, original, claim)
            _require_enabled(self.config)

        _require_enabled(self.config)
        with _control(self.sessions, "T2") as second:
            if second is first or second.get_bind() is not engine:
                raise CoordinationError("RESTORE_TRANSACTION_INVALID")
            if self._original(operation_id) != original:
                raise CoordinationError("RESTORE_ADMISSION_MISMATCH")
            request, authorized_at = _authorize(second, self.config, operation_id, original, claim)

        _require_enabled(self.config)
        try:
            target = configuration_identity(self.config)
        except AdmissionError:
            raise CoordinationError("RESTORE_IDENTITY_MISMATCH") from None
        if target != original["huella_configuracion"]:
            raise CoordinationError("RESTORE_IDENTITY_MISMATCH")
        try:
            simulated = self.executor.simulate(request)
            if type(simulated) is not SimulatedResult:
                raise ValueError("Respuesta de simulación inválida")
            result = SimulatedResult.model_validate(simulated.model_dump())
        except Exception:
            # Se desconoce el resultado. Nunca inventar un rollback ni volver a invocar.
            result = None
        return PendingSimulatedClosure(request, result, _seal(self.config, request, claim, authorized_at, result))

    def _history(self, db, op):
        """Validar la historia sin reevaluar los permisos actuales ni el destino."""
        if (op is None or op.estado not in ("RESTAURANDO", "INTERRUMPIDA")
                or op.claimed_at != op.started_at or op.heartbeat_at is not None
                or op.id_respaldo_seguridad is not None or op.error_detalle is not None):
            raise CoordinationError("RESTORE_CLOSURE_INVALID")
        doc = V2.leer_operacion(op)
        original = self._original(op.id_operacion)
        for key in ("version", "version_politica", "modo", "id_confirmacion", "correlation_id",
                    "huella_solicitud", "huella_respaldo", "huella_configuracion", "id_evento_admision"):
            if op.resultado_json[key] != original[key]:
                raise CoordinationError("RESTORE_ADMISSION_MISMATCH")
        if doc.id_evento_autorizacion_fisica is None:
            raise CoordinationError("RESTORE_AUTHORIZATION_AUDIT_INVALID")
        challenge = restore_claim._validated_challenge(db, op, doc)
        events = crud.restore_phase_events(db, op)
        by_id = {e.id_evento: e for e in events}
        expected = {doc.id_evento_admision, doc.id_evento_inicio, doc.id_evento_autorizacion_fisica}
        if doc.id_evento_resultado is not None:
            expected.add(doc.id_evento_resultado)
        if len(events) != len(expected) or set(by_id) != expected:
            raise CoordinationError("RESTORE_CLOSURE_EVIDENCE_INVALID")
        admitted = restore_claim._check_admission_event(
            by_id[doc.id_evento_admision], self.config, op, doc, challenge, original,
        )
        claim = _Claim(doc.id_reclamacion, doc.id_evento_inicio, op.started_at)
        started = restore_claim._check_start_event(
            by_id[claim.start_id], op, admitted, claim.owner, doc.id_evento_admision,
        )
        _check_authorization_event(by_id[doc.id_evento_autorizacion_fisica], op, claim, started)
        request = SimulationRequest(op.id_operacion, op.id_respaldo, op.correlation_id,
                                    claim.owner, doc.id_evento_autorizacion_fisica)
        return doc, request, claim, by_id

    def _inspect(self, db, op, pending=None):
        doc, request, claim, events = self._history(db, op)
        authorized = doc.inicio_fisico_autorizado_at
        if pending is not None:
            if (pending.request != request or (pending.result is not None and type(pending.result) is not SimulatedResult)
                    or not hmac.compare_digest(pending.receipt, _seal(
                        self.config, request, claim, authorized, pending.result))):
                raise CoordinationError("RESTORE_HANDOFF_MISMATCH")
        if doc.fase_coordinador == "INICIO_FISICO_AUTORIZADO":
            return None
        terminal = events[doc.id_evento_resultado]
        if (not _eventos_coherentes(op, doc, events.values())
                or terminal.evento_relacionado_id != request.authorization_event_id
                or doc.resultado_coordinador != "INDETERMINADA" or doc.resultado_ejecutor is not None
                or doc.origen_resultado != "COORDINADOR" or doc.cleanup_codes
                or not doc.requiere_revision or doc.motivo_revision != "RESULTADO_INCIERTO"):
            raise CoordinationError("RESTORE_CLOSURE_EVIDENCE_INVALID")
        evidence = terminal.valores_posteriores
        if not isinstance(evidence, dict) or set(evidence) != {"modo", "resultado_simulado", "sello_cierre"}:
            raise CoordinationError("RESTORE_CLOSURE_EVIDENCE_INVALID")
        raw = evidence["resultado_simulado"]
        simulated = None if raw is None else SimulatedResult.model_validate_json(json.dumps(raw))
        if (evidence["modo"] != "SIMULACION"
                or (simulated is not None and simulated.model_dump(mode="json") != raw)
                or not hmac.compare_digest(evidence["sello_cierre"], _seal(
                    self.config, request, claim, authorized, simulated, op.completed_at))):
            raise CoordinationError("RESTORE_CLOSURE_EVIDENCE_INVALID")
        if pending is not None and pending.result != simulated:
            raise CoordinationError("RESTORE_CLOSURE_CONFLICT")
        return ConfirmedSimulatedClosure(
            request, simulated, terminal.id_evento, op.completed_at, op.estado,
            doc.resultado_coordinador, doc.requiere_revision,
        )

    def _persist(self, db, op, pending):
        request = pending.request
        doc = V2.leer_operacion(op)
        claim = _Claim(request.claim_id, doc.id_evento_inicio, op.started_at)
        completed = crud.restore_now(db)
        evidence = {
            "modo": "SIMULACION",
            "resultado_simulado": pending.result.model_dump(mode="json") if pending.result else None,
            "sello_cierre": _seal(self.config, request, claim, doc.inicio_fisico_autorizado_at,
                                  pending.result, completed),
        }
        with AuditEngine(config=self.config).operation(db, build_system_audit_context(op.correlation_id)) as audit:
            event_result = restore_audit.simulated_terminal_event(audit, op, request.authorization_event_id, evidence)
            if event_result.skipped or event_result.committed or event_result.event_id is None:
                raise CoordinationError("RESTORE_CLOSURE_AUDIT_INVALID")
            # El resultado de la simulación solo figura en la evidencia. La base
            # aislada no ha aportado prueba de aplicación, reversión ni no inicio.
            final = V2.model_validate(dict(
                op.resultado_json, fase_coordinador="FINALIZADA", id_evento_resultado=event_result.event_id,
                resultado_coordinador="INDETERMINADA", resultado_ejecutor=None, origen_resultado="COORDINADOR",
                error_codigo="RESTORE_OUTCOME_UNKNOWN", requiere_revision=True, motivo_revision="RESULTADO_INCIERTO",
            ))
            crud._write_simulated_closure(
                db, op, request.claim_id, completed, final.model_dump(mode="json"), final.clasificar(),
            )
        persisted = self._inspect(db, op, pending)
        if persisted is None or persisted.terminal_event_id != event_result.event_id:
            raise CoordinationError("RESTORE_CLOSURE_INVALID")
        return persisted

    def close(self, pending: PendingSimulatedClosure) -> ConfirmedSimulatedClosure:
        """T3 explícita e idempotente. La deshabilitación no impide documentar T2."""
        if type(pending) is not PendingSimulatedClosure or type(pending.request) is not SimulationRequest:
            raise CoordinationError("RESTORE_HANDOFF_MISMATCH")
        operation_id = pending.request.operation_id
        try:
            with _control(self.sessions, "T3") as db:
                engine = db.get_bind()
                op = crud.lock_restore_candidate(db, operation_id)
                confirmed = self._inspect(db, op, pending)
                if confirmed is None:
                    confirmed = self._persist(db, op, pending)
                # La conexión de un COMMIT con respuesta perdida no vuelve al pool.
                db.connection().detach()
            return confirmed
        except CoordinationError as error:
            if str(error) != "T3_COMMIT_UNKNOWN":
                raise
        confirmed = self._reconcile(operation_id, pending, db, engine)
        if confirmed is None:
            raise CoordinationError("T3_NOT_CONFIRMED")
        return confirmed

    def reconcile(self, operation_id: UUID) -> ConfirmedSimulatedClosure | None:
        """T4 sin escrituras. None significa T2 íntegra sin cierre demostrado."""
        return self._reconcile(operation_id, None, None, None)

    def _reconcile(self, operation_id, pending, previous, engine):
        with _control(self.sessions, "T4") as fresh:
            if fresh is previous or (engine is not None and fresh.get_bind() is not engine):
                raise CoordinationError("RESTORE_TRANSACTION_INVALID")
            op = crud.lock_restore_candidate(fresh, operation_id)
            confirmed = self._inspect(fresh, op, pending)
        return confirmed
