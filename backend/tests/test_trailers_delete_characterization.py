"""Fixed DELETE regressions following the 16 characterized PostgreSQL cases.

Uses persistent_test_engine and app from conftest, but NOT db_session: that
fixture's outer transaction/savepoints cannot prove visibility of a root commit.
Setup and HTTP use Engine-bound root Sessions. A held, independent connection
reads before/after in separate Sessions and transactions. Backend PIDs prove it
is not the request connection. No production CRUD/auth/mapping is replaced.

The JSON diagnostic is printed with capture disabled, even on a passing run.
Only the unreferenced case may delete; every reference must remain unchanged.
Core DELETE statements below are ONLY bounded fixture cleanup, never evidence
of the endpoint's ORM behavior. Shared catalog rows are never modified/deleted.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api import routes_trailers
from app.core.security import create_access_token
from app.db.deps import get_db
from app.models.models import (
    ArchivoStorage, AsignacionViaje, CatalogoEstatusViaje, Cliente, Documento,
    EventoOperativoViaje, Mantenimiento, Rol, TipoDocumento, Trailer, Usuario, Viaje,
)


RELATIONS = {
    "viajes": (Viaje, "id_trailer_actual"),
    "asignaciones_viaje": (AsignacionViaje, "id_trailer"),
    "eventos_operativos_viaje": (EventoOperativoViaje, "id_trailer"),
    "documentos": (Documento, "id_trailer"),
    "mantenimientos": (Mantenimiento, "id_trailer"),
}
CONFLICT = "No se puede eliminar el tráiler porque tiene registros vinculados"
BLOCKERS = [
    ("documento_activo", True, None),
    ("documento_inactivo", False, None),
    *[("mantenimiento_" + state.lower(), None, state)
      for state in ("ABIERTO", "EN_PROCESO", "CERRADO", "CANCELADO")],
]
CASES = [
    pytest.param("ninguna", None, None, id="sin_relaciones"),
    pytest.param("viaje", None, None, id="solo_viaje_activo"),
    pytest.param("asignacion", None, None, id="solo_asignacion_historica"),
    pytest.param("evento", None, None, id="solo_evento_operativo"),
    *[pytest.param("ninguna", active, state, id=name)
      for name, active, state in BLOCKERS],
    *[pytest.param("mixto", active, state, id="historial_y_" + name)
      for name, active, state in BLOCKERS],
]


@pytest.fixture
def delete_environment(persistent_test_engine):
    """Track exact owned PKs, including when setup or an assertion fails."""
    with persistent_test_engine.connect() as connection:
        version = int(connection.exec_driver_sql("SHOW server_version_num").scalar_one())
        assert 160000 <= version < 170000
        assert connection.get_isolation_level() == "READ COMMITTED"
        foreign_keys = connection.execute(text(
            "SELECT n.nspname, t.relname, a.attname, c.conname, c.confdeltype, "
            "c.condeferrable, c.convalidated, cardinality(c.conkey) AS child_columns, "
            "cardinality(c.confkey) AS parent_columns, p.attname AS parent_column "
            "FROM pg_catalog.pg_constraint c "
            "JOIN pg_catalog.pg_class t ON t.oid = c.conrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
            "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "JOIN pg_catalog.pg_attribute p ON p.attrelid = c.confrelid AND p.attnum = c.confkey[1] "
            "WHERE c.contype = 'f' AND c.confrelid = 'public.trailers'::regclass"
        )).mappings().all()
        assert len(foreign_keys) == 5
        assert {(fk["nspname"], fk["relname"], fk["attname"]) for fk in foreign_keys} == {
            ("public", name, column) for name, (_, column) in RELATIONS.items()
        }
        for fk in foreign_keys:
            assert fk["confdeltype"] == "a", dict(fk)  # NO ACTION, never CASCADE/SET NULL
            assert fk["condeferrable"] is False
            assert fk["convalidated"] is True
            assert fk["child_columns"] == fk["parent_columns"] == 1
            assert fk["parent_column"] == "id_trailer"
    factory = sessionmaker(bind=persistent_test_engine, autoflush=False)
    owned = []

    def add(session, obj):
        session.add(obj)
        session.flush()
        table = obj.__table__
        pk = next(iter(table.primary_key.columns))
        identifier = getattr(obj, pk.name)
        owned.append((table, identifier))
        return identifier

    try:
        yield SimpleNamespace(
            engine=persistent_test_engine, factory=factory, add=add,
            owned=owned, prefix="td_" + uuid4().hex, foreign_keys=foreign_keys,
        )
    finally:
        # Reverse insertion order respects dependencies. IDs remain usable even
        # when the endpoint nullifies FK values or deletes the target row.
        with persistent_test_engine.begin() as cleanup:
            for table, identifier in reversed(owned):
                pk = next(iter(table.primary_key.columns))
                cleanup.execute(table.delete().where(pk == identifier))


def _prepare(env, relation, document_active, maintenance_state, role_name=None):
    with env.factory() as db:
        role_name = role_name or "ADMIN_" + uuid4().hex
        role = db.execute(select(Rol).where(Rol.nombre == role_name)).scalar_one_or_none()
        if role is None:
            role = Rol(nombre=role_name, descripcion="Synthetic DELETE actor")
            env.add(db, role)
        actor = Usuario(
            username=env.prefix, password_hash="not-used-for-token-auth",
            nombre="Synthetic", apellido="DELETE", activo=True, id_rol=role.id_rol,
        )
        actor_id = env.add(db, actor)
        trailer_id = env.add(db, Trailer(numero_economico=env.prefix, placas=env.prefix))
        expected = {name: [] for name in RELATIONS}

        if relation != "ninguna":
            # Reuse a canonical state read-only, or own precisely the row added.
            state = db.execute(select(CatalogoEstatusViaje).where(
                CatalogoEstatusViaje.clave == "ASIGNADO",
            )).scalar_one_or_none()
            if state is None:
                state = CatalogoEstatusViaje(
                    clave="ASIGNADO", nombre="Asignado", es_terminal=False,
                )
                env.add(db, state)
            assert state.es_terminal is False
            client_id = env.add(db, Cliente(nombre_razon_social=env.prefix))
            linked = relation in ("viaje", "mixto")
            trip_id = env.add(db, Viaje(
                folio=env.prefix, id_cliente=client_id,
                lugar_inicio="Synthetic origin", lugar_destino="Synthetic destination",
                id_estatus_actual=state.id_estatus,
                id_trailer_actual=trailer_id if linked else None,
            ))
            if linked:
                expected["viajes"] = [trip_id]
            if relation in ("asignacion", "mixto"):
                expected["asignaciones_viaje"] = [env.add(db, AsignacionViaje(
                    id_viaje=trip_id, id_trailer=trailer_id, activo=False,
                    fecha_fin_asignacion=datetime(2026, 1, 2),
                    fecha_asignacion=datetime(2026, 1, 1),
                ))]
            if relation in ("evento", "mixto"):
                expected["eventos_operativos_viaje"] = [env.add(db, EventoOperativoViaje(
                    id_viaje=trip_id, id_trailer=trailer_id,
                    tipo_evento="INICIO_VIAJE", ubicacion="Synthetic location",
                ))]

        if document_active is not None:
            type_id = env.add(db, TipoDocumento(nombre=env.prefix, aplica_a="TRAILER"))
            file_id = env.add(db, ArchivoStorage(
                proveedor="LOCAL_TEST", bucket="test-trailers-delete", file_key=env.prefix,
            ))
            expected["documentos"] = [env.add(db, Documento(
                id_trailer=trailer_id, id_tipo_documento=type_id, id_archivo=file_id,
                activo=document_active, estatus="VIGENTE" if document_active else "INACTIVO",
            ))]
        if maintenance_state is not None:
            expected["mantenimientos"] = [env.add(db, Mantenimiento(
                entidad_tipo="TRAILER", id_trailer=trailer_id,
                tipo_mantenimiento="PREVENTIVO", estatus=maintenance_state,
                descripcion="Synthetic DELETE characterization",
                fecha_fin=(datetime(2026, 1, 2)
                           if maintenance_state in ("CERRADO", "CANCELADO") else None),
            ))]
        db.commit()
    return trailer_id, actor_id, expected


def _snapshot(connection, env, trailer_id):
    # Each call creates and closes its own transaction and Session; no identity
    # map or external savepoint is reused from setup or the request.
    assert not connection.in_transaction()
    with Session(bind=connection, autoflush=False) as reader:
        rows = {}
        for table, identifier in env.owned:
            pk = next(iter(table.primary_key.columns))
            row = reader.execute(select(table).where(pk == identifier)).mappings().one_or_none()
            fk_name = RELATIONS[table.name][1] if table.name in RELATIONS else None
            rows[f"{table.name}:{identifier}"] = {
                "exists": row is not None,
                "fk_column": fk_name,
                "fk_value": row[fk_name] if row is not None and fk_name else None,
                "row": dict(row) if row is not None else None,
            }
        references = {}
        for name, (model, fk_name) in RELATIONS.items():
            pk = next(iter(model.__table__.primary_key.columns))
            references[name] = list(reader.execute(
                select(pk).where(getattr(model, fk_name) == trailer_id).order_by(pk),
            ).scalars())
        pid = reader.execute(text("SELECT pg_backend_pid()")).scalar_one()
    assert not connection.in_transaction()
    return {"rows": rows, "references": references}, pid


@pytest.mark.parametrize("relation,document_active,maintenance_state", CASES)
def test_delete_trailer_regression(
    app, delete_environment, relation, document_active, maintenance_state, capsys, request,
):
    env = delete_environment
    trailer_id, actor_id, expected = _prepare(
        env, relation, document_active, maintenance_state,
    )
    errors, transactions, request_pids = [], [], []
    marker = object()

    def observe_error(context):
        # Observe only this request connection. Returning None leaves SQLAlchemy
        # exception propagation and the route's rollback behavior untouched.
        if context.connection is None or context.connection.info.get("trailer_delete_case") is not marker:
            return
        original = context.original_exception
        diag = getattr(original, "diag", None)
        errors.append({
            "sqlstate": getattr(original, "sqlstate", None),
            "integrity_error": isinstance(context.sqlalchemy_exception, IntegrityError),
            **{name: getattr(diag, name, None) for name in (
                "schema_name", "table_name", "column_name", "constraint_name",
                "datatype_name", "severity", "message_primary", "message_detail",
            )},
        })

    def override_db():
        with env.factory() as db:
            event.listen(db, "after_commit", lambda session: transactions.append("commit"))
            event.listen(db, "after_rollback", lambda session: transactions.append("rollback"))
            connection = db.connection()
            connection_info = connection.info
            connection_info["trailer_delete_case"] = marker
            try:
                request_pids.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
                yield db
            finally:
                # The connection can have been returned to the pool by commit;
                # use the info dict retained before that happened.
                connection_info.pop("trailer_delete_case", None)

    # Keep one physical connection checked out throughout the HTTP request.
    # Closing the before Session ends its read transaction, not this connection.
    with env.engine.connect() as reader_connection:
        before, reader_pid = _snapshot(reader_connection, env, trailer_id)
        assert before["references"] == expected
        assert all(item["exists"] is True for item in before["rows"].values())
        for name, ids in expected.items():
            for identifier in ids:
                item = before["rows"][f"{name}:{identifier}"]
                assert item["fk_value"] == trailer_id
        for item in before["rows"].values():
            if item["fk_column"] == "id_trailer_actual" and not expected["viajes"]:
                assert item["fk_value"] is None
            if item["row"] and "fecha_fin_asignacion" in item["row"]:
                assert item["row"]["activo"] is False
                assert item["row"]["fecha_fin_asignacion"] == datetime(2026, 1, 2)
        if document_active is not None:
            doc = before["rows"][f"documentos:{expected['documentos'][0]}"]["row"]
            assert doc["activo"] is document_active
            assert doc["estatus"] == ("VIGENTE" if document_active else "INACTIVO")
            assert (doc["id_operador"], doc["id_caja"], doc["id_viaje"]) == (None, None, None)
        if maintenance_state is not None:
            maintenance = before["rows"][f"mantenimientos:{expected['mantenimientos'][0]}"]["row"]
            assert maintenance["estatus"] == maintenance_state
            assert maintenance["entidad_tipo"] == "TRAILER"
            assert maintenance["id_caja"] is None

        previous_overrides = app.dependency_overrides.copy()
        app.dependency_overrides[get_db] = override_db
        event.listen(env.engine, "handle_error", observe_error)
        try:
            token = create_access_token({"sub": str(actor_id)})
            # The shared app fixture clears production startup callbacks.
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.delete(
                    f"/trailers/{trailer_id}", headers={"Authorization": f"Bearer {token}"},
                )
        finally:
            event.remove(env.engine, "handle_error", observe_error)
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
        after, after_pid = _snapshot(reader_connection, env, trailer_id)

    diagnostic = {
        "case": request.node.name, "http_status": response.status_code,
        "http_body": response.text, "trailer_id": trailer_id,
        "reader_pid": reader_pid, "after_reader_pid": after_pid,
        "request_pids": request_pids, "session_events": transactions,
        "postgresql_errors": errors, "before": before, "after": after,
    }
    with capsys.disabled():
        print("\nTRAILER_DELETE_CHARACTERIZATION " + json.dumps(
            diagnostic, ensure_ascii=False, default=str, sort_keys=True,
        ), flush=True)

    assert len(request_pids) == 1
    assert reader_pid == after_pid
    assert request_pids[0] != reader_pid
    assert errors == []  # Existing references must be detected before DELETE.
    if any(expected.values()):
        assert response.status_code == 409
        assert response.json() == {"detail": CONFLICT}
        assert transactions == ["rollback"]
        assert after == before  # Every owned row, every original FK, every column.
    else:
        assert response.status_code == 204
        assert response.content == b""
        assert transactions == ["commit"]
        assert after["rows"][f"trailers:{trailer_id}"]["exists"] is False
        assert after["references"] == {name: [] for name in RELATIONS}
        for key in before["rows"]:
            if key != f"trailers:{trailer_id}":
                assert after["rows"][key] == before["rows"][key]


def _timeouts(db):
    db.execute(text("SET LOCAL lock_timeout = '12s'"))
    db.execute(text("SET LOCAL statement_timeout = '15s'"))


@contextmanager
def _http_client(app, env, pids=None, ready=None, commits=None):
    def database():
        with env.factory() as db:
            _timeouts(db)
            if commits is not None:
                event.listen(db, "after_commit", lambda session: commits.append(True))
            if pids is not None:
                pids["delete"] = db.scalar(text("SELECT pg_backend_pid()"))
            if ready is not None:
                ready.set()
            yield db

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = database
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


@pytest.mark.parametrize("role", ["ADMIN", "ADMIN_DELETE_TEST"])
def test_delete_admin_permissions_and_missing_404(app, delete_environment, role):
    env = delete_environment
    trailer_id, actor_id, _ = _prepare(env, "ninguna", None, None, role_name=role)
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(actor_id)})}
    commits = []
    with _http_client(app, env, commits=commits) as client:
        response = client.delete(f"/trailers/{trailer_id}", headers=headers)
        assert response.status_code == 204
        assert response.content == b""
        assert commits == [True]
        with env.engine.connect() as reader:
            after, _ = _snapshot(reader, env, trailer_id)
        assert after["rows"][f"trailers:{trailer_id}"]["exists"] is False
        response = client.delete(f"/trailers/{trailer_id}", headers=headers)
        assert response.status_code == 404
        assert response.json() == {"detail": "Trailer no encontrado"}
        assert commits == [True]  # No second confirmation on 404.


@pytest.mark.parametrize("failure", ["unexpected", "unclassified_integrity"])
def test_delete_unexpected_error_rolls_back_without_business_attribution(
    app, delete_environment, monkeypatch, failure,
):
    env = delete_environment
    trailer_id, actor_id, _ = _prepare(env, "ninguna", None, None)
    with env.engine.connect() as reader:
        before, _ = _snapshot(reader, env, trailer_id)
    real_delete = routes_trailers.delete_trailer

    def fail_after_delete(db, trailer):
        real_delete(db, trailer)  # A real DELETE must be rolled back.
        if failure == "unclassified_integrity":
            raise IntegrityError("synthetic unexpected integrity error", {}, Exception("synthetic"))
        raise RuntimeError("synthetic unexpected failure")

    monkeypatch.setattr(routes_trailers, "delete_trailer", fail_after_delete)
    commits = []
    with _http_client(app, env, commits=commits) as client:
        response = client.delete(f"/trailers/{trailer_id}", headers={
            "Authorization": "Bearer " + create_access_token({"sub": str(actor_id)}),
        })
    assert response.status_code == 500
    assert CONFLICT not in response.text
    assert commits == []
    with env.engine.connect() as reader:
        after, _ = _snapshot(reader, env, trailer_id)
    assert after == before


def _await_database_block(env, blocked_pid, blocker_pid):
    """Synchronize on PostgreSQL's actual lock graph, not elapsed sleeps."""
    deadline = monotonic() + 8
    last = []
    with env.engine.connect() as observer:
        while monotonic() < deadline:
            last = observer.execute(
                text("SELECT pg_blocking_pids(:pid)"), {"pid": blocked_pid},
            ).scalar_one()
            observer.rollback()
            if blocker_pid in last:
                return
    pytest.fail(f"No observed lock: blocked={blocked_pid}, expected blocker={blocker_pid}, actual={last}")


