"""H3.1: versión canónica, publicación atómica y compatibilidad histórica."""
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from app.crud import crud_respaldos as crud
from app.models.models import RespaldoControl as Backup
from app.services import backup_package as package, backup_service as service
from test_dafreq_package import LIMITS, _mutated_manifest, _rewrite_with_manifest, valid_package  # noqa: F401
from test_respaldo_service import FakeEngine, _prepare_orchestration
from test_restore_admission_persistence import sandbox  # noqa: F401


# ZIP real con payload ficticio. Se recalculan los checksums para aislar la versión.
@pytest.mark.parametrize("version", [None, False, True, 0, -1, 2, "1", 1.0, [], {}])
def test_H31_reject_package_version(valid_package, tmp_path, version):
    content = _mutated_manifest(valid_package, lambda m: m.update(format_version=version))
    path = _rewrite_with_manifest(valid_package, tmp_path / "bad.zip", content)
    result = package.validate_backup_package(path, limits=LIMITS)
    assert not result.valid and result.error_code == package.UNSUPPORTED_FORMAT_VERSION


def test_H31_missing_package_version(valid_package, tmp_path):
    content = _mutated_manifest(valid_package, lambda m: m.pop("format_version"))
    path = _rewrite_with_manifest(valid_package, tmp_path / "missing.zip", content)
    result = package.validate_backup_package(path, limits=LIMITS)
    assert not result.valid and result.error_code == package.INVALID_MANIFEST


# Inyección de inconsistencias después de validar, antes de publicar.
@pytest.mark.parametrize("field", ["format_version", "manifest", "backup_id", "package_sha256", "package_size_bytes"])
def test_H31_refuse_publication(monkeypatch, tmp_path, field):
    config, connection, _, updates, _ = _prepare_orchestration(monkeypatch, tmp_path)
    validate = service.validate_backup_package

    def inconsistent(*args, **kwargs):
        result = validate(*args, **kwargs)
        setattr(result, field, {
            "format_version": 2, "manifest": {"format_version": True}, "backup_id": uuid4(),
            "package_sha256": "b" * 64, "package_size_bytes": 999,
        }[field])
        return result

    monkeypatch.setattr(service, "validate_backup_package", inconsistent)
    with pytest.raises(service.BackupGenerationError) as error:
        service.generate_logical_backup(object(), trigger="MANUAL", application_version="h31",
                                        database_engine=FakeEngine(connection), config=config)
    assert error.value.code == service.PACKAGE_BUILD_FAILED
    assert [update["estado"] for update in updates] == ["FALLIDO"]


def _fields():
    name = f"{uuid4()}.dafreq-backup"
    return dict(nombre_archivo=name, ruta_relativa=name, origen="IMPORTADO", actor_source="SYSTEM")


@pytest.mark.parametrize("values", [
    {}, {"format_version": 1}, {"manifest_json": {"format_version": 1}},
    {"format_version": 1, "manifest_json": {}},
    {"format_version": 2, "manifest_json": {"format_version": 2}},
    {"format_version": True, "manifest_json": {"format_version": 1}},
    {"format_version": 1, "manifest_json": {"format_version": 1.0}},
    {"format_version": 1, "manifest_json": {"format_version": 2}},
])
def test_H31_registration_requires_matching_versions(values):
    with pytest.raises(ValueError, match="incompatible"):
        crud.create_respaldo(None, **_fields(), estado="DISPONIBLE", **values)


# PostgreSQL real, esquema de control desechable. Sin conexión a recuperación.
def test_H31_register_validated_package(sandbox, valid_package):
    result = package.validate_backup_package(valid_package, limits=LIMITS)
    assert result.valid
    with sandbox() as db:
        crud.create_respaldo(db, **_fields(), id_respaldo=result.backup_id, estado="DISPONIBLE",
                             format_version=result.format_version, manifest_json=result.manifest)
    with sandbox() as reader:
        row = crud.get_respaldo_by_id(reader, result.backup_id)
        assert row.format_version == row.manifest_json["format_version"] == 1
        assert row.manifest_json == result.manifest


