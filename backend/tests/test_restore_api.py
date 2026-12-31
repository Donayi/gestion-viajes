"""I.2. HTTP real con TestClient y PostgreSQL TLS desechable de I.1."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import os
from threading import Barrier, Event
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
import pytest
from sqlalchemy import event, select

from app.api.routes_restauraciones import configure_isolated_restores, router
from app.crud import crud_respaldos as crud
from app.services import restore_structured_writer as writer
from app.services.restore_coordinator import CoordinationError
from app.services.restore_executor import RestoreExecutionError
from test_restore_admission_persistence import (  # noqa: F401
    Backup, Challenge, Op, Rol, Usuario, case, expire_jwt, sandbox,
)
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_durable_plan import enabled, source_package  # noqa: F401
from test_restore_durable_writer import ready  # noqa: F401
from test_restore_physical_closure import _blocked
from test_restore_physical_coordinator import runtime  # noqa: F401
from test_restore_profile_inventory import h21_origin  # noqa: F401
from test_restore_reconciliation import _process, _records, _unchanged
from test_restore_structured_writer import _compare
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


def _app():
    app = FastAPI()
    app.include_router(router)
    return app


def _configure(app, ctx):
    configure_isolated_restores(app, control=ctx.db.kw["bind"], origin=ctx.source, trust=ctx.keys,
                                **{k: v for k, v in ctx.args.items() if k != "laboratory_t0"})


@pytest.fixture
def api(request, app):
    if os.getenv("RUN_I2_API") != "1":
        pytest.skip("Requiere I.2 en laboratorio TLS")
    ctx = request.getfixturevalue("runtime")
    _configure(app, ctx)
    ctx.service = app.state.isolated_restores
    ctx.path = f"/respaldos/{ctx.bid}/restauraciones"
    ctx.headers = {"Authorization": "Bearer " + ctx.lab.case.credential(1).get_secret_value()}
    with TestClient(app) as client:
        ctx.client = client
        yield ctx


def _issue(ctx):
    response = ctx.client.post(ctx.path + "/desafio", headers=ctx.headers, json={"password": ctx.lab.case.password})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    ctx.challenge = UUID(data["id_confirmacion"])
    ctx.body = {k: data[k] for k in ("confirmation_phrase", "challenge_token")}
    ctx.key = str(uuid4())


def _post(ctx):
    return ctx.client.post(ctx.path, json=ctx.body, headers={**ctx.headers, "Idempotency-Key": ctx.key})


def _accepted(ctx):
    _issue(ctx)
    response = _post(ctx)
    assert response.status_code == 202
    ctx.oid = UUID(response.json()["id_operacion"])
    ctx.ids = {"operation_id": ctx.oid}
    ctx.location = response.headers["location"]
    assert response.json() == dict(id_operacion=str(ctx.oid), admision="CONFIRMADA", nueva=True)


def _finish(ctx):
    # Barrera FIFO sólo de prueba. Nunca espera en el endpoint.
    ctx.service._pool.submit(lambda: None).result(timeout=90)


def _read(ctx):
    response = ctx.client.get(ctx.location, headers=ctx.headers)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert set(data) == {"id_operacion", "id_respaldo", "fase", "resultado", "requiere_revision"}
    assert data["id_operacion"] == str(ctx.oid) and data["id_respaldo"] == str(ctx.bid)
    return data


def test_I2_default_disabled(app):
    with TestClient(app) as client:
        response = client.get(f"/respaldos/restauraciones/{uuid4()}", headers={"Authorization": "Bearer test"})
        assert response.status_code == 503 and response.json() == {"detail": "RESTORE_DISABLED"}


@pytest.mark.parametrize("fault,status", [
    ("missing", 401), ("invalid", 401), ("expired", 401), ("inactive", 403),
    ("OPERADOR", 403), ("ADMIN_LOCAL", 403), ("admin", 403), (" ADMIN ", 403), ("password", 403),
])
def test_I2_auth(api, fault, status):
    ctx = api
    headers = ctx.headers.copy()
    if fault == "missing":
        headers.clear()
    elif fault == "invalid":
        headers["Authorization"] = "Bearer invalid-sensitive-marker"
    elif fault == "expired":
        headers["Authorization"] = "Bearer " + jwt.encode({"sub": "1", "exp": 1}, ctx.lab.cfg.secret_key)
    elif fault != "password":
        with ctx.db.begin() as db:
            if fault == "inactive":
                db.get(Usuario, 1).activo = False
            else:
                db.get(Rol, 1).nombre = fault
    password = "invalid-sensitive-marker" if fault == "password" else ctx.lab.case.password
    response = ctx.client.post(ctx.path + "/desafio", headers=headers, json={"password": password})
    assert response.status_code == status and password not in response.text
    assert "invalid-sensitive-marker" not in response.text
    with ctx.db() as db:
        assert not db.scalar(select(Challenge.id_confirmacion)) and not db.scalar(select(Op.id_operacion))


@pytest.mark.parametrize("fault", ["missing", "format", "unavailable"])
def test_I2_backup(api, fault):
    ctx = api
    bid = ctx.bid
    if fault == "missing":
        bid = uuid4()
    else:
        with ctx.db.begin() as db:
            record = db.get(Backup, bid)
            if fault == "format":
                record.format_version = None
            else:
                record.eliminado_at = crud.restore_now(db)
    response = ctx.client.post(f"/respaldos/{bid}/restauraciones/desafio", headers=ctx.headers,
                               json={"password": ctx.lab.case.password})
    assert response.status_code == {"missing": 404, "format": 503, "unavailable": 409}[fault]
    assert not ctx.calls
    with ctx.db() as db:
        assert not db.scalar(select(Challenge.id_confirmacion))


@pytest.mark.parametrize("fault", ["token", "phrase", "expired", "key", "extra", "validation"])
def test_I2_confirmation(api, fault):
    ctx = api
    _issue(ctx)
    if fault == "expired":
        with ctx.db.begin() as db:
            db.get(Challenge, ctx.challenge).expires_at = crud.restore_now(db) - timedelta(seconds=1)
    elif fault == "key":
        ctx.key = "invalid-sensitive-marker"
    elif fault == "extra":
        ctx.body.update(database_url="invalid-sensitive-marker", sql="invalid-sensitive-marker")
    elif fault == "validation":
        ctx.body["challenge_token"] = "invalid-sensitive-marker"
    elif fault == "phrase":
        ctx.body["confirmation_phrase"] = "invalid-sensitive-marker"
    else:
        ctx.body["challenge_token"] = "invalid-sensitive-marker" * 2
    response = _post(ctx)
    assert response.status_code == (422 if fault in ("key", "extra", "validation") else 409)
    assert "invalid-sensitive-marker" not in response.text and ctx.body["challenge_token"] not in response.text
    with ctx.db() as db:
        assert db.get(Challenge, ctx.challenge).consumed_at is None and not db.scalar(select(Op.id_operacion))
    assert not ctx.calls


def test_I2_complete(api):
    ctx = api
    _accepted(ctx)
    _finish(ctx)
    _compare(ctx)
    before = _records(ctx.db)
    result = _read(ctx)
    assert result["fase"] == "FINALIZADA" and result["resultado"] == "VERIFICADA"
    assert not result["requiere_revision"] and not _blocked(ctx)
    assert _process(ctx).document.resultado_ejecutor == "VERIFICADA"
    replay = _post(ctx)
    assert replay.status_code == 200
    assert replay.json() == dict(id_operacion=str(ctx.oid), admision="CONFIRMADA", nueva=False)
    _unchanged(before, ctx.db)
    ctx.key = str(uuid4())
    assert _post(ctx).status_code == 409
    _finish(ctx)
    assert len(ctx.calls) == 1


def test_I2_concurrent(api, monkeypatch):
    ctx = api
    _issue(ctx)
    barrier = Barrier(2, timeout=25)
    dispatch = ctx.service._dispatch
    calls = []

    def counted(oid):
        calls.append(oid)
        return dispatch(oid)

    def submit(_):
        barrier.wait()
        return _post(ctx)

    monkeypatch.setattr(ctx.service, "_dispatch", counted)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(submit, range(2)))
    assert sorted(r.status_code for r in responses) == [200, 202]
    oid, = {UUID(r.json()["id_operacion"]) for r in responses}
    _finish(ctx)
    assert calls == [oid] and len(ctx.calls) == 1
    assert ctx.service.coordinator.recover(oid).state == "EXITOSA"


def test_I2_in_progress(api, monkeypatch):
    ctx = api
    entered, release = Event(), Event()
    load = writer._load

    def pause(*args):
        entered.set()
        assert release.wait(60)
        return load(*args)

    monkeypatch.setattr(writer, "_load", pause)
    try:
        _accepted(ctx)
        assert entered.wait(60)
        current = _read(ctx)
        assert current["fase"] == "INICIO_FISICO_AUTORIZADO" and current["resultado"] is None
        assert _post(ctx).status_code == 200
    finally:
        release.set()
    _finish(ctx)
    assert _read(ctx)["resultado"] == "VERIFICADA" and len(ctx.calls) == 1


@pytest.mark.parametrize("fault", ["rollback", "lost", "t4_lost", "t4_absent"])
def test_I2_failure(api, monkeypatch, fault):
    ctx = api
    hits = []

    def fail(_):
        hits.append(True)
        raise RuntimeError("invalid-sensitive-marker")

    if fault == "rollback":
        def abort(driver, *_):
            hits.append(True)
            driver.execute("SELECT 1/0")
        monkeypatch.setattr(writer, "_load", abort)
    elif fault == "lost":
        commit = writer._commit

        def lost(tx):
            commit(tx)
            fail(tx)
        monkeypatch.setattr(writer, "_commit", lost)
    else:
        original = crud._write_closure

        def interrupt(db, *args):
            original(db, *args)
            event.listen(db, "after_commit" if fault == "t4_lost" else "before_commit", fail, once=True)
        monkeypatch.setattr(crud, "_write_closure", interrupt)

    _accepted(ctx)
    _finish(ctx)
    assert hits == [True] and len(ctx.calls) == 1
    view = _read(ctx)
    assert view["resultado"] == {"rollback": "REVERTIDA", "lost": "INDETERMINADA",
                                 "t4_lost": "VERIFICADA", "t4_absent": None}[fault]
    assert view["requiere_revision"] == (fault == "lost")
    assert _blocked(ctx) == (fault in ("lost", "t4_absent"))
    if fault == "rollback":
        _empty(ctx.inspect)
    else:
        _compare(ctx)
    assert _post(ctx).status_code == 200
    _finish(ctx)
    assert len(ctx.calls) == 1


@pytest.mark.parametrize("fault", ["expired", "inactive", "role"])
def test_I2_delivery(api, monkeypatch, expire_jwt, fault):
    ctx = api
    _accepted(ctx)
    _finish(ctx)
    recover = type(ctx.service.coordinator).recover

    def revoke(self, oid):
        snapshot = recover(self, oid)
        if fault == "expired":
            expire_jwt()
        else:
            with ctx.db.begin() as db:
                if fault == "inactive":
                    db.get(Usuario, 1).activo = False
                else:
                    db.get(Rol, 1).nombre = "admin"
        return snapshot

    monkeypatch.setattr(type(ctx.service.coordinator), "recover", revoke)
    response = ctx.client.get(ctx.location, headers=ctx.headers)
    assert response.status_code == (401 if fault == "expired" else 403)
    assert str(ctx.oid) not in response.text and "VERIFICADA" not in response.text


def test_I2_wrong_profile(api):
    ctx = api
    ctx.args["tool"] = replace(ctx.args["tool"], sha256="0" * 64)
    with pytest.raises(CoordinationError, match="RESTORE_RUNTIME_REJECTED"):
        _configure(_app(), ctx)
    assert not ctx.calls


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_I2_admission_interruption(api, monkeypatch, stage):
    ctx = api
    _issue(ctx)
    insert = crud.insert_pending_restore
    reached = []

    def fail(_):
        reached.append(stage)
        raise RuntimeError("invalid-sensitive-marker")

    def intercept(db, **values):
        op = insert(db, **values)
        event.listen(db, stage, fail, once=True)
        return op

    monkeypatch.setattr(crud, "insert_pending_restore", intercept)
    response = _post(ctx)
    assert reached == [stage] and "invalid-sensitive-marker" not in response.text
    if stage == "before_commit":
        assert response.status_code == 503
        with ctx.db() as db:
            assert not db.scalar(select(Op.id_operacion))
            assert db.get(Challenge, ctx.challenge).consumed_at is None
    else:
        assert response.status_code == 200 and response.json()["nueva"] is False
        ctx.oid = UUID(response.json()["id_operacion"])
        ctx.location = response.headers["location"]
        assert _read(ctx)["fase"] == "ADMITIDA" and _blocked(ctx)
        assert _post(ctx).status_code == 200
    _finish(ctx)
    assert not ctx.calls


def test_I2_wrong_destination(api, monkeypatch):
    ctx = api
    monkeypatch.setattr(ctx.lab.cfg, "restore_recovery_expected_database", "incompatible")
    with pytest.raises(RestoreExecutionError, match="INVALID_RECOVERY_CONFIG"):
        _configure(_app(), ctx)
    assert not ctx.calls


AVAILABILITY = "/respaldos/restauraciones/disponibilidad"


def test_I3_disabled(app):
    with TestClient(app) as client:
        response = client.get(AVAILABILITY, headers={"Authorization": "Bearer test"})
        assert response.status_code == 503 and response.json() == {"detail": "RESTORE_DISABLED"}


@pytest.mark.parametrize("case_name", ["ready", "role", "format", "inactive", "expired", "disabled"])
def test_I3_availability(api, case_name):
    headers = api.headers.copy()
    with api.db.begin() as db:
        if case_name == "role":
            db.get(Rol, 1).nombre = "ADMIN_LOCAL"
        elif case_name == "inactive":
            db.get(Usuario, 1).activo = False
        elif case_name == "format":
            db.get(Backup, api.bid).format_version = None
        elif case_name == "expired":
            headers["Authorization"] = "Bearer " + jwt.encode({"sub": "1", "exp": 1}, api.lab.cfg.secret_key)
        elif case_name == "disabled":
            api.service.coordinator.runtime.config.restore_coordinator_enabled = False
    response = api.client.get(AVAILABILITY, headers=headers)
    assert response.status_code == {"role": 403, "inactive": 403, "expired": 401, "disabled": 503}.get(case_name, 200)
    if response.status_code == 200:
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == ([str(api.bid)] if case_name == "ready" else [])
    with api.db() as db:
        assert not db.scalar(select(Challenge.id_confirmacion))
        assert not db.scalar(select(Op.id_operacion))
    assert not api.calls


def test_I3_reload(api):
    _accepted(api)
    _finish(api)
    assert api.client.get(AVAILABILITY, headers=api.headers).json() == []
    assert _read(api)["resultado"] == "VERIFICADA"
    assert api.client.get(api.location).status_code == 401
    assert _read(api)["resultado"] == "VERIFICADA"
    assert len(api.calls) == 1
