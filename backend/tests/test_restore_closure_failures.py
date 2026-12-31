"""PostgreSQL real con fallos inyectados. Las interrupciones no simulan tráfico de red."""
from sqlalchemy import event, select, text, update
import pytest

from app.crud import crud_bitacora, crud_respaldos as crud
from app.models.models import BitacoraEvento as Log, OperacionRespaldoControl as Op
from app.services.restore_claim import RestoreClaimError
from app.services.restore_coordinator import CoordinationError
from test_restore_admission_persistence import case, held, sandbox  # noqa: F401
from test_restore_claim_persistence import t1  # noqa: F401
from test_restore_coordinator_persistence import coordinator, inspect_state, run  # noqa: F401
from test_restore_closure_persistence import TERMINAL, check_closed


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_B3_E1_lost_commit_response(run, stage):
    pending = coordinator(run).process(run.oid)
    sessions, pids, attempts = [], [], []

    def disconnect(session):
        attempts.append(stage)
        raise ConnectionError("private-marker")

    def factory():
        db = run.db()
        sessions.append(db)

        def identify(session, transaction, connection):
            pids.append(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

        event.listen(db, "after_begin", identify)
        if len(sessions) == 1:
            event.listen(db, stage, disconnect)
        return db

    service = coordinator(run, factory)
    if stage == "before_commit":
        with pytest.raises(CoordinationError, match="^T3_NOT_CONFIRMED$"):
            service.close(pending)
        inspect_state(run, "RESTAURANDO")
        assert coordinator(run).reconcile(run.oid) is None
    else:
        confirmed = service.close(pending)
        assert coordinator(run).reconcile(run.oid) == confirmed
        check_closed(run, pending, confirmed)
    assert attempts == [stage] and len(sessions) == len(set(pids)) == len(pids) == 2
    assert sessions[0] is not sessions[1] and all(not db.in_transaction() for db in sessions)
    with run.db() as db:
        assert not any(held(db, pid) for pid in pids)
    assert run.spy.calls == [pending.request]


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
@pytest.mark.parametrize("failure", ["unavailable", "missing_event", "same_session", "different_engine"])
def test_B3_E1_unconfirmed_reconciliation(run, stage, failure):
    pending = coordinator(run).process(run.oid)
    sessions = []

    def disconnect(session):
        raise ConnectionError("private-marker")

    def factory():
        sessions.append(True)
        if len(sessions) == 1:
            event.listen(first, stage, disconnect)
            return first
        if failure == "unavailable":
            raise ConnectionError("private-marker")
        if failure == "same_session":
            return first
        if failure == "different_engine":
            return run.db(bind=first.get_bind().execution_options())
        with run.db.begin() as db:
            db.get(Log, run.event).datos_evento = {}
        return run.db()

    first = run.db()
    with pytest.raises((CoordinationError, RestoreClaimError)) as caught:
        coordinator(run, factory).close(pending)
    assert "private-marker" not in str(caught.value)
    assert len(sessions) == 2 and run.spy.calls == [pending.request]
    with run.db() as db:
        assert crud.restore_blocked(db)
        count = len(db.scalars(select(Log).where(Log.accion == TERMINAL)).all())
        assert count == int(stage == "after_commit")


@pytest.mark.parametrize("failure", [
    "audit_disabled", "before_flush", "after_flush", "wrong_evidence", "missing_event",
    "before_update", "after_update", "owner_changed", "bad_document",
])
def test_B3_E1_no_partial_terminal(run, monkeypatch, failure):
    pending = coordinator(run).process(run.oid)
    record = crud_bitacora.create_bitacora_evento
    write = crud._write_simulated_closure
    reached = []

    def audit(db, entry):
        assert entry.accion == TERMINAL
        reached.append("audit")
        if failure == "before_flush":
            raise RuntimeError("private-marker")
        if failure == "wrong_evidence":
            entry.datos_evento["requiere_revision"] = False
        log = record(db, entry)
        if failure == "after_flush":
            raise RuntimeError("private-marker")
        if failure == "missing_event":
            db.delete(log)
            db.flush()
        return log

    def persist(db, op, owner, completed, document, classification):
        reached.append("write")
        if failure == "before_update":
            raise RuntimeError("private-marker")
        if failure == "owner_changed":
            db.execute(update(Op).where(Op.id_operacion == run.oid).values(worker_id="wrong")
                       .execution_options(synchronize_session=False))
        if failure == "bad_document":
            document["requiere_revision"] = False
        write(db, op, owner, completed, document, classification)
        if failure == "after_update":
            raise RuntimeError("private-marker")

    run.config.audit_enabled = failure != "audit_disabled"
    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", audit)
    monkeypatch.setattr(crud, "_write_simulated_closure", persist)
    with pytest.raises((CoordinationError, RestoreClaimError)) as error:
        coordinator(run).close(pending)
    assert "private-marker" not in str(error.value)
    if failure == "audit_disabled":
        assert not reached
    elif failure in ("before_flush", "after_flush"):
        assert reached == ["audit"]
    else:
        assert reached == ["audit", "write"]
    inspect_state(run, "RESTAURANDO")
    assert coordinator(run).reconcile(run.oid) is None
    assert run.spy.calls == [pending.request]


def test_B3_E1_visibility_and_no_simulator_on_t4(run, monkeypatch):
    pending = coordinator(run).process(run.oid)
    commits = []

    def never(*args):
        pytest.fail("T3 y T4 no pueden invocar al simulador")

    def factory():
        db = run.db()

        def before_commit(session):
            inspect_state(run, "RESTAURANDO")
            commits.append(True)

        event.listen(db, "before_commit", before_commit)
        return db

    monkeypatch.setattr(run.spy, "simulate", never)
    confirmed = coordinator(run, factory).close(pending)
    assert commits == [True]
    for _ in range(3):
        assert coordinator(run).reconcile(run.oid) == confirmed
    check_closed(run, pending, confirmed)
