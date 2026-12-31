"""PostgreSQL real, transacciones raíz independientes en un esquema efímero por caso."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import hashlib
import json
import secrets
from threading import Barrier, Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from jose import jwt
import pytest
from pydantic import SecretStr
from sqlalchemy import JSON, event, null, select, text, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.crud import crud_bitacora, crud_respaldos as crud
from app.models.models import (
    BitacoraEvento as Log, ConfirmacionRestauracionControl as Challenge,
    OperacionRespaldoControl as Op, RespaldoControl as Backup, Rol, Usuario,
)
from app.schemas.respaldo import (
    ResultadoRestauracionInterno, SolicitudDesafioRestauracion, SolicitudRestauracion,
)
from app.services import restore_admission, restore_audit
from app.services.restore_admission import AdmissionError, RestoreAdmission


@pytest.fixture
def sandbox(persistent_test_engine):
    schema = "test_admission_" + uuid4().hex
    engine = persistent_test_engine.execution_options(
        schema_translate_map={None: schema, "public": schema, "control_respaldo": schema}
    )
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
        for model in (Rol, Usuario, Backup, Challenge, Op, Log):
            model.__table__.create(conn)
    try:
        yield sessionmaker(bind=engine, autoflush=False)
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


@pytest.fixture
def case(sandbox):
    # Configuración de prueba en memoria. No se carga ni se altera el destino real.
    config = SimpleNamespace(
        secret_key=secrets.token_hex(32), jwt_algorithm="HS256", audit_enabled=True,
        audit_max_json_bytes=8192, restore_recovery_enabled=True,
        restore_recovery_expected_host="isolated.invalid", restore_recovery_expected_port=5432,
        restore_recovery_expected_database="isolated", restore_recovery_expected_user="test",
        restore_recovery_expected_system_identifier="123", restore_recovery_database_url=SecretStr(secrets.token_hex(32)),
        backup_storage_dir="/test",
    )
    password = secrets.token_hex(16)
    with sandbox.begin() as db:
        db.add(Rol(id_rol=1, nombre="ADMIN"))
        db.flush()
        for i in (1, 2):
            db.add(Usuario(id_usuario=i, id_rol=1, username=f"user{i}", nombre="A", apellido="B",
                           password_hash=hashlib.sha256(password.encode()).hexdigest()))
        ids = [uuid4(), uuid4()]
        for identifier in ids:
            name = f"dafreq-backup-20261222T120000+0000-{identifier}.dafreq-backup"
            db.add(Backup(id_respaldo=identifier, nombre_archivo=name, ruta_relativa=name,
                          estado="DISPONIBLE", actor_source="USER", origen="MANUAL",
                          size_bytes=100, sha256=secrets.token_hex(32)))
    service = RestoreAdmission(config=config, session_factory=sandbox)

    def credential(actor):
        return SecretStr(jwt.encode({"sub": str(actor), "nonce": uuid4().hex,
                                     "exp": datetime.now(UTC) + timedelta(hours=1)}, config.secret_key))

    def issue(actor=1, backup=None, wrong=False):
        args = dict(actor_id=actor, credential=credential(actor), backup_id=backup or ids[0])
        response = service.issue(
            **args, request_id=uuid4(),
            request=SolicitudDesafioRestauracion(password=secrets.token_hex(12) if wrong else password),
        )
        return dict(**args, request_id=uuid4(), idempotency_key=str(uuid4()),
                    request=SolicitudRestauracion(challenge_token=response.challenge_token,
                                                  confirmation_phrase=response.confirmation_phrase))

    return SimpleNamespace(db=sandbox, config=config, issue=issue, ids=ids, password=password,
                           service=service, admit=service.admit, credential=credential)


def closed_operation(db, op=None, *, kind="RESTAURACION", reverted=False, key=None):
    if op is None:
        op = Op(tipo=kind, estado="RESTAURANDO", actor_source="SYSTEM", idempotency_key=key)
        db.add(op)
    db.flush()
    op.estado = op.resultado_restauracion = "FALLIDA_SIN_CAMBIOS" if reverted else "EXITOSA"
    if op.id_respaldo is None:
        op.id_respaldo = db.scalar(select(Backup.id_respaldo).order_by(Backup.id_respaldo))
    op.error_codigo = "PG_RESTORE_FAILED" if reverted else None
    op.started_at = op.completed_at = crud.restore_now(db)
    existing = op.resultado_json
    doc = ResultadoRestauracionInterno.model_validate(existing) if existing else ResultadoRestauracionInterno(
        id_confirmacion=op.correlation_id, correlation_id=op.correlation_id,
        huella_solicitud=secrets.token_hex(32), huella_respaldo=secrets.token_hex(32),
        huella_configuracion=secrets.token_hex(32), requiere_revision=False, id_evento_admision=uuid4(),
    )
    doc.id_evento_inicio, doc.id_evento_resultado = uuid4(), uuid4()
    doc.fase_coordinador, doc.origen_resultado = "FINALIZADA", "EJECUTOR"
    doc.resultado_ejecutor = "REVERTIDA" if reverted else "VERIFICADA"
    doc.error_codigo = op.error_codigo
    op.resultado_json = doc.model_dump(mode="json")
    for identifier, action, data in (
        (doc.id_evento_admision, "RESTAURACION_ADMITIDA",
         {"id_confirmacion": str(doc.id_confirmacion), "estado": "PENDIENTE"}),
        (doc.id_evento_inicio, "RESTAURACION_INICIADA", {}),
        (doc.id_evento_resultado, "RESTAURACION_RESULTADO_REGISTRADO",
         {"estado": op.estado, "resultado_ejecutor": doc.resultado_ejecutor}),
    ):
        if existing and identifier == doc.id_evento_admision:
            continue
        failed = reverted and identifier == doc.id_evento_resultado
        db.add(Log(id_evento=identifier, categoria="FUNCIONAL", modulo="RESPALDOS", actor_tipo="SISTEMA",
                   accion=action, entidad_tipo="OPERACION_RESPALDO", entidad_id=str(op.id_operacion),
                   correlation_id=op.correlation_id, resultado="FALLIDO" if failed else "EXITOSO",
                   datos_evento=dict(data, id_respaldo=str(op.id_respaldo)),
                   error_codigo="RESTORE_ROLLED_BACK" if failed else None, schema_version=1))
    db.flush()
    assert not crud.restore_blocked(db)
    return op


def assert_empty(case):
    with case.db() as db:
        assert not db.scalar(select(Op.id_operacion))
        assert not db.scalar(select(Challenge.id_confirmacion).where(Challenge.consumed_at.is_not(None)))
        assert not db.scalar(select(Log.id_evento).where(Log.accion == "RESTAURACION_ADMITIDA"))


def test_R27_R33_R50_R79_replay_after_expiration(case):
    args = case.issue()
    result = case.admit(**args)
    with case.db.begin() as db:
        challenge = db.scalars(select(Challenge)).one()
        assert challenge.consumed_at and challenge.expires_at - challenge.created_at == timedelta(minutes=5)
        challenge.expires_at = crud.restore_now(db) - timedelta(seconds=1)
        op = db.scalars(select(Op)).one()
        log = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one()
        assert op.estado == "PENDIENTE" and op.actor_original_id == "1"
        assert op.id_respaldo == args["backup_id"] and op.idempotency_key == args["idempotency_key"]
        assert op.correlation_id == log.correlation_id and log.usuario_id == 1
        assert op.resultado_json["id_confirmacion"] == str(challenge.id_confirmacion)
        assert op.resultado_json["id_evento_admision"] == str(log.id_evento)
        assert op.resultado_json["resultado_ejecutor"] is None
        assert op.resultado_json["reintento_automatico"] is False
        raw = json.dumps(op.resultado_json)
        assert args["credential"].get_secret_value() not in raw
        assert args["request"].challenge_token.get_secret_value() not in raw
        assert case.config.restore_recovery_expected_host not in raw
    replay = case.admit(**dict(args, request_id=uuid4()))
    assert result.created and not replay.created and result.operation_id == replay.operation_id
    with case.db() as db:
        assert len(db.scalars(select(Op)).all()) == 1
        assert len(db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()) == 1


@pytest.mark.parametrize("variant", ["actor", "backup", "phrase", "challenge", "credential"])
def test_R28_R78_replay_conflict(case, variant):
    args = case.issue()
    case.admit(**args)
    change_request(case, args, variant)
    with pytest.raises(AdmissionError, match="IDEMPOTENCY_CONFLICT"):
        case.admit(**args)


def change_request(case, args, variant):
    if variant == "actor":
        args.update(actor_id=2, credential=case.credential(2))
    elif variant == "backup":
        args.update(backup_id=case.ids[1])
    elif variant == "credential":
        args.update(credential=case.credential(1))
    else:
        changes = ({"confirmation_phrase": "otra"} if variant == "phrase"
                   else {"challenge_token": SecretStr(secrets.token_urlsafe(32))})
        args["request"] = args["request"].model_copy(update=changes)


@pytest.mark.parametrize("variant,code", [
    ("actor", "CONFIRMATION_INVALID"), ("backup", "CONFIRMATION_INVALID"),
    ("phrase", "CONFIRMATION_INVALID"), ("credential", "CONFIRMATION_INVALID"),
    ("password", "CONFIRMATION_INVALID"), ("role", "ADMIN_REQUIRED"),
    ("hash", "CONFIRMATION_INVALID"), ("expired", "CONFIRMATION_EXPIRED"),
    ("status", "BACKUP_NOT_AVAILABLE"), ("target", "CONFIRMATION_INVALID"),
    ("disabled", "RESTORE_DISABLED"), ("audit", "RESTORE_UNAVAILABLE"),
])
def test_R07_R08_R09_R10_R18_R25_R76_R84_R85_R88_binding(case, variant, code):
    args = case.issue()
    with case.db.begin() as db:
        if variant == "password":
            db.get(Usuario, 1).password_hash = secrets.token_hex(32)
        elif variant == "role":
            db.get(Rol, 1).nombre = "ADMIN_DOCS"
        elif variant == "hash":
            db.get(Backup, case.ids[0]).sha256 = secrets.token_hex(32)
        elif variant == "status":
            db.get(Backup, case.ids[0]).estado = "CORRUPTO"
        elif variant == "expired":
            db.scalar(select(Challenge)).expires_at = crud.restore_now(db)
        elif variant == "target":
            case.config.restore_recovery_expected_database = "changed"
        elif variant == "disabled":
            case.config.restore_recovery_enabled = False
        elif variant == "audit":
            case.config.audit_enabled = False
        else:
            change_request(case, args, variant)
    with pytest.raises(AdmissionError, match=code):
        case.admit(**args)
    assert_empty(case)
    if variant == "role":
        with case.db() as db:
            denied = db.scalars(select(Log).where(Log.resultado == "RECHAZADO")).one()
            assert denied.error_codigo == "ADMIN_REQUIRED"


def test_R32_real_integrity_error_leaves_challenge_reusable(case, monkeypatch):
    args = case.issue()
    insert = crud.insert_pending_restore

    def invalid(db, **values):
        # Violación real de ck_operaciones_respaldo_actor_source.
        return insert(db, **dict(values, actor_source="INVALID"))

    with monkeypatch.context() as patch:
        patch.setattr(crud, "insert_pending_restore", invalid)
        with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
            case.admit(**args)
    assert_empty(case)
    assert case.admit(**args).created


@pytest.mark.parametrize("stage", ["consumed", "inserted", "audited"])
def test_R32_R52_R87_failures(case, stage, monkeypatch, caplog):
    args = case.issue()
    marker = secrets.token_hex(24)

    def fail(*a, **kw):
        raise RuntimeError(marker)

    if stage == "consumed":
        monkeypatch.setattr(crud, "insert_pending_restore", fail)
    elif stage == "inserted":
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fail)
    else:
        event.listen(case.db.class_, "before_commit", fail, once=True)
    with pytest.raises(AdmissionError) as caught:
        case.admit(**args)
    assert marker not in str(caught.value) and marker not in caplog.text
    assert_empty(case)
    with case.db() as db:
        assert marker not in str([vars(x) for x in db.scalars(select(Log))])


@pytest.mark.parametrize("confirmed", [True, False])
def test_R72_R73_unknown_commit(case, confirmed, monkeypatch):
    # B2-001-14: fallo simulado de commit, aislamiento observado en ambas conexiones lógicas.
    args = case.issue()
    levels = []

    original = crud.lock_restore_transaction

    def inspect_lock(db, **kwargs):
        original(db, **kwargs)
        levels.append(db.scalar(text("SHOW transaction_isolation")))

    def disconnect(*_):
        raise ConnectionError()

    event.listen(case.db.class_, "after_commit" if confirmed else "before_commit", disconnect, once=True)
    with monkeypatch.context() as patch:
        patch.setattr(crud, "lock_restore_transaction", inspect_lock)
        if confirmed:
            recovered = case.admit(**args)
        else:
            with pytest.raises(AdmissionError, match="ADMISSION_NOT_COMMITTED"):
                case.admit(**args)
    assert levels == ["read committed", "read committed"]
    if confirmed:
        assert not recovered.created
        assert case.admit(**args).operation_id == recovered.operation_id
    else:
        assert_empty(case)
        assert case.admit(**args).created


@pytest.mark.parametrize("state,doc", [
    ("EXITOSA", {"requiere_revision": True}), ("FALLIDA_SIN_CAMBIOS", {"requiere_revision": True}),
    ("INTERRUMPIDA", {}), ("FALLIDA_CRITICA", {"requiere_revision": "false"}),
    ("INTERRUMPIDA", None), ("EXITOSA", {"requiere_revision": "false"}),
])
def test_R34_R89_review_blocks(case, state, doc):
    args = case.issue()
    with case.db.begin() as db:
        db.add(Op(tipo="RESTAURACION", estado=state, actor_source="SYSTEM", resultado_json=doc))
    with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
        case.admit(**args)
    assert_empty_challenge(case)


def assert_empty_challenge(case):
    with case.db() as db:
        assert not db.scalar(select(Challenge).where(Challenge.consumed_at.is_not(None)))


def parallel(actions):
    gate = Barrier(len(actions), timeout=8)

    def task(action):
        gate.wait()
        try:
            return action()
        except AdmissionError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        jobs = [pool.submit(task, action) for action in actions]
        return [job.result(timeout=20) for job in jobs]


@pytest.mark.parametrize("variant", ["different", "same_challenge", "same_key"])
def test_R11_R27_R29_concurrent_admission(case, variant):
    first = case.issue()
    second = case.issue(2, case.ids[1]) if variant == "different" else dict(first)
    if variant == "same_challenge":
        second["idempotency_key"] = str(uuid4())
    results = parallel([lambda: case.admit(**first), lambda: case.admit(**second)])
    assert sum(getattr(x, "created", False) for x in results) == 1
    if variant == "same_key":
        assert results[0].operation_id == results[1].operation_id
    else:
        assert "RESTORE_BLOCKED" in results
    with case.db.begin() as db:
        op = db.scalars(select(Op)).one()
        closed_operation(db, op)
        assert len(db.scalars(select(Challenge).where(Challenge.consumed_at.is_not(None))).all()) == 1
    if variant == "same_challenge":
        with pytest.raises(AdmissionError, match="CONFIRMATION_INVALID"):
            case.admit(**dict(first, idempotency_key=str(uuid4())))


def test_R05_R80_R81_concurrent_wrong_passwords(case):
    assert sorted(parallel([lambda: case.issue(wrong=True)] * 6)) == (
        ["REAUTHENTICATION_FAILED"] * 5 + ["REAUTHENTICATION_LIMIT"]
    )
    with case.db() as db:
        assert_limit_events(db)
        assert not db.scalar(select(Challenge))
    with pytest.raises(AdmissionError, match="REAUTHENTICATION_LIMIT"):
        case.issue()
    assert case.issue(2)


def test_reauth_failure_releases_transaction_lock(case, monkeypatch):
    with monkeypatch.context() as patch:
        def unavailable(*args):
            raise RuntimeError()
        patch.setattr(crud_bitacora, "create_bitacora_evento", unavailable)
        with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
            case.issue(wrong=True)
    from sqlalchemy import text
    with case.db() as db:
        assert not db.scalar(text(
            "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' "
            "AND classid=42607 AND objid=1 AND objsubid=2 AND granted "
            "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))"
        ))
    assert case.issue()


def test_R80_expired_attempts_do_not_count(case):
    with case.db.begin() as db:
        for _ in range(5):
            db.add(Log(categoria="SEGURIDAD", modulo="RESPALDOS", actor_tipo="USUARIO",
                       usuario_id=1, actor_username_snapshot="user1", actor_nombre_snapshot="A B",
                       actor_rol_snapshot="ADMIN", accion="RESTAURACION_REAUTENTICACION_RECHAZADA",
                       resultado="RECHAZADO", error_codigo="REAUTHENTICATION_FAILED",
                       correlation_id=uuid4(), schema_version=1,
                       ocurrido_at=crud.restore_now(db) - timedelta(minutes=16)))
    assert case.issue()


def held(db, pid, actor=None):
    return db.scalar(text("""
        SELECT EXISTS(SELECT FROM pg_locks
            WHERE locktype='advisory' AND granted AND pid=:pid
              AND classid=:namespace AND objid=:key AND objsubid=2
              AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))
    """), {"pid": pid, "namespace": 42606 if actor is None else 42607,
           "key": 2 if actor is None else actor})


def run_contenders(case, monkeypatch, first_action, second_action, *, actor=None):
    """La primera sección crítica solo continúa tras demostrar la espera física."""

    first_locked, second_waiting = Event(), Event()
    original = crud.lock_restore_transaction
    pids = []

    def observe(db, *, reauth_user_id=None):
        assert reauth_user_id == actor
        pid = db.scalar(text("SELECT pg_backend_pid()"))
        assert db.scalar(text("SHOW transaction_isolation")) == "read committed"
        pids.append(pid)
        if not first_locked.is_set():
            original(db, reauth_user_id=actor)
            assert held(db, pid, actor)
            first_locked.set()
            assert second_waiting.wait(3)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                if db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pids[1]}):
                    return
            pytest.fail("El segundo cliente no esperó el bloqueo transaccional")
        assert pids[0] != pid
        second_waiting.set()
        original(db, reauth_user_id=actor)
        assert held(db, pid, actor)

    monkeypatch.setattr(crud, "lock_restore_transaction", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(first_action)
        assert first_locked.wait(4)
        second = pool.submit(second_action)
        first.result(timeout=12)
        second.result(timeout=12)
    assert len(set(pids)) == len(pids) == 2
    with case.db() as db:
        assert not any(held(db, pid, actor) for pid in pids)


@pytest.mark.parametrize("closing_first", [True, False])
def test_R66_R67_review_transition_race(case, closing_first, monkeypatch):
    args = case.issue()
    with case.db.begin() as db:
        db.add(Op(tipo="RESTAURACION", estado="RESTAURANDO", actor_source="SYSTEM"))

    observed = []
    blocked = crud.restore_blocked

    def decision(db):
        observed.append(tuple(db.execute(select(Op.estado, Op.resultado_json)).one()))
        return blocked(db)

    monkeypatch.setattr(crud, "restore_blocked", decision)

    def close():
        with case.service._transaction() as db:
            op = db.scalar(select(Op).with_for_update())
            op.estado = "INTERRUMPIDA"
            op.resultado_json = {"requiere_revision": True}

    def admit():
        with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
            case.admit(**args)

    run_contenders(case, monkeypatch, close if closing_first else admit, admit if closing_first else close)
    assert observed == ([("INTERRUMPIDA", {"requiere_revision": True})] if closing_first
                        else [("RESTAURANDO", None)])
    assert_empty_challenge(case)
    with case.db() as db:
        op = db.scalars(select(Op)).one()
        assert op.estado == "INTERRUMPIDA" and op.resultado_json["requiere_revision"] is True



@pytest.mark.parametrize("level", ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"])
def test_B2_001_01_02_17_fresh_transaction(case, level):
    with case.db() as session:
        local_engine = session.get_bind().execution_options(isolation_level=level)
    service = RestoreAdmission(config=case.config, session_factory=sessionmaker(bind=local_engine))
    with service._transaction() as db:
        assert db.scalar(text("SHOW transaction_isolation")) == "read committed"
        assert db.scalar(text("SHOW lock_timeout")) == "5s"
        assert db.scalar(text("SHOW statement_timeout")) == "10s"
        assert held(db, db.scalar(text("SELECT pg_backend_pid()")))


@pytest.mark.parametrize("level", ["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE", "AUTOCOMMIT"])
def test_B2_001_03_04_05_06_existing_connection(case, level):
    with case.db.begin() as db:
        conn = db.connection(execution_options={"isolation_level": level})
        pid = db.scalar(text("SELECT pg_backend_pid()"))
        assert conn.connection.driver_connection.autocommit == (level == "AUTOCOMMIT")
        if level != "AUTOCOMMIT":
            assert db.scalar(text("SHOW transaction_isolation")) == level.lower()
        if level == "READ COMMITTED":
            crud.lock_restore_transaction(db)
            assert held(db, pid)
        else:
            with pytest.raises(crud.RestoreTransactionError):
                crud.lock_restore_transaction(db)
            assert not held(db, pid)


@pytest.mark.parametrize("nested", [None, False, True])
def test_B2_001_22_explicit_root_required(case, nested):
    with case.db() as db:
        if nested is None:
            assert not db.in_transaction()
        elif nested:
            db.begin()
            db.begin_nested()
        else:
            db.scalar(text("SELECT 1"))  # autobegin implícito
        with pytest.raises(crud.RestoreTransactionError):
            crud.lock_restore_transaction(db)
        if nested is None:
            assert not db.in_transaction()
        else:
            assert not held(db, db.scalar(text("SELECT pg_backend_pid()")))


@pytest.mark.parametrize("route", ["issue", "admit"])
@pytest.mark.parametrize("fault", ["incompatible", "unverifiable"])
def test_B2_001_07_12_13_rejected_transaction(case, monkeypatch, route, fault):
    args = case.issue() if route == "admit" else None
    original = crud.lock_restore_transaction
    evidence = []

    def incompatible(db, **kwargs):
        conn = db.connection()
        if fault == "incompatible":
            conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        else:
            # Inyección de fallo solo para la verificación del aislamiento.
            def fail_show(conn, cursor, statement, parameters, context, executemany):
                if statement.startswith("SHOW transaction_isolation"):
                    raise RuntimeError("simulated-driver-detail")

            event.listen(conn, "before_cursor_execute", fail_show)
        pid = db.scalar(text("SELECT pg_backend_pid()"))
        with pytest.raises(crud.RestoreTransactionError) as caught:
            original(db, **kwargs)
        evidence.append((pid, str(caught.value), held(db, pid, kwargs.get("reauth_user_id"))))
        raise caught.value

    monkeypatch.setattr(crud, "lock_restore_transaction", incompatible)
    with pytest.raises(AdmissionError) as caught:
        if args is None:
            case.issue()
        else:
            case.admit(**args)
    assert caught.value.code == "RESTORE_UNAVAILABLE"
    [(pid, reason, locked)] = evidence
    assert reason == "RESTORE_TRANSACTION_ISOLATION_INVALID" and not locked
    assert_empty(case)
    with case.db() as db:
        assert len(db.scalars(select(Challenge)).all()) == int(route == "admit")
        assert len(db.scalars(select(Log)).all()) == int(route == "admit")
        assert not held(db, pid, 1 if route == "issue" else None)


@pytest.mark.parametrize("rollback", [False, True])
def test_B2_001_15_20_physical_lock(case, rollback):
    with case.db.begin() as observer:
        def critical():
            with case.service._transaction() as db:
                pid = db.scalar(text("SELECT pg_backend_pid()"))
                assert pid != observer.scalar(text("SELECT pg_backend_pid()"))
                assert held(observer, pid)
                assert not observer.scalar(text("SELECT pg_try_advisory_xact_lock(42606, 2)"))
                crud.restore_blocked(db)
                assert held(observer, pid)
                if rollback:
                    raise RuntimeError("simulated rollback")

        if rollback:
            with pytest.raises(RuntimeError, match="simulated rollback"):
                critical()
        else:
            critical()
        assert observer.scalar(text("SELECT pg_try_advisory_xact_lock(42606, 2)"))


@pytest.mark.parametrize("change", ["review", "insert", "rollback"])
def test_B2_001_08_09_11_23_visibility(case, monkeypatch, change):
    args = case.issue()
    with case.db.begin() as db:
        if change != "insert":
            closed_operation(db)
        assert not crud.restore_blocked(db)

    def writer():
        try:
            with case.service._transaction() as db:
                # run_contenders ya constató que la otra conexión está esperando.
                if change == "insert":
                    db.add(Op(tipo="RESTAURACION", estado="INTERRUMPIDA", actor_source="SYSTEM",
                              resultado_json={"requiere_revision": True}))
                else:
                    op = db.scalar(select(Op))
                    op.resultado_json = dict(op.resultado_json, requiere_revision=True)
                db.flush()
                assert crud.restore_blocked(db)
                if change == "rollback":
                    raise RuntimeError("simulated rollback")
        except RuntimeError as error:
            assert change == "rollback" and str(error) == "simulated rollback"

    def reader():
        if change == "rollback":
            assert case.admit(**args).created
        else:
            with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
                case.admit(**args)

    run_contenders(case, monkeypatch, writer, reader)
    with case.db() as db:
        pending = db.scalars(select(Op).where(Op.estado == "PENDIENTE")).all()
        assert len(pending) == int(change == "rollback")
        assert (db.scalar(select(Challenge)).consumed_at is not None) == (change == "rollback")


def test_B2_001_19_refresh_identity_map(case):
    key = str(uuid4())
    with case.db.begin() as db:
        closed_operation(db, key=key)
    with case.db.begin() as reader:
        reader.connection(execution_options={"isolation_level": "READ COMMITTED"})
        cached = crud.restore_by_key(reader, key)
        assert cached.resultado_json["requiere_revision"] is False
        assert not crud.restore_blocked(reader)
        with case.service._transaction() as other:
            assert other.scalar(text("SELECT pg_backend_pid()")) != reader.scalar(text("SELECT pg_backend_pid()"))
            op = crud.restore_by_key(other, key)
            op.resultado_json = dict(op.resultado_json, requiere_revision=True)
        assert cached.resultado_json["requiere_revision"] is False
        crud.lock_restore_transaction(reader)
        assert crud.restore_by_key(reader, key) is cached
        assert cached.resultado_json["requiere_revision"] is True
        assert crud.restore_blocked(reader)


def test_B2_001_10_21_reauth_visibility(case, monkeypatch):
    for _ in range(4):
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
            case.issue(wrong=True)

    def fifth():
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
            case.issue(wrong=True)

    def sixth():
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_LIMIT"):
            case.issue()

    run_contenders(case, monkeypatch, fifth, sixth, actor=1)
    with case.db() as db:
        assert_limit_events(db)
        assert not db.scalar(select(Challenge))


@pytest.mark.parametrize("name", [
    "admin", "Admin", "AdMiN", " ADMIN", "ADMIN ", " ADMIN ", "ADMIN_DOCS", "ADMIN_CUSTOM",
    "\tADMIN\t", "\u2003ADMIN\u00a0", "\u0410DMIN",  # A cirílica
])
@pytest.mark.parametrize("stage", ["issue", "admit", "replay"])
def test_B2_002_literal_roles_02_to_10_13_to_19(case, name, stage):
    args = case.issue() if stage != "issue" else None
    admitted = case.admit(**args) if stage == "replay" else None
    with case.db.begin() as db:
        db.get(Rol, 1).nombre = name
    with case.db() as db:
        assert db.get(Rol, 1).nombre == name
    with pytest.raises(AdmissionError) as error:
        if args is None:
            case.issue()
        else:
            case.admit(**args)
    assert error.value.args == ("ADMIN_REQUIRED",)
    with case.db() as db:
        events = db.scalars(select(Log).where(Log.resultado == "RECHAZADO")).all()
        assert len(events) == 1 and events[0].error_codigo == "ADMIN_REQUIRED"
        assert len(db.scalars(select(Challenge)).all()) == int(args is not None)
        assert len(db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()) == int(bool(admitted))
        if admitted:
            assert db.scalars(select(Op)).one().id_operacion == admitted.operation_id
            assert db.scalars(select(Challenge)).one().consumed_at is not None
    if not admitted:
        assert_empty(case)


def test_B2_002_01_11_12_20_canonical_and_distinct_roles(case):
    with case.db.begin() as db:
        db.add(Rol(id_rol=2, nombre="admin"))
        db.flush()
        db.get(Usuario, 2).id_rol = 2
    with case.db() as db:
        assert list(db.scalars(select(Rol.nombre).order_by(Rol.id_rol))) == ["ADMIN", "admin"]
    with pytest.raises(AdmissionError, match="ADMIN_REQUIRED"):
        case.issue(2)
    args = case.issue()
    assert case.admit(**args).created
    with case.db.begin() as db:
        db.get(Usuario, 1).activo = False
    with pytest.raises(AdmissionError, match="ADMIN_REQUIRED"):
        case.issue()
    with case.db() as db:
        assert db.scalars(select(Op)).one().actor_original_id == "1"
        assert db.scalars(select(Challenge)).one().actor_original_id == "1"


def test_B2_003_10_11_12_replay_disabled(case):
    args = case.issue()
    result = case.admit(**args)
    case.config.restore_recovery_enabled = False
    replay = case.admit(**dict(args, request_id=uuid4()))
    assert replay.operation_id == result.operation_id and not replay.created
    with pytest.raises(AdmissionError, match="IDEMPOTENCY_CONFLICT"):
        case.admit(**dict(args, credential=case.credential(1)))
    with case.db() as db:
        assert len(db.scalars(select(Op)).all()) == 1
        assert len(db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()) == 1


def interrupt_admission(case, monkeypatch, *, committed, between=None, audit_commit=None):
    """Inyectar una excepción alrededor del commit real, sin simular el transporte."""
    sessions, pids, snapshots = [], [], []

    def observe(session, transaction, connection):
        pids.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

    def snapshot(session):
        op = session.scalars(select(Op)).one()
        snapshots.append((op.id_operacion, op.correlation_id, dict(op.resultado_json)))

    def disconnect(*_):
        raise ConnectionError("simulated-commit-interruption")

    def factory():
        number = len(sessions)
        if number == 1 and between:
            # La sesión inicial ya salió de su contexto. Una transacción independiente
            # confirma el cambio antes de entregar la sesión de reconciliación.
            between()
        session = case.db()
        sessions.append(session)
        event.listen(session, "after_begin", observe)
        if number == 0:
            event.listen(session, "before_commit", snapshot)
            event.listen(session, "after_commit" if committed else "before_commit", disconnect)
        elif number == 1 and audit_commit:
            event.listen(session, audit_commit, disconnect)
        return session

    monkeypatch.setattr(case.service, "sessions", factory)
    return sessions, pids, snapshots


def assert_reconciliation(case, args, trace, outcome, *, committed, denial=None, conflict=False):
    sessions, pids, snapshots = trace
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert all(not s.in_transaction() for s in sessions)
    assert len(pids) == 2 and pids[0] != pids[1]
    [(op_id, correlation, original)] = snapshots
    with case.db() as db:
        assert not any(held(db, pid) for pid in pids)
        ops = db.scalars(select(Op)).all()
        assert len(ops) == int(committed or conflict)
        challenge = db.scalars(select(Challenge)).one()
        assert (challenge.consumed_at is not None) == committed
        if committed:
            op = ops[0]
            assert op.id_operacion == op_id and op.estado == "PENDIENTE"
            assert op.idempotency_key == args["idempotency_key"]
            assert op.correlation_id == correlation and op.resultado_json == original
            assert op.actor_role_snapshot == "ADMIN" and op.actor_original_id == "1"
        if conflict:
            assert ops[0].actor_original_id == "2" and ops[0].correlation_id != correlation
        logs = db.scalars(select(Log)).all()
        admissions = [x for x in logs if x.accion == "RESTAURACION_ADMITIDA"]
        reconciled = [x for x in logs if x.accion == restore_audit.RECONCILIATION]
        rejected = [x for x in logs if x.accion == restore_audit.ACCESS_DENIED]
        assert len(logs) == 1 + int(committed) + int(outcome is not None) + int(denial is not None)
        assert len(admissions) == int(committed)
        assert len(reconciled) == int(outcome is not None)
        assert len(rejected) == int(denial is not None)
        if committed:
            assert admissions[0].resultado == "EXITOSO"
            assert admissions[0].entidad_id == str(op_id)
            assert str(admissions[0].id_evento) == original["id_evento_admision"]
        if outcome:
            assert reconciled[0].actor_tipo == "SISTEMA"
            assert reconciled[0].datos_evento == {"resultado_interno": outcome}
            assert reconciled[0].resultado == ("EXITOSO" if outcome == "CONFIRMADO" else "FALLIDO")
        if denial:
            assert rejected[0].resultado == "RECHAZADO" and rejected[0].error_codigo == denial
            assert rejected[0].actor_rol_snapshot == "ADMIN" and rejected[0].usuario_id == 1
        for entry in admissions + reconciled + rejected:
            assert entry.correlation_id == correlation
            public = str(vars(entry))
            for sensitive in (args["credential"].get_secret_value(),
                              args["request"].challenge_token.get_secret_value(),
                              args["request"].confirmation_phrase, args["idempotency_key"],
                              case.config.secret_key, original["huella_solicitud"],
                              case.config.restore_recovery_database_url.get_secret_value()):
                assert sensitive not in public


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("change,denial", [
    ("none", None), ("expired", "AUTH_REQUIRED"), ("inactive", "ADMIN_REQUIRED"),
    ("role", "ADMIN_REQUIRED"), ("variant", "ADMIN_REQUIRED"),
])
def test_B2_003_01_to_07_14_19_20_25_26_27_28_29(case, monkeypatch, committed, change, denial):
    args = case.issue()

    def between():
        if change == "expired":
            from jose.exceptions import ExpiredSignatureError

            def expired(*a, **kw):
                raise ExpiredSignatureError("simulated-expiration")
            monkeypatch.setattr(jwt, "decode", expired)
        elif change != "none":
            def update_authorization():
                with case.db.begin() as db:
                    db.execute(text("SET LOCAL lock_timeout = '3s'"))
                    if change == "inactive":
                        db.get(Usuario, 1).activo = False
                    else:
                        db.get(Rol, 1).nombre = "admin" if change == "variant" else "OPERADOR"

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(update_authorization).result(timeout=5)

    trace = interrupt_admission(case, monkeypatch, committed=committed, between=between)
    if committed and not denial:
        result = case.admit(**args)
        assert not result.created and result.operation_id == trace[2][0][0]
    else:
        with pytest.raises(AdmissionError) as error:
            case.admit(**args)
        expected = denial or "ADMISSION_NOT_COMMITTED"
        assert error.value.args == (expected,) and vars(error.value) == {"code": expected}
    assert_reconciliation(case, args, trace, "CONFIRMADO" if committed else "NO_CONFIRMADO",
                          committed=committed, denial=denial)


@pytest.mark.parametrize("denied", [False, True])
def test_B2_003_21_27_incompatible_association(case, monkeypatch, denied):
    args = case.issue()

    def between():
        with case.db.begin() as db:
            db.add(Op(tipo="RESTAURACION", estado="PENDIENTE", actor_source="USER",
                      actor_original_id="2", id_respaldo=case.ids[1], idempotency_key=args["idempotency_key"]))
            if denied:
                db.get(Usuario, 1).activo = False

    trace = interrupt_admission(case, monkeypatch, committed=False, between=between)
    with pytest.raises(AdmissionError) as error:
        case.admit(**args)
    expected = "ADMIN_REQUIRED" if denied else "IDEMPOTENCY_CONFLICT"
    assert error.value.args == (expected,) and vars(error.value) == {"code": expected}
    assert_reconciliation(case, args, trace, "CONFLICTO", committed=False, conflict=True,
                          denial=expected if denied else None)


@pytest.mark.parametrize("fault", ["open", "lookup"])
def test_B2_003_08_09_lookup_unavailable(case, monkeypatch, fault):
    args = case.issue()
    trace = interrupt_admission(case, monkeypatch, committed=True)
    original_factory = case.service.sessions
    original_lookup = crud.restore_by_key
    failures = []

    def inject():
        failures.append(True)
        raise ConnectionError("simulated-reconciliation-failure")

    def factory():
        if fault == "open" and len(trace[0]) == 1 and not failures:
            inject()
        return original_factory()

    def lookup(db, key):
        if fault == "lookup" and len(trace[0]) == 2:
            inject()
        return original_lookup(db, key)

    monkeypatch.setattr(case.service, "sessions", factory)
    monkeypatch.setattr(crud, "restore_by_key", lookup)
    with pytest.raises(AdmissionError, match="ADMISSION_OUTCOME_UNKNOWN"):
        case.admit(**args)
    assert failures == [True]
    assert len(trace[0]) == (2 if fault == "open" else 3)
    assert all(not db.in_transaction() for db in trace[0])
    with case.db() as db:
        assert not any(held(db, pid) for pid in trace[1])
        assert db.scalars(select(Op)).one().resultado_json == trace[2][0][2]
        assert db.scalars(select(Challenge)).one().consumed_at
        assert db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one().resultado == "EXITOSO"
        evidence = db.scalars(select(Log).where(Log.accion == restore_audit.RECONCILIATION)).one()
        assert evidence.datos_evento["resultado_interno"] == "DESCONOCIDO"
        assert evidence.correlation_id == trace[2][0][1]


@pytest.mark.parametrize("failure", ["reconciliation", "denial", "before_commit", "after_commit"])
def test_B2_003_22_23_24_audit_failure(case, monkeypatch, caplog, failure):
    args = case.issue()
    injected = []
    original_create = crud_bitacora.create_bitacora_evento

    def between():
        if failure == "denial":
            with case.db.begin() as db:
                db.get(Usuario, 1).activo = False

    def create(db, entry):
        if ((failure == "denial" and entry.accion == restore_audit.ACCESS_DENIED)
                or (failure == "reconciliation" and entry.accion == restore_audit.RECONCILIATION)):
            injected.append(entry.accion)
            raise RuntimeError("simulated-private-audit-detail")
        return original_create(db, entry)

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", create)
    trace = interrupt_admission(case, monkeypatch, committed=True, between=between,
                                audit_commit=failure if failure.endswith("_commit") else None)
    with pytest.raises(AdmissionError) as error:
        case.admit(**args)
    assert error.value.args == (("ADMIN_REQUIRED" if failure == "denial" else "ADMISSION_OUTCOME_UNKNOWN"),)
    assert len(injected) == int(failure in ("reconciliation", "denial"))
    assert "simulated-private-audit-detail" not in caplog.text
    assert "AUDIT_UNCONFIRMED" in caplog.text
    outcome = "CONFIRMADO" if failure in ("denial", "after_commit") else None
    assert_reconciliation(case, args, trace, outcome, committed=True)


def test_B2_003_13_concurrent_replay_after_commit(case, monkeypatch):
    args = case.issue()
    replay = RestoreAdmission(config=case.config, session_factory=case.db)
    committed = Event()
    original_lock = crud.lock_restore_transaction
    ready = Event()
    waiter = []

    def before_reconciliation():
        committed.set()

    trace = interrupt_admission(case, monkeypatch, committed=True, between=before_reconciliation)

    def lock(db, **kwargs):
        if not committed.is_set():
            return original_lock(db, **kwargs)
        if db in trace[0]:
            original_lock(db, **kwargs)
            ready.set()
            deadline = monotonic() + 3
            while monotonic() < deadline:
                if waiter and db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                        {"pid": waiter[0]}):
                    return
            pytest.fail("La repetición no esperó a la reconciliación")
        waiter.append(db.scalar(text("SELECT pg_backend_pid()")))
        original_lock(db, **kwargs)

    monkeypatch.setattr(crud, "lock_restore_transaction", lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(case.admit, **args)
        assert ready.wait(5)
        second = pool.submit(replay.admit, **dict(args, request_id=uuid4()))
        recovered = first.result(timeout=12)
        assert recovered == second.result(timeout=12) and not recovered.created
    assert_reconciliation(case, args, trace, "CONFIRMADO", committed=True)


def test_B2_005_concurrent_actor(case):
    outcomes = parallel([lambda: case.issue(wrong=True)] * 6 + [lambda: case.issue(2)])
    assert outcomes.count("REAUTHENTICATION_FAILED") == 5
    assert outcomes.count("REAUTHENTICATION_LIMIT") == 1
    with case.db() as db:
        assert_limit_events(db)
        assert db.scalars(select(Challenge.actor_original_id)).one() == "2"


@pytest.mark.parametrize("stage", ["issue", "admit"])
def test_B2_007_disabled_or_invalid_input(case, stage):
    if stage == "issue":
        case.config.restore_recovery_enabled = False
        with pytest.raises(AdmissionError, match="RESTORE_DISABLED"):
            case.issue()
    else:
        args = case.issue()
        with pytest.raises(AdmissionError, match="INVALID_IDEMPOTENCY_KEY"):
            case.admit(**dict(args, idempotency_key="invalid"))
    assert_empty(case)
    with case.db() as db:
        entry = db.scalars(select(Log)).one()
        assert entry.usuario_id == 1
        if stage == "issue":
            assert entry.error_codigo == "RESTORE_DISABLED" and entry.resultado == "RECHAZADO"
            assert entry.categoria == "FUNCIONAL" and not db.scalar(select(Challenge))
        else:
            assert entry.accion == "RESTAURACION_DESAFIO_EMITIDO"


@pytest.mark.parametrize("variant", ["expired", "actor", "backup", "rollback"])
def test_B2_014_rejected_flow(case, monkeypatch, variant):
    args = case.issue()
    with case.db.begin() as db:
        challenge = db.scalars(select(Challenge)).one()
        flow = challenge.id_confirmacion
        if variant == "expired":
            challenge.expires_at = crud.restore_now(db)
        elif variant != "rollback":
            change_request(case, args, variant)
    with monkeypatch.context() as patch:
        if variant == "rollback":
            def fail(*args, **kwargs):
                raise RuntimeError("rollback")
            patch.setattr(restore_audit, "admission_event", fail)
        code = {"expired": "CONFIRMATION_EXPIRED", "rollback": "RESTORE_UNAVAILABLE"}.get(
            variant, "CONFIRMATION_INVALID")
        with pytest.raises(AdmissionError, match=code):
            case.admit(**args)
    assert_empty(case)
    with case.db() as db:
        logs = db.scalars(select(Log)).all()
        assert len(logs) == 2
        [issued] = [e for e in logs if e.resultado == "EXITOSO"]
        [rejection] = [e for e in logs if e.error_codigo == code]
        assert issued.correlation_id == flow and issued.datos_evento == {"id_confirmacion": str(flow)}
        assert (rejection.correlation_id == flow) == (variant in ("expired", "rollback"))
        assert rejection.usuario_id == args["actor_id"]
    if variant == "rollback":
        assert case.admit(**dict(args, request_id=uuid4())).created
        with case.db() as db:
            assert db.scalars(select(Op.correlation_id)).one() == flow


@pytest.mark.parametrize("model", [Op, Challenge, Log, Backup, Usuario, Rol])
@pytest.mark.parametrize("route", ["issue", "admit"])
def test_B2_006_multibind(case, model, route):
    args = case.issue() if route == "admit" else None
    engine = case.db.kw["bind"]
    other = engine.execution_options(logging_token="alternate")
    assert engine is not other and engine.url == other.url
    factory = sessionmaker(bind=engine, binds={model: other}, autoflush=False)
    service = RestoreAdmission(config=case.config, session_factory=factory)
    writes = []

    def observe(conn, cursor, statement, params, context, many):
        if context.isinsert or context.isupdate or context.isdelete:
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
            if args:
                service.admit(**args)
            else:
                service.issue(actor_id=1, credential=case.credential(1), request_id=uuid4(),
                              backup_id=case.ids[0], request=SolicitudDesafioRestauracion(password=case.password))
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert writes == []
    assert_empty(case)
    with case.db() as db:
        assert len(db.scalars(select(Challenge)).all()) == int(bool(args))
        assert len(db.scalars(select(Log)).all()) == int(bool(args))


@pytest.mark.parametrize("rollback", [False, True])
def test_B2_006_single_transaction(case, rollback):
    args = case.issue()
    seen = {}
    independent = []
    engine = case.db.kw["bind"]

    def observe(conn, cursor, statement, params, context, many):
        if context.isinsert or context.isupdate:
            table = context.compiled.statement.table.name
            physical = tuple(conn.exec_driver_sql("SELECT pg_backend_pid(), txid_current()").one())
            if table == Log.__tablename__ and table in seen:
                independent.append(physical)
                return
            seen.setdefault(table, physical)
            assert seen[table] == physical
            if rollback and table == Log.__tablename__:
                raise RuntimeError("audit unavailable")

    event.listen(engine, "before_cursor_execute", observe)
    try:
        if rollback:
            with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
                case.admit(**args)
        else:
            assert case.admit(**args).created
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert set(seen) == {Log.__tablename__, Op.__tablename__, Challenge.__tablename__}
    assert len(set(seen.values())) == 1
    if rollback:
        assert len(independent) == 1 and independent[0][1] != seen[Log.__tablename__][1]
        assert_empty(case)
        with case.db() as db:
            assert db.scalars(select(Log).where(Log.resultado == "FALLIDO")).one().error_codigo == "RESTORE_UNAVAILABLE"
    else:
        assert not independent
        with case.db() as db:
            op = db.scalars(select(Op)).one()
            assert db.scalars(select(Challenge)).one().consumed_at
            entry = db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).one()
            assert entry.entidad_id == str(op.id_operacion)


@pytest.mark.parametrize("scenario,code,category", [
    ("invalid", "AUTH_REQUIRED", "SEGURIDAD"), ("inactive", "ADMIN_REQUIRED", "SEGURIDAD"),
    ("role", "ADMIN_REQUIRED", "SEGURIDAD"), ("expired", "CONFIRMATION_EXPIRED", "SEGURIDAD"),
    *[(v, "CONFIRMATION_INVALID", "SEGURIDAD") for v in
      ("missing", "consumed", "actor", "backup", "phrase", "credential", "password")],
    ("disabled", "RESTORE_DISABLED", "FUNCIONAL"), ("absent", "BACKUP_NOT_FOUND", "FUNCIONAL"),
    ("unavailable", "BACKUP_NOT_AVAILABLE", "FUNCIONAL"), ("active", "RESTORE_BLOCKED", "FUNCIONAL"),
    ("review", "RESTORE_BLOCKED", "FUNCIONAL"), ("conflict", "IDEMPOTENCY_CONFLICT", "FUNCIONAL"),
    ("technical", "RESTORE_UNAVAILABLE", "FUNCIONAL"),
])
def test_B2_007_rejection(case, monkeypatch, scenario, code, category):
    args = case.issue()
    if scenario == "conflict":
        case.admit(**args)
        args["request_id"] = uuid4()
        change_request(case, args, "phrase")
    with case.db.begin() as db:
        challenge = db.scalar(select(Challenge))
        if scenario == "invalid":
            args["credential"] = SecretStr("invalid-jwt-marker")
        elif scenario == "inactive":
            db.get(Usuario, 1).activo = False
        elif scenario == "role":
            db.get(Rol, 1).nombre = "Admin"
        elif scenario == "expired":
            challenge.expires_at = crud.restore_now(db)
        elif scenario == "consumed":
            challenge.consumed_at = crud.restore_now(db)
        elif scenario == "password":
            db.get(Usuario, 1).password_hash = secrets.token_hex(32)
        elif scenario in ("missing", "actor", "backup", "phrase", "credential"):
            change_request(case, args, scenario)
        elif scenario == "disabled":
            case.config.restore_recovery_enabled = False
        elif scenario == "absent":
            args["backup_id"] = uuid4()
        elif scenario == "unavailable":
            db.get(Backup, args["backup_id"]).estado = "CORRUPTO"
        elif scenario in ("active", "review"):
            db.add(Op(tipo="RESTAURACION", estado="PENDIENTE" if scenario == "active" else "INTERRUMPIDA",
                      actor_source="SYSTEM", resultado_json={"requiere_revision": True}))
        elif scenario == "technical":
            def fail(*a, **kw):
                raise RuntimeError("private-marker")
            monkeypatch.setattr(crud, "insert_pending_restore", fail)
        consumed = challenge.consumed_at
        flow = challenge.id_confirmacion
        secrets_to_check = (case.password, db.get(Usuario, 1).password_hash, challenge.token_hash,
                            challenge.confirmation_phrase_hash, args["credential"].get_secret_value(),
                            args["request"].challenge_token.get_secret_value(), "private-marker",
                            "RESTAURAR EN ENTORNO AISLADO", args["idempotency_key"])
    with pytest.raises(AdmissionError) as caught:
        case.admit(**args)
    assert vars(caught.value) == {"code": code}
    with case.db() as db:
        logs = db.scalars(select(Log)).all()
        assert len(logs) == 2 + int(scenario == "conflict")
        [entry] = [e for e in logs if e.request_id == args["request_id"]]
        assert entry.categoria == category and entry.error_codigo == code
        assert entry.resultado == ("FALLIDO" if scenario == "technical" else "RECHAZADO")
        assert entry.usuario_id == (None if scenario == "invalid" else args["actor_id"])
        if scenario in ("expired", "phrase", "consumed", "technical"):
            assert entry.correlation_id == flow
        else:
            assert entry.correlation_id != flow
        assert all(value not in str([vars(e) for e in logs]) for value in secrets_to_check)
        assert db.scalars(select(Challenge)).one().consumed_at == consumed
        assert len(db.scalars(select(Op)).all()) == int(scenario in ("active", "review", "conflict"))


@pytest.mark.parametrize("scenario", ["security", "functional", "technical"])
@pytest.mark.parametrize("stage", ["flush", "after_commit"])
def test_B2_007_unconfirmed(case, monkeypatch, caplog, scenario, stage):
    args = case.issue()
    if scenario == "security":
        change_request(case, args, "phrase")
    elif scenario == "functional":
        case.config.restore_recovery_enabled = False
    else:
        def fail_insert(*a, **kw):
            raise RuntimeError("private-marker")
        monkeypatch.setattr(crud, "insert_pending_restore", fail_insert)
    attempted = []

    def fail(*args):
        attempted.append(1)
        raise RuntimeError("private-marker")

    if stage == "flush":
        monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fail)
    else:
        event.listen(case.db.class_, "after_commit", fail, once=True)
    with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
        case.admit(**args)
    assert attempted == [1] and "AUDIT_UNCONFIRMED" in caplog.text and "private-marker" not in caplog.text
    assert_empty(case)
    with case.db() as db:
        assert len(db.scalars(select(Log)).all()) == 1 + int(stage == "after_commit")


@pytest.mark.parametrize("actor", [1, 2])
def test_B2_014_two_challenges(case, actor):
    first = case.issue()
    with case.db() as db:
        original = db.scalars(select(Log)).one()
        before = (original.id_evento, original.correlation_id, original.datos_evento, original.ocurrido_at)
    second = case.issue(actor)
    result = case.admit(**second)
    replay = case.admit(**dict(second, request_id=uuid4()))
    assert result.created and not replay.created and result.operation_id == replay.operation_id
    with case.db() as db:
        op = db.scalars(select(Op)).one()
        events = db.scalars(select(Log)).all()
        assert len(events) == 3
        old = db.get(Log, before[0])
        assert before == (old.id_evento, old.correlation_id, old.datos_evento, old.ocurrido_at)
        assert old.usuario_id == 1 and old.correlation_id != op.correlation_id
        assert db.get(Challenge, old.correlation_id).consumed_at is None
        assert db.get(Challenge, op.correlation_id).consumed_at is not None
        assert op.resultado_json["id_confirmacion"] == str(op.correlation_id)
        linked = [e for e in events if e.correlation_id == op.correlation_id]
        assert {e.accion for e in linked} == {"RESTAURACION_ADMITIDA", "RESTAURACION_DESAFIO_EMITIDO"}
        assert len({e.request_id for e in linked}) == 2 and all(e.usuario_id == actor for e in linked)
        assert all(e.datos_evento["id_confirmacion"] == str(e.correlation_id) for e in events)
        for args in (first, second):
            for secret in (args["credential"].get_secret_value(), args["request"].challenge_token.get_secret_value(),
                           args["request"].confirmation_phrase, *[v for k, v in op.resultado_json.items()
                                                                  if k.startswith("huella_")]):
                assert secret not in str([vars(e) for e in events])


@pytest.mark.parametrize("committed", [True, False])
def test_B2_014_B2_006_reconciliation(case, monkeypatch, committed):
    args = case.issue()
    trace = interrupt_admission(case, monkeypatch, committed=committed)
    if committed:
        assert not case.admit(**args).created
    else:
        with pytest.raises(AdmissionError, match="ADMISSION_NOT_COMMITTED"):
            case.admit(**args)
    assert_reconciliation(case, args, trace, "CONFIRMADO" if committed else "NO_CONFIRMADO", committed=committed)
    with case.db() as db:
        challenge = db.scalars(select(Challenge)).one()
        assert {e.correlation_id for e in db.scalars(select(Log))} == {challenge.id_confirmacion}


@pytest.mark.parametrize("kind", ["RESTAURACION", "RECUPERACION"])
@pytest.mark.parametrize("variant", [
    "sql_null", "json_null", "empty", "minimal", "array", "missing", "version", "string_version",
    "bool_version", "float_version", "string", "number", "unknown", "wrong_success", "wrong_failure",
    "phase", "missing_ref", "invalid_ref", "duplicate_ref", "orphan", "flow", "missing_end",
    "backwards", "cleanup", "review", "reason", "INDETERMINADA", "APLICADA_NO_VERIFICADA",
    "CANCELADA", "FALLIDA_RECUPERADA", "FALLIDA", "origin", "error", "summary", "retry", "extra",
    "safe", "reverted", "wrong_backup", "wrong_event", "wrong_confirmation", "wrong_code",
])
def test_B2_013_documents(case, kind, variant):
    args = case.issue()
    with case.db.begin() as db:
        op = closed_operation(db, kind=kind, reverted=variant in ("wrong_failure", "reverted"))
        doc = dict(op.resultado_json)
        edits = {
            "version": ("version", 2), "string_version": ("version", "1"),
            "bool_version": ("version", True), "float_version": ("version", 1.0),
            "string": ("requiere_revision", "false"), "number": ("requiere_revision", 0),
            "unknown": ("resultado_ejecutor", "OTRO"), "wrong_success": ("resultado_ejecutor", "REVERTIDA"),
            "wrong_failure": ("resultado_ejecutor", "VERIFICADA"), "phase": ("fase_coordinador", "ADMITIDA"),
            "missing_ref": ("id_evento_inicio", None), "invalid_ref": ("id_evento_admision", "bad"),
            "duplicate_ref": ("id_evento_resultado", doc["id_evento_inicio"]),
            "orphan": ("id_evento_inicio", str(uuid4())), "flow": ("correlation_id", str(uuid4())),
            "wrong_event": ("id_evento_inicio", doc["id_evento_admision"]),
            "wrong_confirmation": ("id_confirmacion", str(uuid4())),
            "cleanup": ("cleanup_codes", ["CLEANUP_FAILED"]), "review": ("requiere_revision", True),
            "reason": ("motivo_revision", "PENDIENTE"), "origin": ("origen_resultado", None),
            "error": ("error_codigo", "ERROR"), "retry": ("reintento_automatico", 0), "extra": ("otro", 1),
        }
        if variant in edits:
            field, value = edits[variant]
            if variant == "wrong_event":
                doc["id_evento_admision"] = doc["id_evento_inicio"]
            doc[field] = value
        elif variant == "wrong_backup":
            op.id_respaldo = next(i for i in case.ids if i != op.id_respaldo)
        elif variant == "wrong_code":
            op.error_codigo = doc["error_codigo"] = "PG_RESTORE_FAILED"
        elif variant == "missing":
            del doc["cleanup_codes"]
        elif variant in ("INDETERMINADA", "APLICADA_NO_VERIFICADA"):
            doc["resultado_ejecutor"] = variant
        elif variant in ("CANCELADA", "FALLIDA_RECUPERADA", "FALLIDA"):
            op.estado = variant
        elif variant == "missing_end":
            op.completed_at = None
        elif variant == "backwards":
            op.completed_at = op.started_at - timedelta(seconds=1)
        elif variant == "summary":
            op.resultado_restauracion = None
        # UPDATE explícito: la igualdad de Python confunde 0 con False y 1 con True.
        raw = {"sql_null": null(), "json_null": JSON.NULL, "empty": {}, "minimal": {"requiere_revision": False},
               "array": []}.get(variant, doc)
        db.flush()
        db.execute(update(Op).where(Op.id_operacion == op.id_operacion)
                   .values(resultado_json=raw).execution_options(synchronize_session=False))
    safe = variant in ("safe", "reverted")
    if safe:
        assert case.admit(**args).created
    else:
        with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
            case.admit(**args)
    with case.db() as db:
        assert (db.scalars(select(Challenge)).one().consumed_at is not None) == safe
        assert len(db.scalars(select(Op)).all()) == 1 + int(safe)
        assert len(db.scalars(select(Log).where(Log.accion == "RESTAURACION_ADMITIDA")).all()) == 1 + int(safe)


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("kind", ["RESTAURACION", "RECUPERACION"])
def test_B2_013_transition(case, monkeypatch, review, kind):
    args = case.issue()
    with case.db.begin() as db:
        if review:
            closed_operation(db, kind=kind)
        else:
            db.add(Op(tipo=kind, estado="RESTAURANDO", actor_source="SYSTEM"))

    def writer():
        with case.service._transaction() as db:
            op = db.scalar(select(Op).with_for_update())
            if review:
                op.resultado_json = dict(op.resultado_json, requiere_revision=True, motivo_revision="REVISION")
            else:
                closed_operation(db, op)

    def reader():
        if review:
            with pytest.raises(AdmissionError, match="RESTORE_BLOCKED"):
                case.admit(**args)
        else:
            assert case.admit(**args).created

    run_contenders(case, monkeypatch, writer, reader)
    with case.db() as db:
        assert (db.scalars(select(Challenge)).one().consumed_at is None) == review
        assert len(db.scalars(select(Op)).all()) == (1 if review else 2)


def assert_limit_events(db):
    events = db.scalars(select(Log).where(Log.resultado == "RECHAZADO")).all()
    assert len(events) == 6
    assert sum(e.accion == restore_audit.FAILED_REAUTH for e in events) == 5
    assert sum(e.error_codigo == "REAUTHENTICATION_LIMIT" for e in events) == 1
    assert all(e.usuario_id == 1 and e.categoria == "SEGURIDAD" for e in events)


@pytest.mark.parametrize("offset,count", [(-1, 1), (0, 0), (1, 0)])
def test_B2_005_boundary(case, offset, count):
    with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
        case.issue(wrong=True)
    with case.service._transaction(reauth_user_id=1) as db:
        stamp = db.scalars(select(Log.ocurrido_at)).one()
        at = stamp + timedelta(minutes=15, microseconds=offset)
        assert crud.restore_failed_attempts(db, 1, restore_audit.FAILED_REAUTH, at) == count


def test_B2_005_wait(case, monkeypatch):
    stamps = []
    original = crud.restore_failed_attempts

    def observe(db, actor, action, at):
        stamps.append((db.scalar(text("SELECT transaction_timestamp()")), at))
        return original(db, actor, action, at)

    def holder():
        with case.service._transaction(reauth_user_id=1) as db:
            stamps.append(crud.restore_now(db))

    def denied():
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
            case.issue(wrong=True)

    monkeypatch.setattr(crud, "restore_failed_attempts", observe)
    run_contenders(case, monkeypatch, holder, denied, actor=1)
    released_after, (started, evaluated) = stamps
    with case.db() as db:
        assert started < released_after <= evaluated == db.scalars(select(Log.ocurrido_at)).one()


def test_B2_005_limit_and_independence(case):
    for _ in range(5):
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
            case.issue(wrong=True)
    with pytest.raises(AdmissionError, match="REAUTHENTICATION_LIMIT"):
        case.issue()
    assert case.issue(2)
    with case.db() as db:
        assert_limit_events(db)
        assert db.scalars(select(Challenge.actor_original_id)).one() == "2"


@pytest.mark.parametrize("failure", ["count", "audit"])
def test_B2_005_rollback(case, monkeypatch, failure):
    def fail(*args):
        raise RuntimeError("private")

    with monkeypatch.context() as patch:
        if failure == "count":
            patch.setattr(crud, "restore_failed_attempts", fail)
        else:
            patch.setattr(crud_bitacora, "create_bitacora_evento", fail)
        with pytest.raises(AdmissionError, match="RESTORE_UNAVAILABLE"):
            case.issue(wrong=failure == "audit")
    with case.db() as db:
        assert not db.scalar(select(Challenge))
        assert not db.scalar(select(Log).where(Log.accion == restore_audit.FAILED_REAUTH))
        assert db.scalar(text("SELECT pg_try_advisory_xact_lock(42607, 1)"))
    assert case.issue()


def expire_after(monkeypatch, owner, name, expire):
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        expire()
        return result

    monkeypatch.setattr(owner, name, wrapped)


@pytest.fixture
def expire_jwt(monkeypatch):
    # Solo avanza el reloj de autorización. El JWT firmado sigue intacto.
    def expire(*_):
        monkeypatch.setattr(restore_admission, "time", lambda: 2**40)

    return expire


def test_B2_015_valid_and_boundary(case, monkeypatch):
    args = case.issue()
    exp = jwt.get_unverified_claims(args["credential"].get_secret_value())["exp"]
    monkeypatch.setattr(restore_admission, "time", lambda: exp - 0.25)
    result = case.admit(**args)
    assert result.created
    replay = case.admit(**args)
    assert not replay.created and replay.operation_id == result.operation_id
    monkeypatch.setattr(restore_admission, "time", lambda: exp)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.admit(**args)
    with case.db() as db:
        assert db.scalars(select(Op.id_operacion)).one() == result.operation_id
        assert db.scalars(select(Challenge.consumed_at)).one() is not None


def test_B2_015_expired_on_arrival(case):
    expired = jwt.encode({"sub": "1", "exp": 1}, case.config.secret_key)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.service.issue(actor_id=1, credential=SecretStr(expired), backup_id=case.ids[0],
                           request_id=uuid4(), request=SolicitudDesafioRestauracion(password=case.password))
    with case.db() as db:
        assert not db.scalar(select(Challenge))
        entry = db.scalars(select(Log)).one()
        assert entry.error_codigo == "AUTH_REQUIRED" and expired not in str(vars(entry))


@pytest.mark.parametrize("issue", [True, False])
def test_B2_015_postgresql_wait(case, monkeypatch, expire_jwt, issue):
    args = None if issue else case.issue()
    actor = 1 if issue else None

    def holder():
        # run_contenders verifica pg_blocking_pids antes de ceder el control.
        with case.service._transaction(reauth_user_id=actor):
            expire_jwt()

    def waiter():
        with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
            case.issue() if issue else case.admit(**args)

    run_contenders(case, monkeypatch, holder, waiter, actor=actor)
    assert_empty(case)
    with case.db() as db:
        assert len(db.scalars(select(Challenge)).all()) == int(not issue)


def test_B2_015_postgresql_actor_row_wait(case, monkeypatch, expire_jwt):
    args = case.issue()
    ready, pids = Event(), []
    original = crud.restore_actor

    def observe(db, actor_id):
        pids.append(db.scalar(text("SELECT pg_backend_pid()")))
        ready.set()
        return original(db, actor_id)

    monkeypatch.setattr(crud, "restore_actor", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with case.db.begin() as holder:
            holder.execute(select(Usuario).where(Usuario.id_usuario == 1).with_for_update()).one()
            pending = pool.submit(case.admit, **args)
            assert ready.wait(4)
            deadline = monotonic() + 4
            while not holder.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                    {"pid": pids[0]}):
                if monotonic() >= deadline:
                    pytest.fail("No se observó la espera del bloqueo de fila")
            expire_jwt()
        with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
            pending.result(timeout=5)
    assert_empty(case)
    with case.db() as db:
        assert db.scalars(select(Log).where(Log.error_codigo == "AUTH_REQUIRED")).one().usuario_id is None


@pytest.mark.parametrize("issue", [True, False])
@pytest.mark.parametrize("stage", ["actor", "preparation", "before_commit", "after_commit"])
def test_B2_015_temporal_windows(case, monkeypatch, expire_jwt, issue, stage):
    args = None if issue else case.issue()
    mutations = []

    def before_flush(session, *_):
        mutations.extend(obj for obj in session.new | session.dirty if isinstance(obj, (Challenge, Op)))

    def factory():
        session = case.db()
        event.listen(session, "before_flush", before_flush)
        if stage in ("before_commit", "after_commit"):
            event.listen(session, stage, expire_jwt)
        return session

    monkeypatch.setattr(case.service, "sessions", factory)
    if stage == "actor":
        expire_after(monkeypatch, crud, "restore_actor", expire_jwt)
    elif stage == "preparation":
        expire_after(monkeypatch, crud, "lock_restore_backup" if issue else "lock_restore_challenge", expire_jwt)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.issue() if issue else case.admit(**args)
    assert bool(mutations) == (stage in ("before_commit", "after_commit"))
    committed = stage == "after_commit"
    with case.db() as db:
        challenges = db.scalars(select(Challenge)).all()
        assert len(challenges) == int(not issue or committed)
        assert sum(c.consumed_at is not None for c in challenges) == int(not issue and committed)
        assert len(db.scalars(select(Op)).all()) == int(not issue and committed)
        logs = db.scalars(select(Log)).all()
        assert sum(e.error_codigo == "AUTH_REQUIRED" for e in logs) == 1
        assert sum(e.accion == "RESTAURACION_ADMITIDA" for e in logs) == int(not issue and committed)
        assert case.password not in str([vars(e) for e in logs])


def test_B2_015_expire_after_consumption_flush(case, monkeypatch, expire_jwt):
    args = case.issue()
    inserted = []

    def observe(session, *_):
        if any(isinstance(obj, Challenge) for obj in session.dirty):
            expire_jwt()
        inserted.extend(obj for obj in session.new if isinstance(obj, Op))

    def factory():
        session = case.db()
        event.listen(session, "after_flush", observe)
        return session

    monkeypatch.setattr(case.service, "sessions", factory)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.admit(**args)
    assert not inserted
    assert_empty(case)


def test_B2_015_expire_during_replay(case, monkeypatch, expire_jwt):
    args = case.issue()
    first = case.admit(**args)
    expire_after(monkeypatch, crud, "restore_by_key", expire_jwt)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.admit(**args)
    with case.db() as db:
        assert db.scalars(select(Op.id_operacion)).one() == first.operation_id


@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("late", [True, False])
def test_B2_015_reconciliation(case, monkeypatch, expire_jwt, committed, late):
    args = case.issue()
    if late:
        expire_after(monkeypatch, restore_audit, "reconciliation_event", expire_jwt)
    trace = interrupt_admission(case, monkeypatch, committed=committed, between=None if late else expire_jwt)
    with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
        case.admit(**args)
    assert_reconciliation(case, args, trace, "CONFIRMADO" if committed else "NO_CONFIRMADO",
                          committed=committed, denial="AUTH_REQUIRED")
    with case.db() as db:
        denial = db.scalars(select(Log).where(Log.accion == restore_audit.ACCESS_DENIED)).one()
        assert denial.datos_evento == {"usuario_activo": True, "clasificacion_rol": "ADMIN_LITERAL"}


def test_B2_015_failed_password_counted_once(case, monkeypatch):
    for _ in range(4):
        with pytest.raises(AdmissionError, match="REAUTHENTICATION_FAILED"):
            case.issue(wrong=True)
    with monkeypatch.context() as patch:
        expire_after(patch, restore_admission, "verify_password",
                     lambda: patch.setattr(restore_admission, "time", lambda: 2**40))
        with pytest.raises(AdmissionError, match="^AUTH_REQUIRED$"):
            case.issue(wrong=True)
    with pytest.raises(AdmissionError, match="REAUTHENTICATION_LIMIT"):
        case.issue()
    with case.db() as db:
        assert len(db.scalars(select(Log).where(Log.accion == restore_audit.FAILED_REAUTH)).all()) == 5
        assert not db.scalar(select(Challenge))


@pytest.mark.parametrize("stage", ["issue", "admit", "replay", "reconcile"])
@pytest.mark.parametrize("active,role,category", [
    (False, "ADMIN", "ADMIN_LITERAL"),
    (True, " ADMIN ", "ADMIN_NO_CANONICO"),
    (True, "aDmIn", "ADMIN_NO_CANONICO"),
    (True, "\tADMIN\n", "ADMIN_NO_CANONICO"),
    (True, "\u2003ADMIN\u00a0", "ADMIN_NO_CANONICO"),
    (True, "\u0410DMIN", "ADMIN_NO_CANONICO"),
    (True, "ＡＤＭＩＮ", "ADMIN_NO_CANONICO"),
    (True, "OPERADOR", "ROL_INSUFICIENTE"),
    (True, "secreto-rol\nprivado", "ROL_INSUFICIENTE"),
])
def test_B2_016_persisted_denial(case, monkeypatch, stage, active, role, category):
    args = None if stage == "issue" else case.issue()
    if stage == "replay":
        case.admit(**args)
        args["request_id"] = uuid4()

    def change():
        with case.db.begin() as db:
            db.get(Usuario, 1).activo = active
            db.get(Rol, 1).nombre = role

    if stage == "reconcile":
        trace = interrupt_admission(case, monkeypatch, committed=True, between=change)
    else:
        change()
    with pytest.raises(AdmissionError, match="^ADMIN_REQUIRED$"):
        case.issue() if args is None else case.admit(**args)
    if stage == "reconcile":
        assert_reconciliation(case, args, trace, "CONFIRMADO", committed=True, denial="ADMIN_REQUIRED")
    with case.db() as db:
        entry = db.scalars(select(Log).where(Log.resultado == "RECHAZADO")).one()
        assert entry.error_codigo == "ADMIN_REQUIRED" and entry.usuario_id == 1
        assert entry.datos_evento == {"usuario_activo": active, "clasificacion_rol": category}
        assert entry.actor_rol_snapshot == ("ADMIN" if stage == "reconcile" or not active else category)
        assert case.password not in str(vars(entry)) and "secreto-rol" not in str(vars(entry))
        if args:
            assert args["credential"].get_secret_value() not in str(vars(entry))
            assert args["request"].challenge_token.get_secret_value() not in str(vars(entry))
        admitted = stage in ("replay", "reconcile")
        assert db.scalars(select(Op.actor_role_snapshot)).all() == (["ADMIN"] if admitted else [])
        if args:
            challenge = db.scalars(select(Challenge)).one()
            assert challenge.actor_role_snapshot == "ADMIN"
            assert (challenge.consumed_at is not None) == admitted
        else:
            assert not db.scalar(select(Challenge))
