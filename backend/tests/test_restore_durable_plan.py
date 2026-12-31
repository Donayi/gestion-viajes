"""H6.6. Origen efímero H21 y control aislado H63. Nunca abrir recuperación."""
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy.orm import Session

from app.crud import crud_respaldos as crud
from app.schemas.respaldo import SolicitudDesafioRestauracion, SolicitudRestauracion
from app.services import backup_package as package, backup_service, restore_executor
from app.services import restore_execution_plan as plans, restore_materials as materials
from app.services.restore_admission_evidence import EvidenceError
from app.services.restore_admission_t0 import manifest_commitment
from app.services.restore_claim import claim_restore
from app.services.restore_execution_policy import PolicyArchive
from app.services.restore_materials import MaterialError
import restore_structured_writer as writer
from restore_profile_inventory import sequence_states
from test_restore_admission_evidence import _service, saved  # noqa: F401
from test_restore_admission_persistence import Backup, Op, Usuario, case, sandbox  # noqa: F401
from test_restore_admission_t0 import lab  # noqa: F401
from test_restore_claim_persistence import crear_t1, reclamar
from test_restore_payload import _source_copy
from test_restore_profile_inventory import _reference, _seed, h21_origin  # noqa: F401


def test_H66_historical_version(saved):
    verifier = _service()
    verified = verifier.verify(**saved)
    assert verified.evidence.version_evidencia == 1
    verifier.check_inputs(verified, base_key_id="B1", request_digest="1" * 64, configuration_digest="2" * 64)
    with pytest.raises(EvidenceError):
        verifier.check_configuration(verified, base_key_id="B1", configuration_digest="2" * 64)


@pytest.fixture
def enabled(monkeypatch):
    if os.getenv("RUN_H66_PLAN") != "1":
        pytest.skip("Requiere autorización H6.6 en db_test")
    monkeypatch.setenv("RUN_H65_T1", "1")


@pytest.fixture
def source_package(enabled, h21_origin, lab, tmp_path):
    source, _ = h21_origin
    # Perfil, inventario y ELF de despliegue antes de generar el candidato.
    profile, cfg, inventory, catalog, *_ = _reference(source, tmp_path)
    binary = Path("/usr/lib/postgresql/16/bin/pg_restore")
    tool = plans.ToolPin(binary, package.sha256_file(binary))
    policy = lab.bindings.policies.active.model_copy(update={
        "perfil_sha256": profile.digest(), "pg_restore_sha256": tool.sha256,
    })
    pin = policy.digest()
    keys = replace(lab.bindings, policy_pin=pin, policies=PolicyArchive({pin: policy.canonical()}, active=pin))
    lab.cfg.restore_coordinator_enabled = True
    lab.cfg.backup_storage_dir = cfg.backup_storage_dir
    with Session(source) as db, db.begin():
        _seed(db)
        db.connection().exec_driver_sql("SELECT setval('public.roles_id_rol_seq', 12, false)")
    # El generador publica directamente en la misma sesión de control que consultará T0.
    with lab.db() as db:
        result = backup_service.generate_logical_backup(
            db, trigger="MANUAL", application_version="h66", database_engine=source, config=cfg,
        )
    with lab.db() as reader, ZipFile(result.package_path) as archive:
        row = reader.get(Backup, result.backup_id)
        manifest = json.loads(archive.read(package.MANIFEST_PATH))
        assert row.estado == "DISPONIBLE" and row.id_respaldo == result.backup_id
        assert row.nombre_archivo == row.ruta_relativa == result.package_path.name
        assert type(row.format_version) is type(manifest["format_version"]) is int
        assert row.format_version == manifest["format_version"] == 1
        assert str(row.id_respaldo) == manifest["backup_id"]
        assert row.size_bytes == result.package_path.stat().st_size
        assert row.sha256 == result.package_sha256 == package.sha256_file(result.package_path)
        assert manifest_commitment(row.manifest_json) == manifest_commitment(manifest)
    return SimpleNamespace(db=lab.db, lab=lab, source=source, catalog=catalog, keys=keys,
                           result=result, path=result.package_path, bid=result.backup_id,
                           args=dict(config=lab.cfg, laboratory_t0=keys, profile=profile,
                                     tool=tool, inventory=inventory))


