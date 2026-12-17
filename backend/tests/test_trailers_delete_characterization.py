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
from app.bootstrap import schema_bootstrap
from app.core.config import settings
from app.crud import crud_bitacora
from app.schemas.audit_context import AuditContext
from app.schemas.bitacora import ActorBitacora
from app.schemas.trailer import TrailerCreate, TrailerUpdate
from app.services.audit_engine import AuditEngine
from app.services.audit_errors import FailureAuditRecordingError
from fastapi import HTTPException
from app.core.security import create_access_token
from app.db.deps import get_db
from app.models.models import (
    ArchivoStorage, AsignacionViaje, CatalogoEstatusViaje, Cliente, Documento,
    BitacoraEvento, EventoOperativoViaje, Mantenimiento, Rol, TipoDocumento, Trailer, Usuario, Viaje,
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
def delete_environment(persistent_test_engine, monkeypatch):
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
    with persistent_test_engine.begin() as connection:
        schema_bootstrap._install_bitacora_immutability(connection)
    monkeypatch.setattr(settings, "audit_enabled", True)
    independent = []

    def independent_factory():
        session = factory()
        independent.append(session)
        return session

    audit_engine = AuditEngine(
        config=SimpleNamespace(audit_enabled=True, audit_max_json_bytes=8192),
        session_factory=independent_factory,
    )
    monkeypatch.setattr(routes_trailers, "_audit_engine", lambda: audit_engine)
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
            audit_engine=audit_engine, independent=independent,
        )
    finally:
        # Reverse insertion order respects dependencies. IDs remain usable even
        # when the endpoint nullifies FK values or deletes the target row.
        # Bitacora rows are append-only and deliberately retained, like Roles.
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


@pytest.fixture
def audit_case(delete_environment):
    env = delete_environment
    trailer_id, actor_id, _ = _prepare(env, "ninguna", None, None)
    with env.factory() as setup:
        trailer = setup.get(Trailer, trailer_id)
        trailer.anio = 2020
        trailer.marca = "private-brand"
        setup.commit()
        actor = setup.get(Usuario, actor_id)
        context = AuditContext(
            request_id=uuid4(), correlation_id=uuid4(),
            actor=ActorBitacora(tipo="USUARIO", usuario_id=actor_id,
                               username_snapshot=actor.username, nombre_snapshot="Synthetic DELETE",
                               rol_snapshot=actor.rol.nombre),
            metodo_http="PUT", ruta_http="/trailers/{trailer_id}",
        )

    def call(operation, db, payload=None):
        if operation == "create":
            return routes_trailers.create_new_trailer(
                TrailerCreate(**(payload or {
                    "numero_economico": env.prefix + "_new", "placas": env.prefix + "_new",
                    "anio": 2024, "poliza_seguro": "private-policy",
                })), db=db, audit_context=context,
            )
        if operation == "update":
            return routes_trailers.update_existing_trailer(
                trailer_id, TrailerUpdate(**({"anio": 2024} if payload is None else payload)),
                db=db, audit_context=context,
            )
        return routes_trailers.delete_existing_trailer(trailer_id, db=db, audit_context=context)

    try:
        yield SimpleNamespace(env=env, trailer_id=trailer_id, actor_id=actor_id, context=context, call=call)
    finally:
        # Also catch an INSERT that committed but whose response was uncertain.
        with env.factory() as reader:
            created = reader.scalar(select(Trailer.id_trailer).where(
                Trailer.numero_economico == env.prefix + "_new",
            ))
        if created is not None:
            env.owned.append((Trailer.__table__, created))


def _audit_rows(case):
    with case.env.factory() as reader:
        return reader.execute(select(BitacoraEvento.__table__).where(
            BitacoraEvento.usuario_id == case.actor_id,
            BitacoraEvento.modulo == "TRAILERS",
        ).order_by(BitacoraEvento.ocurrido_at, BitacoraEvento.id_evento)).mappings().all()


