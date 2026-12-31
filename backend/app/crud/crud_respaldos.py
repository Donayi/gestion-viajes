from datetime import UTC, datetime, timedelta
from uuid import UUID

from psycopg.pq import TransactionStatus
from sqlalchemy import Connection, Engine, func, or_, select, text, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, SessionTransactionOrigin

from app.core.backup_format import supported_format_version
from app.models.models import (
    BitacoraEvento,
    ConfirmacionRestauracionControl,
    EstadoSistemaControl,
    OperacionRespaldoControl,
    RespaldoControl,
    Rol,
    TicketDescargaControl,
    Usuario,
    ValidacionRespaldoControl,
    WorkerRespaldoControl,
)
from app.schemas.respaldo import ResultadoRestauracionInterno, TERMINALES_RESTAURACION


MAINTENANCE_STATE_KEY = "MANTENIMIENTO_RESTAURACION"


# Primitivas de admisión. Solo el servicio confirma o revierte la transacción raíz.
class RestoreTransactionError(RuntimeError):
    def __init__(self):
        super().__init__("RESTORE_TRANSACTION_ISOLATION_INVALID")


def verify_restore_transaction(db: Session) -> Connection:
    """Admisión y futuro coordinador: raíz explícita y limpia, un único engine.

    Leer las decisiones después de obtener el bloqueo, en sentencias separadas
    y en esta misma transacción. No reutilizar atributos previos sin refrescar.
    """
    try:
        root = db.get_transaction()
        # Un enrutador dinámico podría cambiar de bind entre la validación y el flush.
        if getattr(db.get_bind, "__func__", None) is not Session.get_bind or db.twophase:
            raise RestoreTransactionError()
        if (root is None or not root.is_active or root.origin != SessionTransactionOrigin.BEGIN
                or db.in_nested_transaction() or db.new or db.dirty or db.deleted
                or not isinstance(db.get_bind(), Engine)):
            raise RestoreTransactionError()
        engine = db.get_bind()
        for model in (Usuario, Rol, RespaldoControl, ConfirmacionRestauracionControl,
                      OperacionRespaldoControl, BitacoraEvento):
            if (db.get_bind(mapper=model) is not engine
                    or db.get_bind(clause=model.__table__) is not engine):
                raise RestoreTransactionError()
        conn = db.connection()
        if conn.engine is not engine:
            raise RestoreTransactionError()
        driver = conn.connection.driver_connection
        if (driver.autocommit is not False or conn.in_nested_transaction()
                or not conn.in_transaction()):
            raise RestoreTransactionError()
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        if (conn.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed"
                or driver.info.transaction_status != TransactionStatus.INTRANS):
            raise RestoreTransactionError()
    except Exception:
        raise RestoreTransactionError() from None

    return conn


def lock_restore_transaction(db: Session, *, reauth_user_id: int | None = None) -> None:
    conn = verify_restore_transaction(db)
    if reauth_user_id is None:
        conn.execute(text("SELECT pg_advisory_xact_lock(42606, 2)"))
    else:
        conn.execute(text("SELECT pg_advisory_xact_lock(42607, :actor)"), {"actor": reauth_user_id})


def restore_now(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp()))


def restore_actor(db: Session, actor_id: int):
    return db.execute(
        select(Usuario, Rol.nombre).join(Rol, Usuario.id_rol == Rol.id_rol)
        .where(Usuario.id_usuario == actor_id).with_for_update(read=True)
        .execution_options(populate_existing=True)
    ).one_or_none()


def restore_failed_attempts(db: Session, actor_id: int, action: str, evaluated_at: datetime) -> int:
    # Frontera inferior excluida. Una fecha futura no reduce el contador.
    return db.execute(select(func.count()).select_from(BitacoraEvento).where(
        BitacoraEvento.usuario_id == actor_id,
        BitacoraEvento.modulo == "RESPALDOS",
        BitacoraEvento.accion == action,
        BitacoraEvento.resultado == "RECHAZADO",
        BitacoraEvento.ocurrido_at > evaluated_at - timedelta(minutes=15),
    )).scalar_one()