def _admit_only(ctx):
    lab = ctx.lab
    service = lab.service(ctx.keys)
    actor = dict(actor_id=1, credential=lab.case.credential(1), backup_id=ctx.bid)
    reply = service.issue(**actor, request_id=uuid4(),
                          request=SolicitudDesafioRestauracion(password=lab.case.password))
    result = service.admit(**actor, request_id=uuid4(), idempotency_key=str(uuid4()),
                           request=SolicitudRestauracion(challenge_token=reply.challenge_token,
                                                         confirmation_phrase=reply.confirmation_phrase))
    assert result.created
    return result.operation_id


def _admit(ctx):
    lab = ctx.lab
    operation_id = _admit_only(ctx)
    with lab.db.begin() as db:
        owner = claim_restore(db, operation_id, config=lab.cfg, laboratory_t0=ctx.keys)
    ctx.expected_worker = str(owner)
    ctx.args.update(operation_id=operation_id, claim_id=owner)
    ctx.ids = dict(operation_id=operation_id, claim_id=owner, backup_id=ctx.bid)
    return ctx


def _blocked(ctx):
    with ctx.db() as db:
        op = db.get(Op, ctx.ids["operation_id"])
        assert op.estado == "VALIDANDO" and op.worker_id == ctx.expected_worker
        assert op.resultado_json["fase_coordinador"] == "RECLAMADA"
        assert op.resultado_json["id_evento_autorizacion_fisica"] is None
        assert op.resultado_json["inicio_fisico_autorizado_at"] is None
        events = crud.restore_phase_events(db, op)
        assert sorted(e.accion for e in events) == ["RESTAURACION_ADMITIDA", "RESTAURACION_INICIADA"]
        assert crud.restore_blocked(db)
        return {e.accion: e for e in events}


@pytest.fixture
def monitored(source_package, monkeypatch):
    ctx = source_package
    sessions, sealed = [], []
    finish = materials._finish

    def factory():
        db = ctx.db()
        sessions.append(db)
        return db

    def observe(*args, **kwargs):
        assert sessions and not any(db.in_transaction() for db in sessions)
        item = finish(*args, **kwargs)
        # Material.path verifica los cuatro sellos, inode, tamaño y O_RDONLY.
        assert package.sha256_file(item.path) == item.sha256
        sealed.append(item)
        return item

    def forbidden(*args, **kwargs):
        pytest.fail("H6.6 no admite acceso al escritor ni al destino")

    monkeypatch.setattr(writer, "bind", forbidden)
    monkeypatch.setattr(writer, "_apply", forbidden)
    monkeypatch.setattr(restore_executor, "execute_isolated_restore", forbidden)
    monkeypatch.setattr(restore_executor, "reserve_recovery_target", forbidden)
    monkeypatch.setattr(materials, "_finish", observe)
    ctx.plan = lambda: plans.durable_payload_plan(factory, **ctx.args)
    ctx.sealed = sealed
    yield ctx
    assert all(not db.in_transaction() for db in sessions)
    for item in sealed:
        try:
            info = os.fstat(item.fd)
        except OSError:
            continue
        assert (info.st_dev, info.st_ino) != (item.device, item.inode)
    if hasattr(ctx, "ids"):
        _blocked(ctx)


def _reject(ctx):
    with pytest.raises(MaterialError, match="^RESTORE_PLAN_REJECTED$"):
        with ctx.plan():
            pytest.fail("Plan incompatible entregado")