def test_H31_atomic_failure(sandbox, valid_package):
    result = package.validate_backup_package(valid_package, limits=LIMITS)
    assert result.valid
    with sandbox() as db:
        row = crud.create_respaldo(db, **_fields(), estado="VALIDANDO", id_respaldo=result.backup_id)
        with pytest.raises(IntegrityError) as failure:
            crud.update_respaldo(db, row, estado="DISPONIBLE", format_version=result.format_version,
                                 manifest_json=result.manifest, size_bytes=-1)
        assert failure.value.orig.sqlstate == "23514"
        assert not db.in_transaction()
        assert row.estado == "VALIDANDO" and row.format_version is None
    with sandbox() as reader:
        row = reader.get(Backup, result.backup_id)
        assert row.estado == "VALIDANDO" and row.format_version is row.manifest_json is row.size_bytes is None


def test_H31_historical_null_is_readable(sandbox):
    identifier = uuid4()
    with sandbox.begin() as db:
        # Inserción directa para reproducir un histórico anterior a H-01.
        db.add(Backup(**_fields(), id_respaldo=identifier, estado="DISPONIBLE",
                      format_version=None, manifest_json={"format_version": 1}))
    with sandbox() as db:
        row = crud.get_respaldo_by_id(db, identifier)
        assert row.format_version is None
        assert row in crud.list_respaldos(db)[0]
        crud.update_respaldo(db, row, application_version="historico")
        with pytest.raises(ValueError):
            crud.update_respaldo(db, row, format_version=1)
    with sandbox() as reader:
        row = reader.get(Backup, identifier)
        assert row.estado == "DISPONIBLE" and row.format_version is None
        assert row.manifest_json == {"format_version": 1}


def test_H31_mismatch_does_not_dirty_session(sandbox, valid_package):
    result = package.validate_backup_package(valid_package, limits=LIMITS)
    assert result.valid
    with sandbox() as db:
        row = crud.create_respaldo(db, **_fields(), estado="VALIDANDO", id_respaldo=result.backup_id)
        with pytest.raises(ValueError):
            crud.update_respaldo(db, row, estado="DISPONIBLE", manifest_json=result.manifest, format_version=2)
        assert not db.dirty and row.estado == "VALIDANDO" and row.format_version is None


@pytest.mark.parametrize("stage", ["after_flush", "after_commit"])
def test_H31_publication_failure(sandbox, tmp_path, monkeypatch, stage):
    # PostgreSQL real con generación simulada. La segunda transacción publica DISPONIBLE.
    config, connection, _, _, calls = _prepare_orchestration(monkeypatch, tmp_path)
    monkeypatch.setattr(service, "create_respaldo", crud.create_respaldo)
    monkeypatch.setattr(service, "update_respaldo", crud.update_respaldo)
    calls_to_event = []
    interruption = RuntimeError("interrupción de publicación")

    def interrupt(session, *args):
        calls_to_event.append(1)
        if len(calls_to_event) == 2:
            raise interruption

    with sandbox() as db:
        event.listen(db, stage, interrupt)
        with pytest.raises(service.BackupGenerationError) as error:
            service.generate_logical_backup(db, trigger="MANUAL", application_version="h31",
                                            database_engine=FakeEngine(connection), config=config)
        assert error.value.code == service.BACKUP_INTERNAL_ERROR
        assert error.value.__context__ is interruption
        assert not db.in_transaction() and db.is_active
        assert not db.new and not db.dirty and not db.deleted
        if stage == "after_commit":
            assert not db.identity_map
        # Antes del cierre exterior, una lectura SQL nueva debe ser posible
        # tanto tras rollback como tras el reinicio por close() de esta fábrica.
        expected = "GENERANDO" if stage == "after_flush" else "DISPONIBLE"
        assert db.scalar(select(Backup.estado).where(Backup.id_respaldo == calls[0]["backup_id"])) == expected
        db.rollback()
        assert not db.in_transaction()
    with sandbox() as reader:
        row = reader.get(Backup, calls[0]["backup_id"])
        assert len(calls_to_event) == 2
        if stage == "after_flush":
            assert row.estado == "GENERANDO"
            assert row.format_version is row.manifest_json is row.sha256 is None
        else:
            assert row.estado == "DISPONIBLE"
            assert row.format_version == row.manifest_json["format_version"] == 1