def restore_by_key(db: Session, key: str) -> OperacionRespaldoControl | None:
    return db.scalar(select(OperacionRespaldoControl).execution_options(populate_existing=True).where(
        OperacionRespaldoControl.idempotency_key == key
    ))


def restore_attempt_exists(db: Session, operation_id: UUID, correlation: UUID) -> bool:
    op = OperacionRespaldoControl
    return db.scalar(select(op.id_operacion).where(
        or_(op.id_operacion == operation_id, op.correlation_id == correlation)
    ).limit(1)) is not None


def admission_history(db: Session, key: str, op, *, attempted=None):
    query = _admissions(key, op, attempted)
    return list(db.scalars(query.with_for_update(read=True).execution_options(populate_existing=True)))


def _admissions(key, op, attempted=None):
    """Buscar también por el UUID idempotente archivado, aunque la fila haya desaparecido."""
    log = BitacoraEvento
    archived = log.valores_posteriores["operacion"]
    matches = [archived["idempotency_key"].as_string() == key]
    if op is not None:
        matches.extend((log.entidad_id == str(op.id_operacion), log.correlation_id == op.correlation_id,
                        archived["id_operacion"].as_string() == str(op.id_operacion)))
    if attempted is not None:
        matches.extend((log.id_evento == attempted.admision.id_evento_admision,
                        log.entidad_id == str(attempted.operacion.id_operacion),
                        log.correlation_id == attempted.correlation_id))
    return select(log).where(
        or_(log.accion == "RESTAURACION_ADMITIDA", archived["idempotency_key"].as_string().is_not(None)),
        or_(*matches),
    ).limit(2)


def restore_blocked(db: Session, *, laboratory_t0=None, config=None) -> bool:
    return _restore_history_blocked(db, laboratory_t0=laboratory_t0, config=config)


