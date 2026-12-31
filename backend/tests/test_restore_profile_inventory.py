"""H2.1: caracterización voluntaria en db_test. Nunca conecta a un destino."""
from dataclasses import replace
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.bootstrap import schema_bootstrap
from app.core.config import settings
from app.db.base import Base
from app.models import models as model
from app.services import backup_service as backup, restore_service
import restore_profile_inventory as profile


def _seed(db):
    def add(cls, **fields):
        obj = cls(**fields)
        db.add(obj)
        db.flush()
        return obj

    role = add(model.Rol, nombre="OPERADOR")
    user = add(model.Usuario, username="h21", nombre="Prueba", apellido="Ñ",
               password_hash="inutilizable", id_rol=role.id_rol)
    operator = add(model.Operador, id_usuario=user.id_usuario, alias="Ángel")
    truck = add(model.Trailer, numero_economico="T01", placas="TEST-01")
    box = add(model.Caja, placas="TEST-02")
    client = add(model.Cliente, nombre_razon_social="México\tA\nB;\\N")
    initial = add(model.CatalogoEstatusViaje, clave="INICIO", nombre="Inicio")
    final = add(model.CatalogoEstatusViaje, clave="FIN", nombre="Fin", es_terminal=True)
    add(model.TransicionEstatusViaje, id_estatus_origen=initial.id_estatus, id_estatus_destino=final.id_estatus)
    trip = add(model.Viaje, folio="H-21", id_cliente=client.id_cliente, lugar_inicio="A",
               lugar_destino="B", id_estatus_actual=initial.id_estatus, lugar_inicio_latitud=19.4326)
    vid = trip.id_viaje
    add(model.HistorialEstatusViaje, id_viaje=vid, id_estatus=initial.id_estatus, comentario="")
    add(model.AsignacionViaje, id_viaje=vid, id_operador=operator.id_operador,
        id_trailer=truck.id_trailer, id_caja=box.id_caja)
    add(model.EventoOperativoViaje, id_viaje=vid, tipo_evento="SALIDA", ubicacion="Punto A")
    file = add(model.ArchivoStorage, bucket="sintetico", file_key="h21/test", id_viaje=vid)
    fid = file.id_archivo
    doc = add(model.TipoDocumento, nombre="Prueba", aplica_a="VIAJE")
    add(model.Documento, id_tipo_documento=doc.id_tipo_documento, id_viaje=vid, id_archivo=fid)
    evidence = add(model.TipoEvidencia, nombre="Entrega")
    add(model.Evidencia, id_viaje=vid, id_tipo_evidencia=evidence.id_tipo_evidencia, id_archivo=fid)
    maintenance = add(model.Mantenimiento, entidad_tipo="TRAILER", id_trailer=truck.id_trailer,
                      tipo_mantenimiento="PREVENTIVO", descripcion="Control")
    mid = maintenance.id_mantenimiento
    item = add(model.MantenimientoChecklistItem, id_mantenimiento=mid, nombre="Frenos")
    add(model.MantenimientoChecklistEvidencia, id_item=item.id_item, id_archivo=fid)
    add(model.MantenimientoArchivo, id_mantenimiento=mid, id_archivo=fid, tipo_archivo="FOTO")
    add(model.Alerta, tipo_alerta="PRUEBA", entidad_tipo="VIAJE", entidad_id=vid, mensaje="Aviso", nivel="INFO")
    add(model.TelegramDestinatario, nombre="Prueba", chat_id="0")
    add(model.PushSubscription, id_usuario=user.id_usuario, endpoint="https://example.invalid/",
        p256dh="sintetico", auth="sintetico")
    issue = add(model.Incidencia, id_viaje=vid, tipo_incidencia="PRUEBA", descripcion="Texto\n\\.\n")
    add(model.IncidenciaArchivo, id_incidencia=issue.id_incidencia, id_archivo=fid)
    add(model.BitacoraEvento, id_evento=uuid4(), categoria="FUNCIONAL", actor_tipo="SISTEMA",
        modulo="PRUEBA", accion="CREAR", resultado="EXITOSO", correlation_id=uuid4(),
        datos_evento={"texto": "ñ", "activo": True, "nulo": None}, schema_version=1)
    db.connection().exec_driver_sql("SELECT setval('public.clientes_id_cliente_seq',41,true)")