def test_H66_complete(monitored):
    ctx = _admit(monitored)
    events = _blocked(ctx)
    admission = events["RESTAURACION_ADMITIDA"]
    start = events["RESTAURACION_INICIADA"]
    columns, _ = ctx.args["profile"].contract(ctx.keys.policies.active.perfil_sha256)
    with ctx.source.connect() as conn:
        expected = {t: _source_copy(conn, t, names) for t, names in columns.items()}
        states = sequence_states(conn, ctx.catalog)

    def inspect(data):
        assert data.authorization is auth and len(data.tables) == 27 and len(data.sequences) == 26
        assert {s.name: (s.last_value, s.is_called) for s in data.sequences} == states
        assert {t.name for t in data.tables} == expected.keys()
        for table in data.tables:
            raw = table.content.path.read_bytes()
            assert table.columns == tuple(columns[table.name]) and table.rows == raw.count(b"\n")
            assert sorted(raw.split(b"\n")) == sorted(expected[table.name].split(b"\n"))
            with pytest.raises(OSError):
                os.pwrite(table.content.fd, b"x", 0)

    with ctx.plan() as plan:
        auth = plan.authorization
        assert auth.correlation_id == admission.correlation_id == start.correlation_id
        assert auth.history.admission_id == admission.id_evento and auth.history.start_id == start.id_evento
        assert auth.history.admission_seal == admission.valores_posteriores["sello_admision_v2"]
        assert auth.history.start_seal == start.valores_posteriores["sello_reclamacion"]
        assert auth.history.manifest_sha256 == manifest_commitment(ctx.result.manifest)
        assert auth.history.policy.digest() == ctx.keys.policy_pin
        policy = auth.history.policy
        assert policy.tls == "verify-full" and auth.tool.sha256 == policy.pg_restore_sha256
        assert auth.timeout == policy.limites.operation_timeout_seconds
        assert auth.limits.max_uncompressed_bytes == policy.limites.max_uncompressed_bytes
        assert (auth.host, auth.port, auth.database, auth.user, auth.system_identifier) == (
            policy.destino.host, policy.destino.port, policy.destino.database,
            policy.destino.role, policy.destino.system_identifier,
        )
        assert auth.profile_digest == ctx.args["profile"].digest()
        assert auth.sha256 == ctx.result.package_sha256
        with pytest.raises(MaterialError):
            plans._current(auth, ctx.lab.cfg)  # Sin autorización para H5.
        assert len(ctx.sealed) == 5 + 27  # paquete, dump, TOC, ELF, selección y COPY
        files = {item["path"]: item["sha256"] for item in ctx.result.manifest["files"]}
        assert [m.sha256 for m in ctx.sealed[:4]] == [
            auth.sha256, files[package.DATABASE_DUMP_PATH], files[package.RESTORE_LIST_PATH], auth.tool.sha256,
        ]
        plan.consume(**ctx.ids, consumer=inspect)
        with pytest.raises(MaterialError):
            plan.consume(**ctx.ids, consumer=pytest.fail)


@pytest.mark.parametrize("fault", ["package", "dump", "registered", "mismatch", "size", "hash", "uuid", "copy"])
def test_H66_package(monitored, fault, monkeypatch):
    ctx = monitored
    if fault == "dump":
        # Publicar en el laboratorio el hash externo del ZIP dañado antes de T0.
        # Deben fallar las comprobaciones internas aun si el hash exterior coincide.
        with ZipFile(ctx.path) as archive:
            entries = [(item, archive.read(item)) for item in archive.infolist()]
        with ZipFile(ctx.path, "w") as archive:
            for item, raw in entries:
                if item.filename == package.DATABASE_DUMP_PATH:
                    raw = raw[:-1] + bytes([raw[-1] ^ 1])
                archive.writestr(item, raw)
        with ctx.db.begin() as db:
            record = db.get(Backup, ctx.bid)
            record.sha256 = package.sha256_file(ctx.path)
            record.size_bytes = ctx.path.stat().st_size
    if fault == "mismatch":
        with ctx.db.begin() as db:
            record = db.get(Backup, ctx.bid)
            record.manifest_json = dict(record.manifest_json, trigger="AUTOMATICO")
    _admit(ctx)
    if fault == "package":
        raw = ctx.path.read_bytes()
        ctx.path.write_bytes(b"X" + raw[1:])
    elif fault == "copy":
        seal = materials.seal

        def substitute(stack, stream, *args, **kwargs):
            # Sustitución por otro inode mientras el descriptor original sigue abierto.
            replacement = ctx.path.with_suffix(".replacement")
            replacement.write_bytes(ctx.path.read_bytes())
            replacement.replace(ctx.path)
            return seal(stack, stream, *args, **kwargs)

        monkeypatch.setattr(materials, "seal", substitute)
    elif fault in ("registered", "size", "hash", "uuid"):
        with ctx.db.begin() as db:
            row = db.get(Backup, ctx.bid)
            if fault == "registered":
                row.manifest_json = dict(row.manifest_json, trigger="AUTOMATICO")
            elif fault == "size":
                row.size_bytes += 1
            elif fault == "hash":
                row.sha256 = "0" * 64
            else:
                db.get(Op, ctx.ids["operation_id"]).id_respaldo = ctx.lab.case.ids[1]
    _reject(ctx)
    assert len(ctx.sealed) == int(fault in ("mismatch", "dump", "copy"))