def _business_rows(case):
    with case.env.factory() as reader:
        return reader.execute(select(Trailer.__table__).where(
            Trailer.numero_economico.in_([case.env.prefix, case.env.prefix + "_new"]),
        ).order_by(Trailer.id_trailer)).mappings().all()


@pytest.mark.parametrize("operation,status,action", [
    ("create", 201, "TRAILER_CREADO"), ("update", 200, "TRAILER_ACTUALIZADO"),
    ("delete", 204, "TRAILER_ELIMINADO"),
])
def test_trailer_audit_http_success_one_joint_commit(app, audit_case, monkeypatch, operation, status, action):
    case = audit_case
    commits, captured = [], []
    real_create = crud_bitacora.create_bitacora_evento

    def capture(db, payload):
        assert commits == []
        transaction = db.get_transaction()
        result = real_create(db, payload)
        assert db.get_transaction() is transaction
        # An independent reader must not see the uncommitted event.
        assert _audit_rows(case) == []
        captured.append(result.id_evento)
        return result

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", capture)
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(case.actor_id)})}
    with _http_client(app, case.env, commits=commits) as client:
        if operation == "create":
            response = client.post("/trailers/", headers=headers, json={
                "numero_economico": case.env.prefix + "_new", "placas": case.env.prefix + "_new",
                "poliza_seguro": "private-policy", "anio": 2024,
            })
        elif operation == "update":
            response = client.put(f"/trailers/{case.trailer_id}", headers=headers, json={
                "anio": None, "activo": False, "numero_serie": "private-serial",
            })
        else:
            response = client.delete(f"/trailers/{case.trailer_id}", headers=headers)
    assert response.status_code == status
    assert commits == [True]
    assert case.env.independent == []
    rows = _audit_rows(case)
    assert len(rows) == 1 and rows[0]["id_evento"] == captured[0]
    row = rows[0]
    assert (row["categoria"], row["modulo"], row["entidad_tipo"], row["accion"], row["resultado"]) == (
        "FUNCIONAL", "TRAILERS", "TRAILER", action, "EXITOSO",
    )
    assert row["usuario_id"] == case.actor_id
    assert row["request_id"] is not None
    assert row["correlation_id"] is None
    assert row["error_codigo"] is None and row["error_mensaje"] is None
    payloads = repr((row["valores_anteriores"], row["valores_posteriores"], row["datos_evento"]))
    assert "private-" not in payloads and case.env.prefix not in payloads
    if operation == "create":
        assert row["entidad_id"] == str(response.json()["id_trailer"])
        assert row["valores_anteriores"] is None
        assert row["valores_posteriores"] == {"activo": True, "anio": 2024}
        assert row["datos_evento"] == {"campos_modificados": ["numero_economico", "placas", "poliza_seguro"]}
        assert len(_business_rows(case)) == 2
    elif operation == "update":
        assert row["entidad_id"] == str(case.trailer_id)
        assert row["valores_anteriores"] == {"activo": True, "anio": 2020}
        assert row["valores_posteriores"] == {"activo": False, "anio": None}
        assert row["datos_evento"] == {"campos_modificados": ["numero_serie"]}
        assert _business_rows(case)[0]["numero_serie"] == "private-serial"
    else:
        assert response.content == b"" and _business_rows(case) == []
        assert row["entidad_id"] == str(case.trailer_id)
        assert row["valores_anteriores"] == {"activo": True, "anio": 2020}
        assert row["valores_posteriores"] is None and row["datos_evento"] is None


@pytest.mark.parametrize("payload", [{"marca": "private-new"}, {"marca": None}])
def test_excluded_values_still_produce_update_event(audit_case, payload):
    case = audit_case
    with case.env.factory() as db:
        case.call("update", db, payload)
    rows = _audit_rows(case)
    assert len(rows) == 1
    assert rows[0]["accion"] == "TRAILER_ACTUALIZADO"
    assert rows[0]["valores_anteriores"] == rows[0]["valores_posteriores"] == {}
    assert rows[0]["datos_evento"] == {"campos_modificados": ["marca"]}
    assert _business_rows(case)[0]["marca"] == payload["marca"]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("payload", [{}, {"activo": True}, {"anio": 2020}, {"modelo": None}, {"extra": "private"}])