def _restore_history_blocked(db: Session, *, candidate: OperacionRespaldoControl | None = None,
                             owner: UUID | None = None, verified_start: BitacoraEvento | None = None,
                             laboratory_t0=None, config=None) -> bool:
    op = OperacionRespaldoControl
    query = select(
        op.id_operacion, op.id_respaldo, op.estado, op.resultado_restauracion, op.resultado_json,
        op.correlation_id, op.created_at, op.started_at, op.completed_at, op.error_codigo,
    ).where(op.tipo.in_(("RESTAURACION", "RECUPERACION")))
    # Por defecto toda evidencia V2 conserva el bloqueo, incluso sin fila o con una fila
    # degradada a V1. V1 escribe NULL SQL o null JSON en valores_posteriores.
    log = BitacoraEvento
    physical = log.valores_posteriores["sello_cierre_fisico"].as_string().is_not(None)
    historical = select(log.id_evento).where(
        or_(
            physical,
            (log.accion.in_(("RESTAURACION_ADMITIDA", "RESTAURACION_INICIADA"))
             & (func.jsonb_typeof(log.valores_posteriores) != "null")),
            log.valores_posteriores["tipo_evidencia"].as_string() == "ADMISION_ORIGINAL_V2",
            log.valores_posteriores["sello_reclamacion"].as_string().is_not(None),
            log.valores_posteriores["sello_autorizacion"].as_string().is_not(None),
        ),
    )
    if candidate is not None:
        # T1 y T2 entregan la fila bloqueada y validada, nunca un UUID de exclusión.
        if candidate not in db or candidate.tipo != "RESTAURACION":
            return True
        if owner is None:
            if (candidate.estado != "PENDIENTE" or candidate.worker_id is not None
                    or candidate.claimed_at is not None):
                return True
        elif (candidate.estado != "VALIDANDO" or candidate.worker_id != str(owner)
              or candidate.claimed_at is None or candidate.resultado_json.get("id_reclamacion") != str(owner)):
            return True
        query = query.where(op.id_operacion != candidate.id_operacion)
        historical = historical.where(log.id_evento != UUID(candidate.resultado_json["id_evento_admision"]))
    if verified_start is not None:
        # Sólo la lectura del plan durable, tras autenticar ambas fases bajo bloqueo.
        start = verified_start
        if (candidate is None or owner is None or start not in db
                or candidate.resultado_json.get("fase_coordinador") != "RECLAMADA"
                or candidate.resultado_json.get("id_evento_inicio") != str(start.id_evento)
                or candidate.resultado_json.get("id_evento_admision") != str(start.evento_relacionado_id)
                or start.accion != "RESTAURACION_INICIADA" or start.entidad_id != str(candidate.id_operacion)
                or start.correlation_id != candidate.correlation_id or start.ocurrido_at != candidate.claimed_at
                or start.datos_evento.get("id_reclamacion") != str(owner)):
            return True
        historical = historical.where(log.id_evento != start.id_evento)
    if laboratory_t0 is not None:
        # Nunca recibir listas de exclusiones del llamador.
        markers = select(log.id_evento, log.entidad_id).where(physical).with_for_update(read=True)
        for marker, entity in db.execute(markers):
            try:
                from app.services.restore_physical_history import safe_history
                row = db.get(op, UUID(entity), with_for_update=True, populate_existing=True)
                ids = safe_history(db, row, laboratory_t0, config, marker)
            except Exception:
                return True
            query = query.where(op.id_operacion != row.id_operacion)
            historical = historical.where(log.id_evento.not_in(ids))
    if db.scalar(historical.limit(1)) is not None:
        return True
    with db.execute(query.execution_options(yield_per=64)) as rows:
        for batch in rows.partitions(64):
            expected = {}
            for row in batch:
                if not ResultadoRestauracionInterno.cierre_seguro(row):
                    return True
                for field, action, result in (
                    ("id_evento_admision", "RESTAURACION_ADMITIDA", "EXITOSO"),
                    ("id_evento_inicio", "RESTAURACION_INICIADA", "EXITOSO"),
                    ("id_evento_resultado", "RESTAURACION_RESULTADO_REGISTRADO",
                     "EXITOSO" if row.estado == "EXITOSA" else "FALLIDO"),
                ):
                    key = UUID(row.resultado_json[field])
                    if key in expected:
                        return True
                    expected[key] = (row, action, result, field)
            log = BitacoraEvento
            events = select(
                log.id_evento, log.correlation_id, log.entidad_id, log.resultado,
                log.accion, log.datos_evento, log.error_codigo,
            ).where(log.id_evento.in_(list(expected)), log.modulo == "RESPALDOS",
                    log.categoria == "FUNCIONAL", log.entidad_tipo == "OPERACION_RESPALDO")
            for key, correlation, entity, result, action, data, code in db.execute(events):
                row, expected_action, outcome, field = expected.pop(key)
                if (action != expected_action
                        or (row.correlation_id, str(row.id_operacion), outcome) != (correlation, entity, result)
                        or not isinstance(data, dict) or data.get("id_respaldo") != str(row.id_respaldo)
                        or (result == "EXITOSO" and code is not None)):
                    return True
                if field == "id_evento_resultado" and (
                    data.get("estado") != row.estado
                    or code != TERMINALES_RESTAURACION[row.resultado_json["resultado_ejecutor"]][1]
                    or data.get("resultado_ejecutor") != row.resultado_json["resultado_ejecutor"]
                ):
                    return True
                if field == "id_evento_admision" and (
                    data.get("estado") != "PENDIENTE"
                    or data.get("id_confirmacion") != row.resultado_json["id_confirmacion"]
                ):
                    return True
            if expected:
                return True
    return False


def lock_restore_backup(db: Session, backup_id: UUID) -> RespaldoControl | None:
    return db.get(RespaldoControl, backup_id, with_for_update=True, populate_existing=True)


def lock_restore_challenge(db: Session, digest: str) -> ConfirmacionRestauracionControl | None:
    return db.scalar(select(ConfirmacionRestauracionControl).where(
        ConfirmacionRestauracionControl.token_hash == digest
    ).with_for_update().execution_options(populate_existing=True))