@pytest.mark.parametrize("relation_name", list(RELATIONS))
@pytest.mark.parametrize("winner", ["reference", "delete"])
def test_delete_and_fk_write_serialize(
    app, delete_environment, monkeypatch, relation_name, winner,
):
    env = delete_environment
    # Insert target FIRST so reverse-order cleanup removes children before it,
    # including a reference successfully moved here by the competing writer.
    with env.factory() as setup:
        target_id = env.add(setup, Trailer(
            numero_economico=env.prefix + "_target", placas=env.prefix + "_target",
        ))
        setup.commit()
    source_id, actor_id, references = _prepare(env, "mixto", True, "ABIERTO")
    model, fk_column = RELATIONS[relation_name]
    child_id = references[relation_name][0]
    child_key = f"{relation_name}:{child_id}"
    with env.engine.connect() as reader:
        before, _ = _snapshot(reader, env, target_id)
    assert before["references"] == {name: [] for name in RELATIONS}
    assert before["rows"][child_key]["fk_value"] == source_id

    writer_ready, delete_ready, parent_locked, release = Event(), Event(), Event(), Event()
    pids, commits = {}, []
    real_lock = routes_trailers.get_trailer_by_id_for_update

    def pause_after_real_lock(db, trailer_id):
        trailer = real_lock(db, trailer_id)
        assert trailer is not None
        if winner == "delete":
            parent_locked.set()
            assert release.wait(10), "Timed out holding the real Trailer FOR UPDATE lock"
        return trailer

    monkeypatch.setattr(routes_trailers, "get_trailer_by_id_for_update", pause_after_real_lock)

    def write_reference():
        with env.factory() as db:
            _timeouts(db)
            pids["writer"] = db.scalar(text("SELECT pg_backend_pid()"))
            child = db.get(model, child_id)
            assert getattr(child, fk_column) == source_id
            setattr(child, fk_column, target_id)
            if winner == "delete":
                writer_ready.set()  # The FK statement will block behind FOR UPDATE.
            try:
                db.flush()  # Real UPDATE + immediate PostgreSQL FK KEY SHARE check.
                if winner == "reference":
                    writer_ready.set()  # KEY SHARE is held until commit below.
                    assert release.wait(10), "Timed out holding the writer FK lock"
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                diag = exc.orig.diag
                return {
                    "committed": False, "sqlstate": exc.orig.sqlstate,
                    "schema": diag.schema_name, "table": diag.table_name,
                    "constraint": diag.constraint_name,
                }
        with env.engine.connect() as reader:
            confirmed, _ = _snapshot(reader, env, target_id)
        return {"committed": True, "snapshot": confirmed}

    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(actor_id)})}
    with _http_client(app, env, pids=pids, ready=delete_ready, commits=commits) as client:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                if winner == "reference":
                    writer_future = pool.submit(write_reference)
                    assert writer_ready.wait(10), "Writer did not acquire its FK lock"
                    delete_future = pool.submit(client.delete, f"/trailers/{target_id}", headers=headers)
                    assert delete_ready.wait(10), "DELETE request did not open its Session"
                    _await_database_block(env, pids["delete"], pids["writer"])
                else:
                    delete_future = pool.submit(client.delete, f"/trailers/{target_id}", headers=headers)
                    assert parent_locked.wait(10), "DELETE did not acquire FOR UPDATE"
                    writer_future = pool.submit(write_reference)
                    assert writer_ready.wait(10), "Writer did not attempt its FK change"
                    _await_database_block(env, pids["writer"], pids["delete"])
            finally:
                release.set()  # Always unblock workers, also on assertion failure.
            response = delete_future.result(timeout=20)
            written = writer_future.result(timeout=20)

    assert pids["writer"] != pids["delete"]
    with env.engine.connect() as reader:
        after, _ = _snapshot(reader, env, target_id)
    if winner == "reference":
        assert written["committed"] is True
        assert response.status_code == 409
        assert response.json() == {"detail": CONFLICT}
        assert commits == []
        assert after == written["snapshot"]
        assert after["rows"][f"trailers:{target_id}"] == before["rows"][f"trailers:{target_id}"]
        assert after["rows"][child_key]["fk_value"] == target_id
    else:
        assert response.status_code == 204
        assert response.content == b""
        assert commits == [True]
        assert written["committed"] is False
        assert written["sqlstate"] == "23503"
        verified_fk = next(fk for fk in env.foreign_keys if fk["relname"] == relation_name)
        assert (written["schema"], written["table"], written["constraint"]) == (
            "public", relation_name, verified_fk["conname"],
        )
        assert after["rows"][f"trailers:{target_id}"]["exists"] is False
        assert after["references"] == {name: [] for name in RELATIONS}
        for key in before["rows"]:
            if key != f"trailers:{target_id}":
                assert after["rows"][key] == before["rows"][key]