def test_trailer_noop_without_flush_commit_or_event(audit_case, monkeypatch, enabled, payload):
    case = audit_case
    case.env.audit_engine.enabled = enabled
    before = _business_rows(case)
    monkeypatch.setattr(case.env.audit_engine, "operation", lambda *a, **k: pytest.fail("No-op opened audit"))
    with case.env.factory() as db:
        monkeypatch.setattr(db, "flush", lambda *a, **k: pytest.fail("No-op flushed"))
        monkeypatch.setattr(db, "commit", lambda: pytest.fail("No-op committed"))
        result = case.call("update", db, payload)
        assert result.id_trailer == case.trailer_id
    assert _business_rows(case) == before and _audit_rows(case) == []


def _fail_audit_fk(monkeypatch):
    real_create = crud_bitacora.create_bitacora_evento

    def fail(db, payload):
        return real_create(db, payload.model_copy(update={"evento_relacionado_id": uuid4()}))

    monkeypatch.setattr(crud_bitacora, "create_bitacora_evento", fail)


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_real_audit_failure_rolls_back_trailer(audit_case, monkeypatch, operation):
    case = audit_case
    before = _business_rows(case)
    _fail_audit_fk(monkeypatch)
    with case.env.factory() as db:
        with pytest.raises(HTTPException) as caught:
            case.call(operation, db)
        assert caught.value.status_code == 500
        integrity = caught.value.__cause__.__cause__
        assert isinstance(integrity, IntegrityError)
        assert integrity.orig.sqlstate == "23503"
        assert integrity.orig.diag.table_name == "bitacora_eventos"
        assert db.is_active and not db.in_transaction()
    assert _business_rows(case) == before
    assert _audit_rows(case) == [] and case.env.independent == []


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_trailer_required_disabled_prevents_mutation(audit_case, operation):
    case = audit_case
    case.env.audit_engine.enabled = False
    before = _business_rows(case)
    with case.env.factory() as db:
        with pytest.raises(HTTPException) as caught:
            case.call(operation, db)
        assert caught.value.status_code == 503
        assert caught.value.detail == "La operación requiere auditoría habilitada"
        assert not db.in_transaction()
    assert _business_rows(case) == before and _audit_rows(case) == []


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
@pytest.mark.parametrize("committed", [True, False])
def test_trailer_uncertain_commit_never_emits_failed(audit_case, monkeypatch, operation, committed):
    case = audit_case
    before = _business_rows(case)
    with case.env.factory() as db:
        real_commit = db.commit

        def uncertain():
            if committed:
                real_commit()
            raise RuntimeError("synthetic lost commit acknowledgement")

        monkeypatch.setattr(db, "commit", uncertain)
        with pytest.raises(HTTPException) as caught:
            case.call(operation, db)
        assert caught.value.status_code == 500
        assert caught.value.detail == "No fue posible confirmar la operación de tráiler"
        assert not db.in_transaction()
    rows = _audit_rows(case)
    assert case.env.independent == []
    if committed:
        assert len(rows) == 1 and rows[0]["resultado"] == "EXITOSO"
        assert _business_rows(case) != before
    else:
        assert rows == [] and _business_rows(case) == before