def insert_restore_challenge(db: Session, **values: object) -> ConfirmacionRestauracionControl:
    challenge = ConfirmacionRestauracionControl(**values)
    db.add(challenge)
    db.flush()
    return challenge


def insert_pending_restore(db: Session, **values: object) -> OperacionRespaldoControl:
    operation = OperacionRespaldoControl(tipo="RESTAURACION", estado="PENDIENTE", **values)
    db.add(operation)
    db.flush()
    return operation


def lock_restore_candidate(db: Session, operation_id: UUID) -> OperacionRespaldoControl | None:
    # lock_restore_transaction verifica la raíz y el motor antes del primer bloqueo.
    lock_restore_transaction(db)
    return db.get(OperacionRespaldoControl, operation_id, with_for_update=True, populate_existing=True)


def lock_consumed_challenge(db: Session, confirmation_id: UUID) -> ConfirmacionRestauracionControl | None:
    return db.get(ConfirmacionRestauracionControl, confirmation_id,
                  with_for_update=True, populate_existing=True)


def restore_phase_events(db: Session, op: OperacionRespaldoControl) -> list[BitacoraEvento]:
    query = _phases(op)
    return list(db.scalars(query.with_for_update(read=True).execution_options(populate_existing=True)))


def _phases(op):
    log = BitacoraEvento
    return select(log).where(
        log.accion.in_(("RESTAURACION_ADMITIDA", "RESTAURACION_INICIADA",
                        "RESTAURACION_EJECUCION_AUTORIZADA", "RESTAURACION_RESULTADO_REGISTRADO")),
        or_(log.correlation_id == op.correlation_id, log.entidad_id == str(op.id_operacion)),
    )


def restore_snapshot(db: Session, operation_id: UUID):
    """Lectura MVCC sin bloqueos de fila. Nunca valida una transición de escritura."""
    if db.connection().exec_driver_sql(
        "SELECT current_setting('transaction_read_only'), current_setting('transaction_isolation')"
    ).one() != ("on", "repeatable read"):
        raise RestoreTransactionError()
    op = db.get(OperacionRespaldoControl, operation_id)
    if op is None:
        raise RestoreTransactionError()
    rows = list(db.scalars(_admissions(op.idempotency_key, op)))
    phases = list(db.scalars(_phases(op).limit(5)))
    challenge = db.get(ConfirmacionRestauracionControl, op.correlation_id)
    return op, rows, phases, challenge


def claim_recorded(db: Session, claim_id: UUID) -> bool:
    log = BitacoraEvento
    return db.scalar(select(log.id_evento).where(
        log.accion == "RESTAURACION_INICIADA",
        log.datos_evento["id_reclamacion"].as_string() == str(claim_id),
    ).limit(1)) is not None


def _write_restore_claim(db: Session, candidate: OperacionRespaldoControl, claim_id: UUID,
                         started_at: datetime, document: dict) -> None:
    op = OperacionRespaldoControl
    # Los escritores T1 están serializados por el bloqueo global. No regenerar
    # silenciosamente un identificador ya registrado.
    if claim_id.version != 4 or db.scalar(select(op.id_operacion).where(op.worker_id == str(claim_id)).limit(1)):
        raise RestoreTransactionError()
    statement = update(op).where(
        op.id_operacion == candidate.id_operacion, op.tipo == "RESTAURACION", op.estado == "PENDIENTE",
        op.worker_id.is_(None), op.claimed_at.is_(None), op.started_at.is_(None),
        op.heartbeat_at.is_(None), op.completed_at.is_(None), op.resultado_restauracion.is_(None),
        op.correlation_id == candidate.correlation_id, op.id_respaldo == candidate.id_respaldo,
        op.resultado_json == candidate.resultado_json,
    ).values(estado="VALIDANDO", worker_id=str(claim_id), claimed_at=started_at,
             started_at=started_at, resultado_json=document).returning(op.id_operacion)
    ids = db.scalars(statement.execution_options(synchronize_session=False)).all()
    if ids != [candidate.id_operacion]:
        raise RestoreTransactionError()
    db.refresh(candidate)