@pytest.fixture
def h21_origin(persistent_test_engine, monkeypatch):
    url = persistent_test_engine.url
    assert os.environ["APP_ENV"] == "test"
    assert (url.host, url.database, url.username) == ("db_test", "logistica_test", "logistica_test_user")
    assert not any(key.startswith("PG") and val for key, val in os.environ.items())
    name = "h21_" + uuid4().hex
    with persistent_test_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        backup.get_postgres_server_version(admin)
        admin.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            source = create_engine(url.set(database=name))
            try:
                with source.begin() as conn:
                    assert conn.exec_driver_sql("SELECT current_database()").scalar_one() == name
                    conn.exec_driver_sql("CREATE SCHEMA control_respaldo")
                    Base.metadata.create_all(bind=conn)
                    orm = profile.catalog(conn)
                monkeypatch.setattr(schema_bootstrap, "engine", source)
                schema_bootstrap.run_schema_bootstrap()
                yield source, orm
            finally:
                source.dispose()
        finally:
            admin.exec_driver_sql(f'DROP DATABASE "{name}"')


def _counts(conn, inventory):
    return {row["name"]: row["row_count"] for row in backup.count_public_tables(conn, inventory)}


def _reference(source, tmp_path):
    pg_dump, pg_restore = backup.validate_postgresql_tools()
    cfg = settings.model_copy(update={
        "database_url": source.url.render_as_string(hide_password=False),
        "backup_temp_dir": tmp_path / "work", "backup_storage_dir": tmp_path / "storage",
    })
    # Referencia vacía del código de confianza, antes de crear el paquete candidato.
    reference = tmp_path / "reference.custom"
    args, env = backup._connection_parameters(cfg.database_url)
    with source.connect() as conn:
        snapshot = backup.export_snapshot(conn)
        observed = profile.catalog(conn)
        declarations = profile.declarations(conn, Base.metadata, observed)
        inventory = backup._load_inventory(conn)
        empty = _counts(conn, inventory)
        assert len(empty) == 27 and not any(empty.values())
        assert conn.exec_driver_sql("SELECT to_regclass('control_respaldo.respaldos') IS NOT NULL").scalar_one()
        baseline = profile.sequence_states(conn, observed)
        backup._run_pg_dump(pg_dump, connection_args=args, environment=env,
                            snapshot_id=snapshot, dump_path=reference)
    trusted = profile.characterize(pg_restore.executable, reference, inventory, observed, empty, baseline)
    return trusted, cfg, inventory, observed, declarations, empty, baseline, pg_dump, pg_restore