@pytest.mark.parametrize("audit_fails", [False, True])
def test_linked_rejection_independent_persists_or_reports_500(app, audit_case, monkeypatch, audit_fails):
    case = audit_case
    with case.env.factory() as setup:
        case.env.add(setup, Mantenimiento(
            entidad_tipo="TRAILER", id_trailer=case.trailer_id, tipo_mantenimiento="PREVENTIVO",
            estatus="CERRADO", descripcion="private-related-description",
        ))
        setup.commit()
    with case.env.engine.connect() as reader:
        before, _ = _snapshot(reader, case.env, case.trailer_id)
    if audit_fails:
        _fail_audit_fk(monkeypatch)
    with _http_client(app, case.env) as client:
        response = client.delete(f"/trailers/{case.trailer_id}", headers={
            "Authorization": "Bearer " + create_access_token({"sub": str(case.actor_id)}),
        })
    assert len(case.env.independent) == 1
    with case.env.engine.connect() as reader:
        after, _ = _snapshot(reader, case.env, case.trailer_id)
    assert after == before
    rows = _audit_rows(case)
    if audit_fails:
        assert response.status_code == 500
        assert response.json() == {"detail": "No fue posible registrar el rechazo de la operación de tráiler"}
        assert rows == []
    else:
        assert response.status_code == 409 and response.json() == {"detail": CONFLICT}
        assert len(rows) == 1
        row = rows[0]
        assert (row["accion"], row["resultado"], row["error_codigo"]) == (
            "TRAILER_ELIMINADO", "RECHAZADO", "TRAILER_REGISTROS_VINCULADOS",
        )
        assert row["valores_anteriores"] is None and row["valores_posteriores"] is None
        assert row["datos_evento"] is None and row["error_mensaje"] is None


def test_rejection_failure_preserves_engine_exception_contract(audit_case, monkeypatch):
    case = audit_case
    with case.env.factory() as setup:
        case.env.add(setup, Mantenimiento(
            entidad_tipo="TRAILER", id_trailer=case.trailer_id, tipo_mantenimiento="PREVENTIVO",
            estatus="ABIERTO", descripcion="Synthetic",
        ))
        setup.commit()
    _fail_audit_fk(monkeypatch)
    with case.env.factory() as functional:
        with pytest.raises(HTTPException) as caught:
            case.call("delete", functional)
        assert caught.value.status_code == 500
        assert isinstance(caught.value.__cause__, FailureAuditRecordingError)
        assert case.env.independent[0] is not functional
        assert functional.is_active and not functional.in_transaction()
    assert _audit_rows(case) == []


@pytest.mark.parametrize("requested", [2020, 2021])
def test_locked_update_refreshes_preloaded_values_before_noop(audit_case, requested):
    case = audit_case
    with case.env.factory() as functional:
        stale = functional.get(Trailer, case.trailer_id)
        assert stale.anio == 2020
        with case.env.factory() as other:
            other.get(Trailer, case.trailer_id).anio = 2021
            other.commit()
        assert stale.anio == 2020
        result = case.call("update", functional, {"anio": requested})
        assert result.anio == requested
    rows = _audit_rows(case)
    if requested == 2021:
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0]["valores_anteriores"] == {"anio": 2021}
        assert rows[0]["valores_posteriores"] == {"anio": 2020}


def test_activation_and_deactivation_are_updates(audit_case):
    case = audit_case
    for active in (False, True):
        with case.env.factory() as db:
            case.call("update", db, {"activo": active})
        assert _business_rows(case)[0]["activo"] is active
    rows = _audit_rows(case)
    assert len(rows) == 2
    assert all(row["accion"] == "TRAILER_ACTUALIZADO" for row in rows)
    assert [(row["valores_anteriores"], row["valores_posteriores"]) for row in rows] == [
        ({"activo": True}, {"activo": False}), ({"activo": False}, {"activo": True}),
    ]


@pytest.mark.parametrize("field", ["numero_economico", "placas", "activo"])
def test_explicit_null_not_null_is_not_noop_or_failed_event(audit_case, field):
    case = audit_case
    before = _business_rows(case)
    with case.env.factory() as db:
        with pytest.raises(HTTPException) as caught:
            case.call("update", db, {field: None})
        assert caught.value.status_code == 500
        assert caught.value.__cause__.orig.sqlstate == "23502"
        assert caught.value.__cause__.orig.diag.column_name == field
    assert _business_rows(case) == before and _audit_rows(case) == []