def _write_simulated_authorization(db: Session, candidate: OperacionRespaldoControl,
                                   owner: UUID, document: dict) -> None:
    """T2 simulada, sin commit ni posibilidad de volver a autorizar una fila ya avanzada."""
    _write_authorization(db, candidate, owner, document)


def _write_authorization(db: Session, candidate: OperacionRespaldoControl, owner: UUID, document: dict) -> None:
    """CAS común a ambas modalidades. El llamador autentica y registra el evento en la misma raíz."""
    op = OperacionRespaldoControl
    statement = update(op).where(
        op.id_operacion == candidate.id_operacion, op.tipo == "RESTAURACION", op.estado == "VALIDANDO",
        op.worker_id == str(owner), op.claimed_at == candidate.claimed_at, op.started_at == candidate.started_at,
        op.id_respaldo == candidate.id_respaldo, op.correlation_id == candidate.correlation_id,
        op.completed_at.is_(None), op.resultado_restauracion.is_(None), op.resultado_json == candidate.resultado_json,
    ).values(estado="RESTAURANDO", resultado_json=document).returning(op.id_operacion)
    if db.scalars(statement.execution_options(synchronize_session=False)).all() != [candidate.id_operacion]:
        raise RestoreTransactionError()
    db.refresh(candidate)


def _write_simulated_closure(db: Session, candidate: OperacionRespaldoControl, owner: UUID,
                             completed_at: datetime, document: dict, classification) -> None:
    """T3 solo admite un cierre conservador de simulación. El llamador confirma la raíz."""
    if (classification.estado != "INTERRUMPIDA" or classification.resultado_restauracion is not None
            or not classification.revision_obligatoria or document["resultado_ejecutor"] is not None):
        raise RestoreTransactionError()
    _write_closure(db, candidate, owner, completed_at, document, classification)


def _write_closure(db, candidate, owner, completed_at, document, classification):
    op = OperacionRespaldoControl
    statement = update(op).where(
        op.id_operacion == candidate.id_operacion, op.tipo == "RESTAURACION", op.estado == "RESTAURANDO",
        op.worker_id == str(owner), op.claimed_at == candidate.claimed_at, op.started_at == candidate.started_at,
        op.id_respaldo == candidate.id_respaldo, op.correlation_id == candidate.correlation_id,
        op.completed_at.is_(None), op.resultado_restauracion.is_(None), op.error_codigo.is_(None),
        op.resultado_json == candidate.resultado_json,
    ).values(estado=classification.estado, resultado_restauracion=classification.resultado_restauracion,
             completed_at=completed_at, error_codigo=document["error_codigo"],
             resultado_json=document).returning(op.id_operacion)
    if db.scalars(statement.execution_options(synchronize_session=False)).all() != [candidate.id_operacion]:
        raise RestoreTransactionError()
    db.refresh(candidate)


_UNSET = object()
RESPALDO_UPDATE_FIELDS = frozenset(
    {
        "estado",
        "format_version",
        "sha256",
        "size_bytes",
        "table_count",
        "row_count",
        "manifest_json",
        "postgres_version",
        "application_version",
        "started_at",
        "completed_at",
        "validated_at",
        "error_codigo",
        "error_detalle",
        "eliminado_at",
    }
)


def _validate_backup_format(values, current=None):
    # No inferir ni reparar versiones al consultar o cambiar metadatos ajenos al formato.
    if values.get("estado") != "DISPONIBLE" and not {"format_version", "manifest_json"}.intersection(values):
        return
    version = values.get("format_version", getattr(current, "format_version", None))
    manifest = values.get("manifest_json", getattr(current, "manifest_json", None))
    if (not supported_format_version(version) or not isinstance(manifest, dict)
            or not supported_format_version(manifest.get("format_version"))
            or manifest["format_version"] != version):
        raise ValueError("Versión de respaldo ausente o incompatible")
    if current is not None:
        previous = getattr(current, "format_version", None)
        if (previous is not None and previous != version) or (
            previous is None and current.estado not in {"GENERANDO", "VALIDANDO", "PENDIENTE"}
        ):
            raise ValueError("No se puede sustituir la versión del respaldo")