@pytest.mark.skipif(os.getenv("RUN_H21_INVENTORY") != "1", reason="Requiere origen efímero H2.1 en db_test")
def test_H21_real_inventory(h21_origin, tmp_path):
    source, orm = h21_origin
    trusted, cfg, inventory, observed, declarations, empty, baseline, pg_dump, pg_restore = _reference(source, tmp_path)
    # Control negativo local y reversible. Los nombres y conteos permanecen idénticos.
    with source.connect() as conn:
        conn.exec_driver_sql("ALTER TABLE public.clientes ALTER COLUMN nombre_razon_social DROP NOT NULL")
        altered = profile.catalog(conn)
        assert _counts(conn, inventory) == empty
        assert [c[:3] for c in altered["columns"]] == [c[:3] for c in observed["columns"]]
        with pytest.raises(ValueError, match="PERFIL_NO_AUTORIZADO"):
            trusted.verify(replace(trusted, catalog_json=json.dumps(altered, sort_keys=True)))
        conn.rollback()
    with Session(source) as db, db.begin():
        _seed(db)
    with Session(source) as db:
        generated = backup.generate_logical_backup(
            db, trigger="MANUAL", application_version="h21", database_engine=source, config=cfg,
        )
    with Session(source) as reader:
        record = reader.get(model.RespaldoControl, generated.backup_id)
        assert record.estado == "DISPONIBLE" and record.sha256 == generated.package_sha256
        stored_version = record.format_version
        stored_manifest = record.manifest_json
        assert type(stored_version) is int and type(stored_manifest["format_version"]) is int
        assert stored_manifest == generated.manifest
    with source.connect() as conn:
        current = profile.catalog(conn)
        counts = _counts(conn, inventory)
        states = profile.sequence_states(conn, current)
    assert all(counts.values()) and states["clientes_id_cliente_seq"] == (41, True)
    with restore_service.prepare_restore_package(
        package_path=generated.package_path, expected_sha256=generated.package_sha256,
        temp_root=cfg.backup_temp_dir, pg_restore_executable=pg_restore.executable,
        inventory=inventory, limits=backup._package_limits(cfg),
    ) as prepared:
        manifest = prepared.manifest
        assert manifest["backup_id"] == str(generated.backup_id)
        assert manifest["scope"]["backup_control_tables"] is False
        assert manifest["tables"] == [{"schema": "public", "name": k, "row_count": counts[k]}
                                      for k in sorted(counts)]
        candidate = profile.characterize(pg_restore.executable, prepared.database_dump_path,
                                         inventory, current, counts, states)
    report = {
        "version": trusted.version, "pg_dump": pg_dump.version, "pg_restore": pg_restore.version,
        "orm": declarations, "catalog": current, "toc": candidate.toc,
        "bootstrap_delta": {
            key: {"added": [r for r in observed[key] if r not in orm[key]],
                  "removed": [r for r in orm[key] if r not in observed[key]]}
            for key in observed if observed[key] != orm[key]
        },
        "reference": trusted.fingerprints(), "candidate": candidate.fingerprints(),
        "copy_counts": counts, "sequence_baseline": baseline, "sequence_states": states,
        "data_layout_without_rows": candidate.data_layout.decode(),
        "pre_data": candidate.pre.decode(), "post_data": candidate.post.decode(),
        "H01": {"record": stored_version, "manifest": manifest["format_version"],
                "missing": stored_version is None},
    }
    print("H21_INVENTORY=" + json.dumps(report, ensure_ascii=True, sort_keys=True))
    trusted.verify(candidate)
    assert type(manifest["format_version"]) is int
    assert stored_version == stored_manifest["format_version"] == manifest["format_version"] == 1


def test_H21_reject_unknown_reference():
    unknown = profile.Profile("historico", "{}", (), b"", b"", b"")
    with pytest.raises(ValueError, match="PERFIL_NO_AUTORIZADO"):
        unknown.verify(unknown)


@pytest.mark.parametrize("field", ["version", "catalog_json", "toc", "pre", "post", "data_layout"])
def test_H21_reject_drift(field):
    trusted = profile.Profile(profile.VERSION, "{}", ("TABLE public viajes owner",), b"DDL", b"FK", b"COPY")
    old = getattr(trusted, field)
    changed = old + (("INDEX public extra owner",) if isinstance(old, tuple)
                     else b"x" if isinstance(old, bytes) else "x")
    with pytest.raises(ValueError):
        trusted.verify(replace(trusted, **{field: changed}))


@pytest.mark.parametrize("fault", ["truncated", "missing", "duplicate", "columns", "count", "value", "called"])
def test_H21_reject_data(fault):
    block = b"COPY public.viajes (id, destino) FROM stdin;\n1\tA\\tB\n\\.\n"
    sequence = b"SELECT pg_catalog.setval('public.viajes_id_seq', 41, true);\n"
    args = ({"viajes": ["id", "destino"]}, {"viajes": 1}, {"viajes_id_seq": (41, True)})
    profile.data_layout(block + sequence, *args)
    invalid = {
        "truncated": block[:-3], "missing": sequence, "duplicate": block + block + sequence,
        "columns": block.replace(b"id, destino", b"destino, id") + sequence,
        "count": block.replace(b"1\tA\\tB\n", b"") + sequence,
        "value": block + sequence.replace(b"41", b"42"),
        "called": block + sequence.replace(b"true", b"false"),
    }
    with pytest.raises(ValueError):
        profile.data_layout(invalid[fault], *args)
