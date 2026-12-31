"""3.C: T1 en PostgreSQL 16. Admisiones V2 sintéticas, sin ejecución física."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import secrets
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.crud import crud_bitacora, crud_respaldos as crud
from app.models.models import (
    BitacoraEvento as Log, ConfirmacionRestauracionControl as Challenge,
    OperacionRespaldoControl as Op, RespaldoControl as Backup, Rol, Usuario,
)
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services import restore_audit, restore_claim
from app.services.audit_errors import AuditEngineError
from app.services.restore_admission import backup_identity, configuration_identity
from app.services.restore_claim import RestoreClaimError, admission_seal, claim_restore
from test_restauracion_v2 import admision
from test_restore_admission_persistence import (  # noqa: F401
    case, closed_operation, held, run_contenders, sandbox,
)


@pytest.fixture
def t1(case):
    return crear_t1(case)


def crear_t1(case):
    # Solo reutilizamos el esquema efímero, el actor, los respaldos y la configuración.
    # RestoreAdmission sigue generando V1. Esta fila V2 representa una futura T0.
    with case.db.begin() as db:
        assert 160000 <= int(db.scalar(text("SHOW server_version_num"))) < 170000
        now = crud.restore_now(db)
        backup = db.get(Backup, case.ids[0])
        user = db.get(Usuario, 1)
        op = Op(**vars(admision()))
        op.id_respaldo = backup.id_respaldo
        op.actor_original_id, op.actor_username_snapshot = "1", user.username
        op.created_at = op.actor_captured_at = now
        op.resultado_json.update(huella_respaldo=backup_identity(case.config, backup),
                                 huella_configuracion=configuration_identity(case.config))
        challenge = Challenge(
            id_confirmacion=op.correlation_id, id_respaldo=op.id_respaldo, actor_original_id="1",
            actor_username_snapshot=user.username, actor_role_snapshot="ADMIN",
            token_hash=secrets.token_hex(32), confirmation_phrase_hash=secrets.token_hex(32),
            created_at=now - timedelta(minutes=1), expires_at=now + timedelta(minutes=4), consumed_at=now,
        )
        db.add_all([op, challenge])
        db.flush()
        ctx = restore_audit.actor_context(user, "ADMIN", op.correlation_id, uuid4())
        with case.service.audit.operation(db, ctx) as audit:
            result = audit.success(
                categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_ADMITIDA",
                entidad_tipo="OPERACION_RESPALDO", entidad_id=str(op.id_operacion),
                datos_evento={"id_respaldo": str(op.id_respaldo), "estado": "PENDIENTE",
                              "id_confirmacion": str(op.correlation_id)},
                valores_posteriores={"sello_admision_v2": admission_seal(case.config, op, challenge)},
            )
        op.resultado_json = dict(op.resultado_json, id_evento_admision=str(result.event_id))
        db.flush()
        V2.leer_operacion(op)
        return SimpleNamespace(db=case.db, config=case.config, oid=op.id_operacion, cid=op.correlation_id,
                               bid=op.id_respaldo, other=case.ids[1], event=result.event_id,
                               raw=deepcopy(op.resultado_json))


def reclamar(t1):
    with t1.db.begin() as db:
        return claim_restore(db, t1.oid, config=t1.config)


def inicios(db):
    return db.scalars(select(Log).where(Log.accion == "RESTAURACION_INICIADA")).all()


def pendiente(t1):
    with t1.db() as reader:
        op = reader.get(Op, t1.oid)
        assert op.estado == "PENDIENTE" and op.worker_id is op.claimed_at is op.started_at is None
        assert op.resultado_json == t1.raw and not inicios(reader)


def propietario(t1, owner):
    with t1.db() as db:
        op = db.get(Op, t1.oid)
        doc = V2.leer_operacion(op)
        assert owner.version == 4 and op.worker_id == str(owner) and doc.id_reclamacion == owner
        assert op.estado == "VALIDANDO" and op.created_at <= op.claimed_at == op.started_at
        assert op.heartbeat_at is op.completed_at is op.resultado_restauracion is None
        [start] = inicios(db)
        assert start.id_evento == doc.id_evento_inicio and start.evento_relacionado_id == t1.event
        assert start.actor_tipo == "SISTEMA" and start.usuario_id is None and start.resultado == "EXITOSO"
        assert start.entidad_id == str(t1.oid) and start.correlation_id == t1.cid
        assert start.datos_evento == {"id_respaldo": str(t1.bid), "id_reclamacion": str(owner)}
        assert op.resultado_json == dict(t1.raw, id_reclamacion=str(owner), fase_coordinador="RECLAMADA",
                                         id_evento_inicio=str(start.id_evento))
        assert db.get(Challenge, t1.cid).consumed_at == op.created_at
        assert db.get(Log, t1.event).accion == "RESTAURACION_ADMITIDA"
        assert len(db.scalars(select(Log)).all()) == 2
        assert crud.restore_blocked(db)


@pytest.mark.parametrize("confirmar", [False, True])
def test_B3_C_visibilidad(t1, confirmar):
    with t1.db() as db:
        with db.begin():
            assert crud.restore_blocked(db)
            cached = db.get(Op, t1.oid)
            owner = claim_restore(db, t1.oid, config=t1.config)
            assert cached.worker_id == str(owner) and db.in_transaction()
            assert held(db, db.scalar(text("SELECT pg_backend_pid()")))
            assert len(inicios(db)) == 1
            pendiente(t1)
            if not confirmar:
                db.rollback()
    if confirmar:
        propietario(t1, owner)
    else:
        pendiente(t1)


def test_B3_C_concurrentes(t1, monkeypatch):
    owners = []

    def winner():
        owners.append(reclamar(t1))

    def loser():
        with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
            reclamar(t1)

    # Dos conexiones físicas. El primer trabajador espera a que pg_blocking_pids
    # demuestre la contención del segundo sobre el bloqueo asesor.
    run_contenders(t1, monkeypatch, winner, loser)
    [owner] = owners
    propietario(t1, owner)


def test_B3_C_espera_fila_y_refresca(t1):
    ready = Event()
    pids = []

    def contender():
        with t1.db.begin() as db:
            stale = db.get(Op, t1.oid)
            assert stale.estado == "PENDIENTE"
            pids.append(db.scalar(text("SELECT pg_backend_pid()")))
            ready.set()
            with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
                claim_restore(db, t1.oid, config=t1.config)
            assert stale.estado == "INTERRUMPIDA"

    with ThreadPoolExecutor(max_workers=1) as pool:
        with t1.db.begin() as holder:
            row = holder.get(Op, t1.oid, with_for_update=True)
            future = pool.submit(contender)
            assert ready.wait(4)
            deadline = monotonic() + 3
            while not holder.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                    {"pid": pids[0]}):
                if monotonic() >= deadline:
                    pytest.fail("No se observó la espera física de la fila candidata")
            assert held(holder, pids[0])
            row.estado = "INTERRUMPIDA"
        future.result(timeout=6)
    with t1.db() as db:
        assert not inicios(db)


def test_B3_C_no_sobrescribir(t1):
    owner = reclamar(t1)
    with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
        reclamar(t1)
    with t1.db.begin() as db:
        with pytest.raises(crud.RestoreTransactionError):
            crud.update_operacion(db, db.get(Op, t1.oid), estado="PENDIENTE", resultado_json=t1.raw)
    propietario(t1, owner)


def test_B3_C_inexistente(t1):
    with pytest.raises(RestoreClaimError, match="RESTORE_NOT_FOUND"):
        with t1.db.begin() as db:
            claim_restore(db, uuid4(), config=t1.config)
    pendiente(t1)


def test_B3_C_admision_productiva_v1_bloqueada(case):
    result = case.admit(**case.issue())
    with pytest.raises(RestoreClaimError, match="RESTORE_CLAIM_INVALID"):
        with case.db.begin() as db:
            claim_restore(db, result.operation_id, config=case.config)
    with case.db() as db:
        op = db.get(Op, result.operation_id)
        assert op.estado == "PENDIENTE" and op.resultado_json["version"] == 1
        assert op.worker_id is None and not inicios(db)


@pytest.mark.parametrize("fallo", [
    "tipo", "terminal", "worker", "claimed", "started", "heartbeat", "correlacion", "actor", "nombre",
    "version", "campo", "huella", "id_evento", "clave", "respaldo", "eliminado", "destino", "rol", "inactivo",
    "ausente", "sin_consumo", "consumo_tardio", "otro_respaldo", "otro_actor", "token",
    "sin_evento", "sin_sello", "sello", "accion", "entidad", "actor_evento", "datos", "duplicado",
])
def test_B3_C_incompatible(t1, fallo):
    # El esquema de prueba sin trigger permite inyectar incoherencias de bitácora.
    with t1.db.begin() as db:
        op = db.get(Op, t1.oid)
        challenge = db.get(Challenge, t1.cid)
        log = db.get(Log, t1.event)
        if fallo == "tipo":
            op.tipo = "VALIDACION"
        elif fallo == "terminal":
            op.estado = "EXITOSA"
        elif fallo == "worker":
            op.worker_id = str(uuid4())
        elif fallo == "claimed":
            op.claimed_at = op.created_at
        elif fallo == "started":
            op.started_at = op.created_at
        elif fallo == "heartbeat":
            op.heartbeat_at = op.created_at
        elif fallo == "correlacion":
            op.correlation_id = uuid4()
        elif fallo == "actor":
            op.actor_original_id = "2"
        elif fallo == "nombre":
            op.actor_nombre_snapshot = "otro"
        elif fallo == "version":
            op.resultado_json = dict(t1.raw, version=3)
        elif fallo == "campo":
            op.resultado_json = {k: v for k, v in t1.raw.items() if k != "cleanup_codes"}
        elif fallo == "huella":
            op.resultado_json = dict(t1.raw, huella_solicitud="d" * 64)
        elif fallo == "id_evento":
            op.resultado_json = dict(t1.raw, id_evento_admision=str(uuid4()))
        elif fallo == "clave":
            op.idempotency_key = str(uuid4())
        elif fallo == "respaldo":
            db.get(Backup, t1.bid).sha256 = secrets.token_hex(32)
        elif fallo == "eliminado":
            db.get(Backup, t1.bid).eliminado_at = op.created_at
        elif fallo == "destino":
            t1.config.restore_recovery_expected_database = "otra"
        elif fallo == "rol":
            db.get(Rol, 1).nombre = "Admin"
        elif fallo == "inactivo":
            db.get(Usuario, 1).activo = False
        elif fallo == "ausente":
            db.delete(challenge)
        elif fallo == "sin_consumo":
            challenge.consumed_at = None
        elif fallo == "consumo_tardio":
            challenge.expires_at = challenge.consumed_at
        elif fallo == "otro_respaldo":
            challenge.id_respaldo = t1.other
        elif fallo == "otro_actor":
            challenge.actor_original_id = "2"
        elif fallo == "token":
            challenge.token_hash = secrets.token_hex(32)
        elif fallo == "sin_evento":
            db.delete(log)
        elif fallo == "sin_sello":
            log.valores_posteriores = None
        elif fallo == "sello":
            log.valores_posteriores = {"sello_admision_v2": "f" * 64}
        elif fallo == "accion":
            log.accion = "RESTAURACION_INICIADA"
        elif fallo == "entidad":
            log.entidad_id = str(uuid4())
        elif fallo == "actor_evento":
            log.usuario_id = 2
        elif fallo == "datos":
            log.datos_evento = {}
        elif fallo == "duplicado":
            db.add(Log(categoria="FUNCIONAL", modulo="RESPALDOS", accion="RESTAURACION_ADMITIDA",
                       correlation_id=t1.cid, actor_tipo="SISTEMA", resultado="EXITOSO", schema_version=1))
        else:
            pytest.fail(fallo)
    with pytest.raises(RestoreClaimError):
        reclamar(t1)
    with t1.db() as db:
        assert db.get(Op, t1.oid).estado != "VALIDANDO"
        assert len(inicios(db)) == int(fallo == "accion")


@pytest.mark.parametrize("kind", ["RESTAURACION", "RECUPERACION"])
def test_B3_C_otro_bloqueante(t1, kind):
    with t1.db.begin() as db:
        db.add(Op(tipo=kind, estado="INTERRUMPIDA", actor_source="SYSTEM", resultado_json={"requiere_revision": True}))
    with pytest.raises(RestoreClaimError, match="RESTORE_BLOCKED"):
        reclamar(t1)
    pendiente(t1)


def test_B3_C_cierre_v1_seguro(case):
    with case.db.begin() as db:
        closed_operation(db)
    t1 = crear_t1(case)
    owner = reclamar(t1)
    with t1.db() as db:
        assert db.get(Op, t1.oid).worker_id == str(owner)
        assert len(inicios(db)) == 2  # El cierre V1 conserva su propio inicio.


@pytest.mark.parametrize("modo", ["sin_evento", "incompatible"])
def test_B3_C_inicio_no_persistido_o_incompatible(t1, monkeypatch, modo):
    crear = crud_bitacora.create_bitacora_evento

    def interceptar(db, entrada):
        if modo == "sin_evento":
            return SimpleNamespace(id_evento=uuid4())
        entrada.datos_evento["id_reclamacion"] = str(uuid4())
        return crear(db, entrada)

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", interceptar)
    with t1.db.begin() as db:
        with pytest.raises(RestoreClaimError, match="RESTORE_START_AUDIT_INVALID"):
            claim_restore(db, t1.oid, config=t1.config)
    pendiente(t1)


def test_B3_C_uuid_repetido(t1, monkeypatch):
    previo = uuid4()
    with t1.db.begin() as db:
        db.add(Op(tipo="VALIDACION", estado="EXITOSA", worker_id=str(previo), actor_source="SYSTEM"))
    monkeypatch.setattr(restore_claim, "uuid4", lambda: previo)
    with pytest.raises(crud.RestoreTransactionError):
        reclamar(t1)
    pendiente(t1)


@pytest.mark.parametrize("flag", ["restore_recovery_enabled", "audit_enabled"])
def test_B3_C_deshabilitada(t1, flag):
    setattr(t1.config, flag, False)
    with pytest.raises(RestoreClaimError, match="RESTORE_DISABLED"):
        reclamar(t1)
    pendiente(t1)


@pytest.mark.parametrize("momento", ["antes", "despues", "condicion"])
def test_B3_C_atomicidad(t1, monkeypatch, momento):
    crear = crud_bitacora.create_bitacora_evento

    def interceptar(db, entrada):
        assert entrada.accion == "RESTAURACION_INICIADA"
        if momento == "antes":
            raise RuntimeError("fallo simulado previo al flush")
        log = crear(db, entrada)
        if momento == "despues":
            raise RuntimeError("fallo simulado posterior al flush")
        db.execute(update(Op).where(Op.id_operacion == t1.oid).values(worker_id=str(uuid4()))
                   .execution_options(synchronize_session=False))
        return log

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", interceptar)
    esperado = crud.RestoreTransactionError if momento == "condicion" else AuditEngineError
    with t1.db.begin() as db:
        with pytest.raises(esperado):
            claim_restore(db, t1.oid, config=t1.config)
    pendiente(t1)


@pytest.mark.parametrize("modo", ["sin_raiz", "autobegin", "anidada", "sucia", "autocommit",
                                 "repetible", "serializable", "conexion", "multibind"])
def test_B3_C_transaccion_incompatible(t1, modo):
    engine = t1.db.kw["bind"]
    with pytest.raises(crud.RestoreTransactionError):
        if modo == "conexion":
            with engine.begin() as conn, Session(bind=conn) as db, db.begin():
                claim_restore(db, t1.oid, config=t1.config)
        elif modo == "multibind":
            with Session(bind=engine, binds={Log: engine.execution_options()}) as db, db.begin():
                claim_restore(db, t1.oid, config=t1.config)
        else:
            with t1.db() as db:
                if modo == "autobegin":
                    db.get(Op, t1.oid)
                elif modo != "sin_raiz":
                    db.begin()
                if modo == "anidada":
                    db.begin_nested()
                elif modo == "sucia":
                    db.get(Op, t1.oid).estado = "INTERRUMPIDA"
                elif modo in ("autocommit", "repetible", "serializable"):
                    level = {"autocommit": "AUTOCOMMIT", "repetible": "REPEATABLE READ",
                             "serializable": "SERIALIZABLE"}[modo]
                    db.connection(execution_options={"isolation_level": level})
                claim_restore(db, t1.oid, config=t1.config)
    pendiente(t1)