@pytest.mark.parametrize("fault", [
    "disabled", "claim", "operation", "t0", "t1", "policy", "config", "profile", "tool", "elf", "other",
])
def test_H66_authority(monitored, fault, monkeypatch, tmp_path):
    ctx = _admit(monitored)
    if fault == "disabled":
        monkeypatch.delenv("RUN_H66_PLAN")
    elif fault == "claim":
        ctx.args["claim_id"] = uuid4()
    elif fault == "operation":
        ctx.args["operation_id"] = uuid4()
    elif fault in ("t0", "t1"):
        # Fallo de lectura inyectado. El trigger de inmutabilidad permanece activo.
        name = "admission_history" if fault == "t0" else "restore_phase_events"
        read = getattr(crud, name)

        def tampered(db, *args, **kwargs):
            rows = read(db, *args, **kwargs)
            key = "sello_admision_v2" if fault == "t0" else "sello_reclamacion"
            row, = [e for e in rows if key in e.valores_posteriores]
            db.expunge(row)
            row.valores_posteriores = {**row.valores_posteriores, key: "0" * 64}
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(crud, name, tampered)
            _reject(ctx)
        assert not ctx.sealed
        return
    elif fault == "policy":
        old = ctx.keys.policies.active
        new = old.model_copy(update={"ca_sha256": "0" * 64})
        policies = PolicyArchive({p.digest(): p.canonical() for p in (old, new)}, active=new.digest())
        ctx.args["laboratory_t0"] = replace(ctx.keys, policies=policies, policy_pin=new.digest())
    elif fault == "config":
        ctx.lab.cfg.backup_storage_dir = tmp_path
    elif fault == "profile":
        ctx.args["profile"] = replace(ctx.args["profile"], post=b"")
    elif fault == "tool":
        ctx.args["tool"] = replace(ctx.args["tool"], sha256="0" * 64)
    elif fault == "elf":
        path = tmp_path / "other-elf"
        path.write_bytes(b"\x7fELFchanged")
        ctx.args["tool"] = replace(ctx.args["tool"], path=path)
    elif fault == "other":
        with ctx.db.begin() as db:
            db.add(Op(tipo="RECUPERACION", estado="INTERRUMPIDA", actor_source="SYSTEM"))
    _reject(ctx)
    assert len(ctx.sealed) == (3 if fault == "elf" else 0)


def test_H66_synthetic(monitored):
    # Sólo control negativo. Ningún T0 real se convierte en una fixture experimental.
    ctx = monitored
    candidate = crear_t1(ctx.lab.case)
    owner = reclamar(candidate)
    ctx.args.update(operation_id=candidate.oid, claim_id=owner)
    _reject(ctx)
    assert not ctx.sealed


@pytest.mark.parametrize("fault", ["admin", "configuration", "record", "owner", "before_consume"])
def test_H66_continuity(monitored, monkeypatch, fault):
    ctx = _admit(monitored)
    if fault == "before_consume":
        with ctx.plan() as plan:
            with ctx.db.begin() as db:
                db.get(Usuario, 1).activo = False
            with pytest.raises(MaterialError, match="RESTORE_PLAN_REJECTED"):
                plan.consume(**ctx.ids, consumer=pytest.fail)
        return
    prepare = plans._structured

    def interrupt(*args):
        payload = prepare(*args)
        with ctx.db.begin() as db:
            if fault == "admin":
                db.get(Usuario, 1).activo = False
            elif fault == "configuration":
                ctx.lab.cfg.backup_operation_timeout_seconds += 1
            elif fault == "record":
                db.get(Backup, ctx.bid).size_bytes += 1
            else:
                ctx.expected_worker = str(uuid4())
                db.get(Op, ctx.ids["operation_id"]).worker_id = ctx.expected_worker
        return payload

    monkeypatch.setattr(plans, "_structured", interrupt)
    _reject(ctx)
    assert len(ctx.sealed) == 32


@pytest.mark.parametrize("fault", ["extraction", "timeout", "consumer"])
def test_H66_failure(monitored, monkeypatch, fault):
    ctx = _admit(monitored)
    if fault == "consumer":
        def fail(data):
            raise RuntimeError("consumer")

        with ctx.plan() as plan, pytest.raises(RuntimeError, match="consumer"):
            plan.consume(**ctx.ids, consumer=fail)
        assert len(ctx.sealed) == 32
    elif fault == "timeout":
        # Vencimiento determinista del plazo antes de lanzar el ELF.
        monkeypatch.setattr(plans, "monotonic", lambda: -1000)
        _reject(ctx)
        assert len(ctx.sealed) == 4
    else:
        seal = materials.seal_rows

        def interrupted(stack, rows):
            seal(stack, rows)
            raise OSError("interrupted")

        monkeypatch.setattr(materials, "seal_rows", interrupted)
        _reject(ctx)
        assert len(ctx.sealed) == 6