def create_respaldo(db: Session, **values: object) -> RespaldoControl:
    _validate_backup_format(values)
    respaldo = RespaldoControl(**values)
    db.add(respaldo)
    db.commit()
    db.refresh(respaldo)
    return respaldo


def get_respaldo_by_id(db: Session, respaldo_id: UUID) -> RespaldoControl | None:
    return db.get(RespaldoControl, respaldo_id)


def update_respaldo(
    db: Session,
    respaldo: RespaldoControl,
    **values: object,
) -> RespaldoControl:
    for field in values:
        if field not in RESPALDO_UPDATE_FIELDS:
            raise ValueError(f"Campo de respaldo no permitido: {field}")
    _validate_backup_format(values, respaldo)
    for field, value in values.items():
        setattr(respaldo, field, value)
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except InvalidRequestError:
            # after_commit puede interrumpir el cierre cuando ya no cabe rollback.
            # Liberar la sesión sin inferir el resultado ni ocultar el error inicial.
            db.close()
        raise
    db.refresh(respaldo)
    return respaldo


def list_respaldos(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[RespaldoControl], int]:
    query = db.query(RespaldoControl)
    total = query.count()
    items = (
        query.order_by(RespaldoControl.created_at.desc(), RespaldoControl.id_respaldo.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return items, total


def has_automatic_backup_in_period(
    db: Session,
    *,
    start: datetime,
    end: datetime,
) -> bool:
    return (
        db.query(RespaldoControl.id_respaldo)
        .filter(
            RespaldoControl.origen == "AUTOMATICO",
            RespaldoControl.created_at >= start,
            RespaldoControl.created_at < end,
        )
        .first()
        is not None
    )


def create_operacion(db: Session, **values: object) -> OperacionRespaldoControl:
    operacion = OperacionRespaldoControl(**values)
    db.add(operacion)
    db.commit()
    db.refresh(operacion)
    return operacion


def get_operacion_by_id(db: Session, operacion_id: UUID) -> OperacionRespaldoControl | None:
    return db.get(OperacionRespaldoControl, operacion_id)


def update_operacion(
    db: Session,
    operacion: OperacionRespaldoControl,
    *,
    estado: str | None = None,
    heartbeat_at: datetime | None | object = _UNSET,
    resultado_json: dict | None | object = _UNSET,
    resultado_restauracion: str | None | object = _UNSET,
    error_codigo: str | None | object = _UNSET,
    error_detalle: str | None | object = _UNSET,
    completed_at: datetime | None | object = _UNSET,
) -> OperacionRespaldoControl:
    if operacion.tipo == "RESTAURACION":
        raise RestoreTransactionError()
    updates = {
        "heartbeat_at": heartbeat_at,
        "resultado_json": resultado_json,
        "resultado_restauracion": resultado_restauracion,
        "error_codigo": error_codigo,
        "error_detalle": error_detalle,
        "completed_at": completed_at,
    }
    if estado is not None:
        operacion.estado = estado
    for field, value in updates.items():
        if value is not _UNSET:
            setattr(operacion, field, value)
    db.commit()
    db.refresh(operacion)
    return operacion


def create_validacion(db: Session, **values: object) -> ValidacionRespaldoControl:
    validacion = ValidacionRespaldoControl(**values)
    db.add(validacion)
    db.commit()
    db.refresh(validacion)
    return validacion


def get_validacion_vigente(
    db: Session,
    *,
    respaldo_id: UUID,
    sha256: str,
    now: datetime | None = None,
) -> ValidacionRespaldoControl | None:
    current_time = now or datetime.now(UTC)
    return (
        db.query(ValidacionRespaldoControl)
        .filter(
            ValidacionRespaldoControl.id_respaldo == respaldo_id,
            ValidacionRespaldoControl.sha256 == sha256,
            ValidacionRespaldoControl.estado == "VALIDO",
            ValidacionRespaldoControl.expires_at > current_time,
        )
        .order_by(ValidacionRespaldoControl.created_at.desc())
        .first()
    )


def get_estado_mantenimiento(db: Session) -> EstadoSistemaControl | None:
    return db.get(EstadoSistemaControl, MAINTENANCE_STATE_KEY)


def set_estado_mantenimiento(
    db: Session,
    *,
    activo: bool,
    mensaje_publico: str,
    id_operacion: UUID | None = None,
    updated_at: datetime | None = None,
) -> EstadoSistemaControl:
    estado = get_estado_mantenimiento(db)
    if estado is None:
        estado = EstadoSistemaControl(clave=MAINTENANCE_STATE_KEY)
        db.add(estado)
    estado.activo = activo
    estado.id_operacion = id_operacion
    estado.mensaje_publico = mensaje_publico
    estado.updated_at = updated_at or datetime.now(UTC)
    db.commit()
    db.refresh(estado)
    return estado


def register_worker_heartbeat(
    db: Session,
    *,
    worker_id: str,
    started_at: datetime,
    heartbeat_at: datetime,
    estado: str,
    application_version: str | None = None,
    postgres_tools_version: str | None = None,
    id_operacion_actual: UUID | None = None,
) -> WorkerRespaldoControl:
    worker = db.get(WorkerRespaldoControl, worker_id)
    if worker is None:
        worker = WorkerRespaldoControl(worker_id=worker_id, started_at=started_at)
        db.add(worker)
    worker.last_heartbeat_at = heartbeat_at
    worker.application_version = application_version
    worker.postgres_tools_version = postgres_tools_version
    worker.estado = estado
    worker.id_operacion_actual = id_operacion_actual
    db.commit()
    db.refresh(worker)
    return worker


def create_ticket_descarga(db: Session, **values: object) -> TicketDescargaControl:
    ticket = TicketDescargaControl(**values)
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    return ticket


def consume_ticket_descarga(
    db: Session,
    *,
    token_hash: str,
    now: datetime | None = None,
) -> TicketDescargaControl | None:
    current_time = now or datetime.now(UTC)
    ticket = (
        db.query(TicketDescargaControl)
        .filter(
            TicketDescargaControl.token_hash == token_hash,
            TicketDescargaControl.consumed_at.is_(None),
            TicketDescargaControl.expires_at > current_time,
        )
        .with_for_update()
        .first()
    )
    if ticket is None:
        return None
    ticket.consumed_at = current_time
    db.commit()
    db.refresh(ticket)
    return ticket


def create_confirmacion_restauracion(
    db: Session,
    **values: object,
) -> ConfirmacionRestauracionControl:
    confirmacion = ConfirmacionRestauracionControl(**values)
    db.add(confirmacion)
    db.commit()
    db.refresh(confirmacion)
    return confirmacion


def consume_confirmacion_restauracion(
    db: Session,
    *,
    token_hash: str,
    now: datetime | None = None,
) -> ConfirmacionRestauracionControl | None:
    current_time = now or datetime.now(UTC)
    confirmacion = (
        db.query(ConfirmacionRestauracionControl)
        .filter(
            ConfirmacionRestauracionControl.token_hash == token_hash,
            ConfirmacionRestauracionControl.consumed_at.is_(None),
            ConfirmacionRestauracionControl.expires_at > current_time,
        )
        .with_for_update()
        .first()
    )
    if confirmacion is None:
        return None
    confirmacion.consumed_at = current_time
    db.commit()
    db.refresh(confirmacion)
    return confirmacion


__all__ = [
    "MAINTENANCE_STATE_KEY",
    "RESPALDO_UPDATE_FIELDS",
    "consume_confirmacion_restauracion",
    "consume_ticket_descarga",
    "create_confirmacion_restauracion",
    "create_operacion",
    "create_respaldo",
    "create_ticket_descarga",
    "create_validacion",
    "get_estado_mantenimiento",
    "get_operacion_by_id",
    "get_respaldo_by_id",
    "get_validacion_vigente",
    "has_automatic_backup_in_period",
    "list_respaldos",
    "register_worker_heartbeat",
    "set_estado_mantenimiento",
    "update_respaldo",
    "update_operacion",
]
