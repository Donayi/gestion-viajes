"""H5.1. PostgreSQL 16 real, dos bases efímeras, TLS obligatorio y T0 V2 sintética."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
import os
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models.models import RespaldoControl
from app.services import backup_service, restore_execution_plan as plans
from app.services.restore_materials import MaterialError
import restore_profile_inventory as inventory
import restore_structured_writer as writer
import restore_writer_prototype as g1
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_execution_plan import _claim_package
from test_restore_payload import _source_copy
from test_restore_profile_inventory import _reference, _seed, h21_origin  # noqa: F401
from test_restore_writer_prototype import _empty, writer_lab  # noqa: F401


pytestmark = pytest.mark.skipif(os.getenv("RUN_H51_WRITER") != "1", reason="Requiere autorización H5.1")


@pytest.fixture
def tls_lab(request):
    # Comprobar antes de inicializar el laboratorio compartido con G1.
    g1.require(os.environ["RUN_G1_WRITER"] == "1" and os.environ["G1_TLS_CA"])
    g1.require(os.getenv("G1_DOCKER_ONLY", "0") == "0")
    return request.getfixturevalue("writer_lab")


@pytest.fixture
def full(tls_lab, h21_origin, case, tmp_path):
    source, _ = h21_origin
    profile, cfg, objects, catalog, *_ = _reference(source, tmp_path)
    digest = profile.digest()
    with Session(source) as db, db.begin():
        _seed(db)
        db.connection().exec_driver_sql("SELECT setval('public.roles_id_rol_seq', 12, false)")
    with Session(source) as db:
        result = backup_service.generate_logical_backup(
            db, trigger="MANUAL", application_version="h51", database_engine=source, config=cfg,
        )
    with case.db.begin() as db:
        record = db.get(RespaldoControl, case.ids[0])
        record.id_respaldo = result.backup_id
        record.nombre_archivo = record.ruta_relativa = result.package_path.name
        record.manifest_json = result.manifest
    case.ids[0] = result.backup_id
    t = _claim_package(case, tmp_path, result.package_path, objects)
    t.config.backup_operation_timeout_seconds = 60

    @contextmanager
    def prepared(target=tls_lab.target, policy=profile):
        with writer.bind(target, source, t.config, policy, **t.ids) as run:
            with plans.authorized_payload_plan(t.db, profile=profile, profile_digest=digest, **t.args) as plan:
                yield run, plan

    yield SimpleNamespace(lab=tls_lab, source=source, prepared=prepared, config=t.config,
                          profile=profile, catalog=catalog, inspect=tls_lab.inspect)
    with tls_lab.inspect.connect() as conn:
        assert conn.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()


def _compare(full):
    with full.source.connect() as src, full.inspect.connect() as dst:
        assert inventory.catalog(dst) == inventory.catalog(src) == full.catalog
        states = inventory.sequence_states(src, full.catalog)
        assert len(states) == 26 and {called for _, called in states.values()} == {True, False}
        assert inventory.sequence_states(dst, full.catalog) == states
        columns = {}
        for table, _, field, *_ in full.catalog["columns"]:
            columns.setdefault(table, []).append(field)
        assert len(columns) == 27
        for name, fields in columns.items():
            original = _source_copy(src, name, fields)
            assert original and Counter(original.split(b"\n")) == Counter(_source_copy(dst, name, fields).split(b"\n"))


def test_H51_complete(full):
    with full.prepared() as (run, plan):
        result = run(plan)
        assert result.status == "VERIFICADA" and not result.cleanup_failed, result
        assert result.writer[0] != result.reader[0] and result.writer[1] != result.reader[1]
        with pytest.raises(MaterialError):
            run(plan)
    _compare(full)
    for statement, state in [
        ("UPDATE public.usuarios SET id_rol=-1", "23503"),
        ("DELETE FROM public.bitacora_eventos", "55000"),
        ("UPDATE public.bitacora_eventos SET accion='CAMBIO'", "55000"),
    ]:
        with pytest.raises(DBAPIError) as error, full.inspect.begin() as conn:
            conn.exec_driver_sql(statement)
        assert error.value.orig.sqlstate == state


@pytest.mark.parametrize("fault", ["db_oid", "schema_oid", "role_oid", "occupied", "reserved", "same_cluster"])
def test_H51_destination(full, monkeypatch, fault):
    target = full.lab.target
    if fault.endswith("_oid"):
        key = "database_oid" if fault == "db_oid" else fault
        target = replace(target, **{key: getattr(target, key) + 1})
    if fault == "occupied":
        with full.inspect.begin() as db:
            db.exec_driver_sql("CREATE TABLE public.ocupada(id integer)")
    if fault == "same_cluster":
        # Inyección sobre la identidad leída del origen. Nunca se redirige la escritura a db_test.
        identify = writer.executor._identity

        def same(conn, url):
            observed = identify(conn, url)
            if url == full.source.url:
                return replace(observed, system_identifier=full.config.restore_recovery_expected_system_identifier)
            return observed

        monkeypatch.setattr(writer.executor, "_identity", same)
    with full.prepared(target) as (run, plan):
        if fault == "reserved":
            with full.inspect.connect() as db:
                assert db.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one()
                result = run(plan)
        else:
            result = run(plan)
    assert result.status == "NO_INICIADA" and result.phase == "RESERVATION", result
    if fault == "occupied":
        with full.inspect.connect() as db:
            assert db.exec_driver_sql("SELECT relname FROM pg_class WHERE relnamespace='public'::regnamespace").all() == [
                ("ocupada",)
            ]
    else:
        _empty(full.inspect)


@pytest.mark.parametrize("fault", ["profile", "secret", "material", "claim", "no_tls"])
def test_H51_binding(full, fault, monkeypatch):
    if fault == "no_tls":
        with pytest.raises(g1.Rejected), full.prepared(replace(full.lab.target, ca=None)):
            pytest.fail("Se aceptó un destino sin CA")
    else:
        policy = replace(full.profile, post=b"other") if fault == "profile" else full.profile
        with full.prepared(policy=policy) as (run, plan):
            if fault == "secret":
                full.config.restore_recovery_database_url = SecretStr("rotated")
            if fault == "claim":
                plan = replace(plan, authorization=replace(plan.authorization, claim_id=None))
            if fault == "material":
                check = writer.PreparedPayload.check

                def substitute(data):
                    check(data)
                    os.dup2(data.tables[1].content.fd, data.tables[0].content.fd)
                    check(data)

                monkeypatch.setattr(writer.PreparedPayload, "check", substitute)
            with pytest.raises(g1.Rejected if fault in ("profile", "secret") else MaterialError):
                run(plan)
    _empty(full.inspect)


@pytest.mark.parametrize("phase", ["STRUCTURE", "COPY", "SEQUENCES", "CONSTRAINTS", "VERIFY"])
def test_H51_rollback(full, phase, monkeypatch):
    name = {"STRUCTURE": "_structure", "COPY": "_load", "SEQUENCES": "_sequences",
            "CONSTRAINTS": "_constraints", "VERIFY": "_verify"}[phase]
    original = getattr(writer, name)
    reached = []

    def inject(*args):
        if phase == "VERIFY":
            args[0].exec_driver_sql("UPDATE public.clientes SET nombre_razon_social='alterado'")
            reached.append(phase)
            return original(*args)
        original(*args)
        reached.append(phase)
        if phase == "COPY":
            with args[0].cursor() as cur, cur.copy("COPY public.clientes(id_cliente) FROM STDIN") as copy:
                copy.write(b"invalid\n")
        else:
            raise RuntimeError("interrupción controlada")

    monkeypatch.setattr(writer, name, inject)
    with full.prepared() as (run, plan):
        result = run(plan)
    assert reached == [phase] and (result.status, result.phase) == ("REVERTIDA", phase), result
    if phase == "COPY":
        assert result.sqlstate == "22P02", result
    elif phase == "VERIFY":
        assert result.error_type == "Rejected", result
    _empty(full.inspect)


@pytest.mark.parametrize("fault", ["disconnect", "unlock", "identity"])
def test_H51_continuity(full, monkeypatch, fault):
    load = writer._load
    reached = []

    def interrupt(driver, *args):
        expected = load(driver, *args)
        reached.append(fault)
        if fault == "disconnect":
            driver.close()
        elif fault == "unlock":
            assert driver.execute("SELECT pg_advisory_unlock(42606, 1)").fetchone() == (True,)
        else:
            identify = writer.executor._identity
            monkeypatch.setattr(writer.executor, "_identity",
                                lambda *a: replace(identify(*a), backend_pid=-1))
        return expected

    monkeypatch.setattr(writer, "_load", interrupt)
    with full.prepared() as (run, plan):
        result = run(plan)
    assert reached == [fault] and result.phase == "COPY", result
    assert result.status == ("REVERTIDA" if fault == "identity" else "INDETERMINADA"), result
    _empty(full.inspect)


@pytest.mark.parametrize("fault", ["before_commit", "lost_reply", "post_verify"])
def test_H51_uncertainty(full, monkeypatch, fault):
    commit, verify = writer._commit, writer._verify
    calls = []

    def interrupted(tx):
        calls.append("commit")
        if fault != "before_commit":
            commit(tx)
        if fault != "post_verify":
            raise ConnectionError("confirmación ausente")

    def inspect(*args):
        verify(*args)
        if calls:
            calls.append("read")
            raise ConnectionError("verificación interrumpida")

    diagnostic = []
    if fault == "before_commit":
        import sys
        from test_restore_durable_writer import _WriterTrace

        check, require = g1.check, writer.require
        last_token = None

        def observe_check(reservation, target, m, origin):
            nonlocal last_token
            try:
                last_token = check(reservation, target, m, origin)
                return last_token
            except g1.Rejected as exc:
                tb = exc.__traceback__.tb_next
                frame = tb.tb_frame
                diagnostic.append(f"check@{tb.tb_lineno}")
                local = frame.f_locals
                if "row" in local:
                    diagnostic.extend(_WriterTrace._checks(frame))
                elif "identity" in local:
                    current = local["identity"]
                    for field in current.__dataclass_fields__:
                        if getattr(current, field) != getattr(reservation.identity, field):
                            diagnostic.append("identity." + field)
                    if current.address != target.address:
                        diagnostic.append("target_address")
                    if current.system_identifier != m.authorization.system_identifier:
                        diagnostic.append("target_system")
                    if current.system_identifier == origin:
                        diagnostic.append("same_cluster")
                    if reservation.host != m.authorization.host:
                        diagnostic.append("target_host")
                else:
                    diagnostic.append("url_binding")
                raise

        def observe_require(ok):
            if not ok:
                frame = sys._getframe(1)
                diagnostic.append(f"{frame.f_code.co_name}@{frame.f_lineno}")
                if frame.f_code.co_name == "continuity":
                    local = frame.f_locals
                    if local["conn"].get_transaction() is not local["tx"]:
                        diagnostic.append("transaction_changed")
                    if not local["tx"].is_active:
                        diagnostic.append("transaction_inactive")
                    for name, actual, expected in zip(("pid", "xid"), last_token, local["writer"]):
                        if actual != expected:
                            diagnostic.append(name + "_changed")
            return require(ok)

        monkeypatch.setattr(g1, "check", observe_check)
        monkeypatch.setattr(writer, "require", observe_require)

    monkeypatch.setattr(writer, "_commit", interrupted)
    monkeypatch.setattr(writer, "_verify", inspect)
    with full.prepared() as (run, plan):
        result = run(plan)
        with pytest.raises(MaterialError):
            run(plan)
    if fault == "post_verify":
        assert calls == ["commit", "read"] and result.status == "APLICADA_NO_VERIFICADA", result
    else:
        assert calls == ["commit"] and result.status == "INDETERMINADA", (result, diagnostic)
    if fault == "before_commit":
        _empty(full.inspect)
    else:
        _compare(full)


def test_H51_cleanup_after_verification(full, monkeypatch):
    create = writer.create_engine
    closed = []

    def observed(*args, **kwargs):
        engine = create(*args, **kwargs)
        dispose = engine.dispose

        def fail_after_dispose():
            dispose()
            closed.append(True)
            raise RuntimeError("limpieza interrumpida")

        monkeypatch.setattr(engine, "dispose", fail_after_dispose)
        return engine

    monkeypatch.setattr(writer, "create_engine", observed)
    with full.prepared() as (run, plan):
        result = run(plan)
    assert closed == [True] and result.status == "VERIFICADA" and result.cleanup_failed, result
    _compare(full)