@pytest.mark.parametrize("enabled", [True, False])
def test_http_exclusions_have_no_events(app, audit_case, monkeypatch, enabled):
    case = audit_case
    case.env.audit_engine.enabled = enabled
    monkeypatch.setattr(settings, "audit_enabled", enabled)
    with case.env.factory() as setup:
        duplicate_id = case.env.add(setup, Trailer(
            numero_economico=case.env.prefix + "_duplicate", placas=case.env.prefix + "_duplicate",
        ))
        setup.commit()
    before = _business_rows(case)
    headers = {"Authorization": "Bearer " + create_access_token({"sub": str(case.actor_id)})}
    with _http_client(app, case.env) as client:
        assert client.get("/trailers/", headers=headers).status_code == 200
        assert client.get(f"/trailers/{case.trailer_id}", headers=headers).status_code == 200
        assert client.put(f"/trailers/{case.trailer_id}", headers=headers, json={}).status_code == 200
        assert client.post("/trailers/", headers=headers, json={
            "numero_economico": case.env.prefix, "placas": "another",
        }).status_code == 400
        assert client.post("/trailers/", headers=headers, json={
            "numero_economico": "another", "placas": case.env.prefix,
        }).status_code == 400
        for field in ("numero_economico", "placas"):
            assert client.put(f"/trailers/{case.trailer_id}", headers=headers, json={
                field: case.env.prefix + "_duplicate",
            }).status_code == 400
        assert client.post("/trailers/", headers=headers, json={}).status_code == 422
        assert client.put(f"/trailers/{case.trailer_id}", headers=headers, json={"anio": "invalid"}).status_code == 422
        for method in (client.put, client.delete):
            kwargs = {"json": {"activo": False}} if method == client.put else {}
            response = method("/trailers/-1", headers=headers, **kwargs)
            assert response.status_code == 404
            assert response.json() == {"detail": "Trailer no encontrado"}
        assert client.delete(f"/trailers/{case.trailer_id}").status_code == 401
        with case.env.factory() as setup:
            setup.get(Usuario, case.actor_id).activo = False
            setup.commit()
        assert client.delete(f"/trailers/{case.trailer_id}", headers=headers).status_code == 403
        with case.env.factory() as setup:
            actor = setup.get(Usuario, case.actor_id)
            actor.activo = True
            actor.rol.nombre = "CUSTOM_" + uuid4().hex
            setup.commit()
        for method, url, kwargs in (
            (client.post, "/trailers/", {"json": {"numero_economico": "x", "placas": "y"}}),
            (client.put, f"/trailers/{case.trailer_id}", {"json": {"activo": False}}),
            (client.delete, f"/trailers/{case.trailer_id}", {}),
        ):
            assert method(url, headers=headers, **kwargs).status_code == 403
    assert duplicate_id != case.trailer_id
    assert _business_rows(case) == before and _audit_rows(case) == []


def test_disabled_linked_rejection_preserves_roles_convention(app, audit_case, monkeypatch):
    case = audit_case
    case.env.audit_engine.enabled = False
    monkeypatch.setattr(settings, "audit_enabled", False)
    with case.env.factory() as setup:
        case.env.add(setup, Mantenimiento(
            entidad_tipo="TRAILER", id_trailer=case.trailer_id, tipo_mantenimiento="PREVENTIVO",
            estatus="CANCELADO", descripcion="Synthetic",
        ))
        setup.commit()
    before = _business_rows(case)
    with _http_client(app, case.env) as client:
        response = client.delete(f"/trailers/{case.trailer_id}", headers={
            "Authorization": "Bearer " + create_access_token({"sub": str(case.actor_id)}),
        })
    assert response.status_code == 409 and response.json() == {"detail": CONFLICT}
    assert _business_rows(case) == before and _audit_rows(case) == []
    assert case.env.independent == []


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
