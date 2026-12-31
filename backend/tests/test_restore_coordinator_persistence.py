"""3.D.1: control PostgreSQL 16 real, T0 sintética y ejecutor exclusivamente simulado."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update

from app.crud import crud_bitacora, crud_respaldos as crud
from app.models.models import (
    BitacoraEvento as Log, ConfirmacionRestauracionControl as Challenge,
    OperacionRespaldoControl as Op, RespaldoControl as Backup, Rol, Usuario,
)
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services.restore_claim import RestoreClaimError
from app.services.restore_coordinator import (
    CoordinationError, RestoreCoordinator, SimulatedExecutor, SimulatedResult,
)
from test_restore_admission_persistence import case, held, sandbox  # noqa: F401
from test_restore_claim_persistence import t1  # noqa: F401


START = "RESTAURACION_INICIADA"
AUTH = "RESTAURACION_EJECUCION_AUTORIZADA"


class Spy(SimulatedExecutor):
    def __init__(self):
        self.calls = []
        self.result = SimulatedResult(status="VERIFICADA")
        self.observe = None

    def simulate(self, request):
        self.calls.append(request)
        if self.observe:
            self.observe(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def run(t1):
    t1.config.restore_coordinator_enabled = True
    # Copia separada que la fixture de 3.C tomó en la transacción original T0.
    # La fuente jamás lee la operación corriente para reconstruir el documento.
    t1.archive = {t1.oid: deepcopy(t1.raw)}
    t1.spy = Spy()
    return t1


def coordinator(run, factory=None, source=None):
    return RestoreCoordinator(
        config=run.config, session_factory=factory or run.db, executor=run.spy,
        load_admission=source or (lambda key: deepcopy(run.archive[key])),
    )


def inspect_state(run, state):
    with run.db() as db:
        op = db.get(Op, run.oid)
        doc = V2.leer_operacion(op)
        assert op.estado == state
        assert op.completed_at is op.resultado_restauracion is doc.resultado_ejecutor is None
        assert doc.id_evento_resultado is None and doc.reintento_automatico is False
        assert crud.restore_blocked(db)
        logs = db.scalars(select(Log)).all()
        starts = [e for e in logs if e.accion == START]
        auths = [e for e in logs if e.accion == AUTH]
        assert len(starts) == int(state != "PENDIENTE")
        assert len(auths) == int(state == "RESTAURANDO")
        assert len(logs) == 1 + len(starts) + len(auths)
        if starts:
            assert starts[0].id_evento == doc.id_evento_inicio
            assert starts[0].evento_relacionado_id == run.event
        if auths:
            [auth] = auths
            assert doc.fase_coordinador == "INICIO_FISICO_AUTORIZADO"
            assert auth.id_evento == doc.id_evento_autorizacion_fisica
            assert auth.evento_relacionado_id == doc.id_evento_inicio
            assert auth.correlation_id == run.cid and auth.entidad_id == str(run.oid)
            assert auth.actor_tipo == "SISTEMA" and auth.resultado == "EXITOSO"
            assert auth.valores_posteriores == {"modo": "SIMULACION"}
            assert auth.datos_evento == {"id_respaldo": str(run.bid), "id_reclamacion": op.worker_id}
            assert op.started_at <= doc.inicio_fisico_autorizado_at
        return doc


@pytest.mark.parametrize("status,code", [
    ("VERIFICADA", None), ("REVERTIDA", "PG_RESTORE_FAILED"),
    ("APLICADA_NO_VERIFICADA", "RESTORE_VERIFICATION_FAILED"),
    ("INDETERMINADA", "PG_RESTORE_TIMEOUT"),
])
def test_B3_D1_confirmed_before_dispatch(run, status, code):
    sessions, commits, txids, observations = [], [], [], []
    run.spy.result = SimulatedResult(status=status, code=code)

    def factory():
        session = run.db()
        sessions.append(session)

        def begin(db, transaction, connection):
            txids.append(connection.exec_driver_sql("SELECT txid_current()").scalar_one())

        def committed(db):
            assert not run.spy.calls
            commits.append(db)

        event.listen(session, "after_begin", begin)
        event.listen(session, "after_commit", committed)
        return session

    def observe(request):
        observations.append((commits.copy(), [db.in_transaction() for db in sessions]))
        observations.append(inspect_state(run, "RESTAURANDO"))

    run.spy.observe = observe
    pending = coordinator(run, factory).process(run.oid)
    assert pending.result == run.spy.result and pending.outcome == status
    assert len(set(txids)) == len(txids) == 2
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert observations[0] == (sessions, [False, False])
    assert observations[1].id_reclamacion == pending.request.claim_id
    assert observations[1].id_evento_autorizacion_fisica == pending.request.authorization_event_id
    assert run.spy.calls == [pending.request]
    with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
        coordinator(run).process(run.oid)
    assert len(run.spy.calls) == 1


@pytest.mark.parametrize("flag", ["restore_coordinator_enabled", "restore_recovery_enabled", "audit_enabled"])
@pytest.mark.parametrize("stage", [1, 2])
def test_B3_D1_disabled(run, flag, stage):
    sessions = []
    if stage == 1:
        setattr(run.config, flag, False)

    def factory():
        db = run.db()
        sessions.append(db)
        if len(sessions) == 2:
            setattr(run.config, flag, False)
        return db

    with pytest.raises(CoordinationError, match="RESTORE_DISABLED"):
        coordinator(run, factory).process(run.oid)
    assert not run.spy.calls
    inspect_state(run, "PENDIENTE" if stage == 1 else "VALIDANDO")


@pytest.mark.parametrize("change", [
    "inactive", "variant", "role", "backup", "deleted", "target", "owner", "both_owners",
    "digest", "challenge", "admission", "seal", "start", "other_operation", "snapshot",
])
def test_B3_D1_between_transactions(run, change):
    sessions = []

    def factory():
        if len(sessions) == 1:
            assert not sessions[0].in_transaction()
            inspect_state(run, "VALIDANDO")
            with run.db.begin() as db:
                op = db.get(Op, run.oid)
                if change == "inactive":
                    db.get(Usuario, 1).activo = False
                elif change in ("variant", "role"):
                    db.get(Rol, 1).nombre = "Admin" if change == "variant" else "OPERADOR"
                elif change == "backup":
                    db.get(Backup, run.bid).sha256 = "f" * 64
                elif change == "deleted":
                    db.get(Backup, run.bid).eliminado_at = op.created_at
                elif change == "target":
                    run.config.restore_recovery_expected_host = "different.invalid"
                elif change in ("owner", "both_owners"):
                    op.worker_id = str(uuid4())
                    if change == "both_owners":
                        op.resultado_json = dict(op.resultado_json, id_reclamacion=op.worker_id)
                elif change == "digest":
                    op.resultado_json = dict(op.resultado_json, huella_solicitud="e" * 64)
                elif change == "challenge":
                    db.get(Challenge, run.cid).consumed_at = None
                elif change == "snapshot":
                    op.actor_nombre_snapshot = "Alterado"
                elif change == "other_operation":
                    db.add(Op(tipo="RECUPERACION", estado="INTERRUMPIDA", actor_source="SYSTEM"))
                else:
                    # El esquema efímero permite inyectar daños a la bitácora.
                    if change == "admission":
                        db.get(Log, run.event).datos_evento = {}
                    elif change == "seal":
                        db.get(Log, run.event).valores_posteriores = None
                    elif change == "start":
                        db.scalar(select(Log).where(Log.accion == START)).datos_evento = {}
                    else:
                        pytest.fail(change)
        db = run.db()
        sessions.append(db)
        return db

    with pytest.raises((CoordinationError, RestoreClaimError)):
        coordinator(run, factory).process(run.oid)
    assert len(sessions) == 2 and not run.spy.calls
    with run.db() as db:
        assert db.get(Op, run.oid).estado == "VALIDANDO" and crud.restore_blocked(db)
        assert not db.scalar(select(Log).where(Log.accion == AUTH))


@pytest.mark.parametrize("change", ["missing", "v1", "incomplete", "changed", "lost", "live"])
def test_B3_D1_independent_admission(run, change):
    reads = []

    def source(key):
        reads.append(key)
        raw = deepcopy(run.archive[key])
        if change == "missing" or (change == "lost" and len(reads) == 2):
            raise LookupError("private-marker")
        if change == "v1":
            raw["version"] = 1
        if change == "incomplete":
            del raw["cleanup_codes"]
        if change == "changed":
            raw["huella_solicitud"] = "f" * 64
        if change == "live":
            with run.db() as db:
                return db.get(Op, key).resultado_json
        return raw

    with pytest.raises(CoordinationError) as exc:
        coordinator(run, source=source).process(run.oid)
    assert "private-marker" not in str(exc.value) and not run.spy.calls
    inspect_state(run, "VALIDANDO" if change in ("lost", "live") else "PENDIENTE")


@pytest.mark.parametrize("stage", [1, 2])
@pytest.mark.parametrize("when", ["before_commit", "after_commit"])
def test_B3_D1_commit_interrupted(run, stage, when):
    sessions = []

    def interrupt(session):
        assert not run.spy.calls
        raise ConnectionError("private-marker")

    def factory():
        db = run.db()
        sessions.append(db)
        if len(sessions) == stage:
            event.listen(db, when, interrupt)
        return db

    with pytest.raises(CoordinationError, match=f"^T{stage}_COMMIT_UNKNOWN$"):
        coordinator(run, factory).process(run.oid)
    assert len(sessions) == stage and not run.spy.calls
    confirmed = stage if when == "after_commit" else stage - 1
    inspect_state(run, ["PENDIENTE", "VALIDANDO", "RESTAURANDO"][confirmed])
    if confirmed:
        with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
            coordinator(run).process(run.oid)
        assert not run.spy.calls


@pytest.mark.parametrize("action", [START, AUTH])
@pytest.mark.parametrize("failure", ["before", "after", "corrupt"])
def test_B3_D1_audit_rollback(run, monkeypatch, action, failure):
    original = crud_bitacora.create_bitacora_evento
    injected = []

    def write(db, entry):
        if entry.accion != action:
            return original(db, entry)
        injected.append(action)
        if failure == "before":
            raise RuntimeError("private-marker")
        if failure == "corrupt":
            entry.datos_evento["id_reclamacion"] = str(uuid4())
        log = original(db, entry)
        if failure == "after":
            raise RuntimeError("private-marker")
        return log

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", write)
    with pytest.raises((CoordinationError, RestoreClaimError)):
        coordinator(run).process(run.oid)
    assert injected == [action] and not run.spy.calls
    inspect_state(run, "PENDIENTE" if action == START else "VALIDANDO")


def test_B3_D1_conditional_owner_update(run, monkeypatch):
    original = crud_bitacora.create_bitacora_evento

    def write(db, entry):
        log = original(db, entry)
        if entry.accion == AUTH:
            db.execute(update(Op).where(Op.id_operacion == run.oid).values(worker_id=str(uuid4()))
                       .execution_options(synchronize_session=False))
        return log

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", write)
    with pytest.raises(CoordinationError, match="T2_FAILED"):
        coordinator(run).process(run.oid)
    assert not run.spy.calls
    inspect_state(run, "VALIDANDO")


@pytest.mark.parametrize("invalid", [RuntimeError("private-marker"), None, "VERIFICADA"])
def test_B3_D1_unknown_result_never_repeats(run, invalid):
    run.spy.result = invalid
    pending = coordinator(run).process(run.oid)
    assert pending.result is None and pending.outcome == "INDETERMINADA"
    assert "private-marker" not in repr(pending)
    with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
        coordinator(run).process(run.oid)
    assert len(run.spy.calls) == 1
    inspect_state(run, "RESTAURANDO")


def test_B3_D1_competing_coordinators(run):
    locked, waiting = Event(), Event()
    blockers, pids = [], []

    def winner_factory():
        db = run.db()
        if not locked.is_set():
            def hold(session):
                assert held(session, session.scalar(text("SELECT pg_backend_pid()")))
                locked.set()
                assert waiting.wait(4)
                deadline = monotonic() + 3
                while monotonic() < deadline:
                    if session.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                      {"pid": pids[0]}):
                        blockers.append(True)
                        return
                pytest.fail("No hubo espera física del segundo coordinador")
            event.listen(db, "before_commit", hold)
        return db

    def loser_factory():
        db = run.db()

        def identify(session, transaction, connection):
            pids.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
            waiting.set()
        event.listen(db, "after_begin", identify)
        return db

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(coordinator(run, winner_factory).process, run.oid)
        assert locked.wait(5)
        second = pool.submit(coordinator(run, loser_factory).process, run.oid)
        pending = first.result(timeout=12)
        with pytest.raises(RestoreClaimError, match="RESTORE_NOT_PENDING"):
            second.result(timeout=12)
    assert blockers == [True] and run.spy.calls == [pending.request]
    inspect_state(run, "RESTAURANDO")


def test_B3_D1_t2_waits_for_actor_and_refreshes(run):
    claimed, ready, proceed = Event(), Event(), Event()
    pids = []

    def factory():
        db = run.db()
        if not claimed.is_set():
            event.listen(db, "after_commit", lambda _: claimed.set())
        else:
            assert proceed.wait(5)

            def identify(session, transaction, connection):
                pids.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
                ready.set()
            event.listen(db, "after_begin", identify)
        return db

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(coordinator(run, factory).process, run.oid)
        assert claimed.wait(5)
        with run.db.begin() as holder:
            user = holder.get(Usuario, 1, with_for_update=True)
            proceed.set()
            assert ready.wait(5)
            deadline = monotonic() + 3
            while not holder.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                                    {"pid": pids[0]}):
                if monotonic() >= deadline:
                    pytest.fail("No se observó espera física de T2 sobre la fila del actor")
            assert held(holder, pids[0])
            user.activo = False
        with pytest.raises(RestoreClaimError, match="ADMIN_REQUIRED"):
            pending.result(timeout=8)
    assert not run.spy.calls
    inspect_state(run, "VALIDANDO")


@pytest.mark.parametrize("fault", ["reuse", "engine", "unavailable"])
def test_B3_D1_t2_session_failure(run, fault):
    first = run.db()
    calls = []

    def factory():
        calls.append(True)
        if len(calls) == 1 or fault == "reuse":
            return first
        if fault == "engine":
            return run.db(bind=first.get_bind().execution_options())
        raise ConnectionError("private-marker")

    with pytest.raises(CoordinationError) as exc:
        coordinator(run, factory).process(run.oid)
    assert len(calls) == 2 and not run.spy.calls and "private-marker" not in str(exc.value)
    inspect_state(run, "VALIDANDO")


@pytest.mark.parametrize("change", ["disabled", "configuration"])
def test_B3_D1_after_t2_before_simulation(run, change):
    sessions = []

    def disable(session):
        if change == "disabled":
            run.config.restore_coordinator_enabled = False
        else:
            run.config.restore_recovery_expected_database = "otra"

    def factory():
        session = run.db()
        sessions.append(session)
        if len(sessions) == 2:
            event.listen(session, "after_commit", disable)
        return session

    with pytest.raises(CoordinationError, match="RESTORE_DISABLED|RESTORE_IDENTITY_MISMATCH"):
        coordinator(run, factory).process(run.oid)
    assert not run.spy.calls
    inspect_state(run, "RESTAURANDO")
