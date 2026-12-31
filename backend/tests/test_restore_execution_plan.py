"""3.F.1. PostgreSQL de control exclusivamente. Nunca se abre una base de recuperación."""
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine

from app.services import backup_service
from app.services import restore_execution_plan as plans, restore_materials as materials
from app.services.backup_package import create_backup_package, sha256_file
from app.services.restore_materials import MaterialError
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_claim_persistence import Backup, crear_t1, reclamar
import test_restore_service as samples


# Archivos Linux reales, sin PostgreSQL ni herramientas externas.
def test_B3_K06_open_is_not_immutable(tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"old")
    with path.open("rb") as reader:
        path.write_bytes(b"new")
        assert reader.read() == b"new"
    with ExitStack() as stack:
        fixed = materials.from_file(stack, path, sha256_file(path), size=3)
        path.write_bytes(b"bad")
        assert fixed.path.read_bytes() == b"new"
        os.chmod(fixed.path, 0o600)
        with fixed.path.open("r+b", buffering=0) as other:
            with pytest.raises(PermissionError):
                other.write(b"x")
            with pytest.raises(PermissionError):
                other.truncate(0)
            with pytest.raises(PermissionError):
                other.truncate(10)


@pytest.mark.parametrize("kind", ["file", "directory", "hardlink"])
def test_B3_K08_links(tmp_path, kind):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "data"
    path.write_bytes(b"data")
    link = tmp_path / "link"
    if kind == "directory":
        link.symlink_to(root)
        link = link / path.name
    elif kind == "file":
        link.symlink_to(path)
    else:
        link.hardlink_to(path)
    with ExitStack() as stack, pytest.raises((MaterialError, OSError)):
        materials.from_file(stack, link, sha256_file(path), size=4)


def test_B3_K06_no_seals(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"value")
    monkeypatch.setattr(materials.fcntl, "fcntl", lambda *args: 0)
    with ExitStack() as stack, pytest.raises(MaterialError):
        materials.from_file(stack, path, sha256_file(path), size=5)


# PostgreSQL 16 real, T0 V2 sintética, T1 real, paquete ZIP y binario reales.
@pytest.fixture
def claimed(case, tmp_path, monkeypatch, request):
    mismatch = getattr(request, "param", None)
    bid = case.ids[0]

    def package(**kwargs):
        kwargs["backup_id"] = uuid4() if mismatch == "uuid" else bid
        return create_backup_package(**kwargs)

    monkeypatch.setattr(samples, "create_backup_package", package)
    path = samples._package(tmp_path)
    return _claim_package(case, tmp_path, path, samples._inventory(), mismatch)


def _claim_package(case, tmp_path, path, inventory, mismatch=None):
    bid = case.ids[0]
    with case.db.begin() as db:
        record = db.get(Backup, bid)
        path = path.rename(path.with_name(record.nombre_archivo))
        record.sha256 = sha256_file(path)
        record.size_bytes = path.stat().st_size + int(mismatch == "size")
        record.format_version = None if mismatch == "format" else 1
    config = case.config
    config.restore_coordinator_enabled = True
    config.backup_storage_dir = path.parent
    config.backup_operation_timeout_seconds = 10
    config.backup_max_package_entries = 16
    config.backup_max_upload_bytes = config.backup_max_uncompressed_bytes = 10_000_000
    config.backup_max_compression_ratio = 100
    config.backup_stream_chunk_bytes = 1024
    t = crear_t1(case)
    t.owner = reclamar(t)
    t.path = path
    installed = Path("/usr/lib/postgresql/16/bin/pg_restore")
    t.tool = tmp_path / "pg_restore"
    shutil.copyfile(installed, t.tool)
    t.args = dict(config=config, operation_id=t.oid, claim_id=t.owner, original=t.raw,
                  tool=plans.ToolPin(t.tool, sha256_file(installed)), inventory=inventory)
    t.ids = dict(operation_id=t.oid, claim_id=t.owner, backup_id=t.bid)
    return t


def prepare(t):
    return plans.authorized_execution_plan(t.db, **t.args)


def rejected(t):
    with pytest.raises(MaterialError, match="RESTORE_PLAN_REJECTED"):
        with prepare(t):
            pytest.fail("Se aceptó una preparación incompatible")


@pytest.mark.parametrize("change_package", [False, True], ids=["B3_K01", "B3_K02"])
def test_B3_K01_K02_changed_record(ready, change_package, tmp_path):
    t = ready
    folder = tmp_path / "other"
    folder.mkdir()
    other = samples._package(folder, dump=b"PGDMP different payload")
    with t.db.begin() as db:
        record = db.get(Backup, t.bid)
        record.sha256 = sha256_file(other)
        record.size_bytes = other.stat().st_size
    if change_package:
        other.replace(t.path)
    rejected(t)


@pytest.mark.parametrize("claimed", ["size", "uuid", "format"], indirect=True)
def test_B3_K09_K10_manifest(claimed, ready):
    rejected(ready)


@pytest.mark.parametrize("field", ["operation_id", "claim_id", "original"])
def test_B3_K14_wrong_admission(ready, field):
    ready.args[field] = {} if field == "original" else uuid4()
    rejected(ready)


# Herramienta local real, sin conexión. El dump ficticio no supera --list.
def test_B3_K13_real_list_rejects_dummy(claimed, monkeypatch):
    calls = []
    popen = subprocess.Popen

    def observe(args, **kwargs):
        calls.append(args[1])
        assert kwargs["env"] == {"LC_ALL": "C"}
        return popen(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    rejected(claimed)
    assert calls == ["--version", "--list"]


def _listing(binary, archive, fds=()):
    return subprocess.check_output([binary, "--list", archive], env={"LC_ALL": "C"},
                                   pass_fds=fds, timeout=10)


def _real_claimed_package(case, persistent_test_engine, tmp_path):
    url = persistent_test_engine.url
    assert (url.host, url.database, url.username) == ("db_test", "logistica_test", "logistica_test_user")
    name = "test_k04_" + uuid4().hex
    tools = Path("/usr/lib/postgresql/16/bin")
    dump, toc = tmp_path / "source.dump", tmp_path / "source.list"
    version = subprocess.check_output([tools / "pg_dump", "--version"], text=True, timeout=10)
    assert version.startswith("pg_dump (PostgreSQL) 16.")
    with persistent_test_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            source = create_engine(url.set(database=name))
            try:
                with source.begin() as db:
                    assert backup_service.get_postgres_server_version(db).startswith("16.")
                    db.exec_driver_sql("CREATE TABLE public.viajes (id integer, destino text)")
                    db.exec_driver_sql("INSERT INTO public.viajes VALUES (1, 'A'), (2, 'B')")
                    inventory = backup_service._load_inventory(db)
                    tables = backup_service.count_public_tables(db, inventory)
                    assert tables == [{"schema": "public", "name": "viajes", "row_count": 2}]
                subprocess.run(
                    [tools / "pg_dump", "--format=custom", "--schema=public", "--no-owner",
                     "--no-privileges", "--no-password", "--host", url.host, "--port", str(url.port or 5432),
                     "--username", url.username, "--dbname", name, "--file", dump],
                    env={"LC_ALL": "C", "PGPASSWORD": url.password}, check=True, timeout=30,
                )
            finally:
                source.dispose()
        finally:
            admin.exec_driver_sql(f'DROP DATABASE "{name}"')

    reference = _listing(tools / "pg_restore", dump)
    toc.write_bytes(reference)
    lines = [line.rstrip() for line in reference.splitlines() if line.strip() and not line.startswith(b";")]
    schema = [line for line in lines if b" SCHEMA - public " in line]
    assert len(schema) == 1 and any(b" TABLE DATA public viajes " in line for line in lines)
    execution = b"".join(line + b"\n" for line in lines if line != schema[0])
    path = create_backup_package(
        database_dump=dump, restore_list=toc, destination_dir=tmp_path, backup_id=case.ids[0],
        created_at=datetime.now(timezone.utc), trigger="MANUAL", application_name="DAFREQ",
        application_version="test", dump_tool_version=version.split()[2], tables=tables, limits=samples.LIMITS,
    )
    return _claim_package(case, tmp_path, path, inventory), dump, reference, execution


def test_B3_K05_real_pg16_sealed_materials(case, persistent_test_engine, tmp_path):
    """3.F.3.A: origen efímero en db_test, sin mocks, destino ni restauración."""
    import errno
    import fcntl

    t, dump, reference, execution = _real_claimed_package(case, persistent_test_engine, tmp_path)
    tools = Path("/usr/lib/postgresql/16/bin")

    fds = []

    def consume(m):
        fds.extend(m.pass_fds)
        assert m.authorization.sha256 == sha256_file(t.path)
        assert m.tool.sha256 == sha256_file(tools / "pg_restore")
        assert m.dump.path.read_bytes() == dump.read_bytes()
        assert m.toc.path.read_bytes() == reference == _listing(m.tool.path, m.dump.path, m.pass_fds)
        assert m.execution_list.path.read_bytes() == execution
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        for item in (m.tool, m.dump, m.toc, m.execution_list):
            assert sha256_file(item.path) == item.sha256
            assert fcntl.fcntl(item.fd, fcntl.F_GET_SEALS) & seals == seals
            assert fcntl.fcntl(item.fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY

    with prepare(t) as plan:
        plan.consume(**t.ids, consumer=consume)
    assert len(set(fds)) == 4
    for fd in fds:
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF


# Se simula solo --list para el dump ficticio. --version usa el ELF sellado.
@pytest.fixture
def ready(claimed, monkeypatch):
    monkeypatch.setattr(plans.service, "_run_pg_restore_list", lambda *a, **kw: samples.VALID_TOC)
    return claimed


@pytest.mark.parametrize("during", [False, True], ids=["B3_K03", "B3_K04"])
def test_B3_K03_K04_replace(ready, monkeypatch, during):
    path = ready.path
    other = path.with_suffix(".other")
    other.write_bytes(path.read_bytes())
    original = materials.seal if during else os.open

    def intercept(first, *args, **kwargs):
        if other.exists() and (during or first == path.name):
            other.replace(path)
        return original(first, *args, **kwargs)

    if during:
        class Stream:
            def __init__(self, source):
                self.source = source

            def read(self, n):
                data = self.source.read(min(n, 32))
                if other.exists():
                    other.replace(path)
                return data

        def copying(stack, source, *args, **kwargs):
            return original(stack, Stream(source), *args, **kwargs)

        monkeypatch.setattr(materials, "seal", copying)
    else:
        monkeypatch.setattr(os, "open", intercept)
    rejected(ready)
    assert not other.exists()


@pytest.mark.parametrize("field", ["dump", "toc", "execution_list", "tool"])
def test_B3_K06_K07_sealed(ready, field):
    def check(m):
        item = getattr(m, field)
        os.chmod(item.path, 0o700)
        with item.path.open("r+b", buffering=0) as writer, pytest.raises(PermissionError):
            writer.write(b"x")
        assert sha256_file(item.path) == item.sha256

    with prepare(ready) as plan:
        plan.consume(**ready.ids, consumer=check)


def test_B3_K05_K13_child_reads_sealed_bytes(ready, tmp_path):
    expected = [
        ready.args["tool"].sha256, sha256_file(tmp_path / "source.dump"),
        sha256_file(tmp_path / "source.list"),
        sha256(samples.VALID_TOC.split("\n", 2)[2].encode()).hexdigest(),
    ]

    def child(m):
        assert ready.config.restore_recovery_database_url.get_secret_value() not in repr(m)
        code = ("import hashlib,pathlib,sys\nfor fd in sys.argv[1:]:\n"
                " print(hashlib.sha256(pathlib.Path('/proc/self/fd/'+fd).read_bytes()).hexdigest())")
        result = subprocess.run([sys.executable, "-I", "-c", code, *map(str, m.pass_fds)],
                                env={}, pass_fds=m.pass_fds, capture_output=True, text=True,
                                timeout=10, check=True)
        assert result.stdout.splitlines() == expected

    with prepare(ready) as plan:
        ready.path.write_bytes(b"replacement")
        ready.tool.write_bytes(b"replacement")
        plan.consume(**ready.ids, consumer=child)
        with pytest.raises(MaterialError):
            plan.consume(**ready.ids, consumer=pytest.fail)


def test_B3_K13_tool_changed(ready):
    ready.tool.write_bytes(b"\x7fELFother")
    rejected(ready)


def test_B3_K03_same_size_wrong_digest(ready, monkeypatch):
    data = ready.path.read_bytes()
    ready.path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    monkeypatch.setattr(plans.service, "_validate_package", lambda *a, **kw: pytest.fail("ZIP"))
    rejected(ready)


def test_B3_K07_toc_mismatch_closes_descriptors(ready, monkeypatch):
    fds = []
    seal = materials.seal

    def record(*args, **kwargs):
        item = seal(*args, **kwargs)
        fds.append(item.fd)
        return item

    monkeypatch.setattr(materials, "seal", record)
    monkeypatch.setattr(plans.service, "_run_pg_restore_list",
                        lambda *a, **kw: samples.VALID_TOC.replace("1259 1 TABLE", "1259 9 TABLE"))
    rejected(ready)
    assert len(fds) == 4
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.parametrize("field", ["restore_recovery_expected_host", "backup_max_upload_bytes",
                                   "restore_recovery_database_url"])
def test_B3_K11_K12_during(ready, monkeypatch, field):
    def listing(*args, **kwargs):
        setattr(ready.config, field, SecretStr("rotated") if field.endswith("url") else 999)
        return samples.VALID_TOC

    monkeypatch.setattr(plans.service, "_run_pg_restore_list", listing)
    rejected(ready)


def test_B3_K12_before_consumption(ready):
    with prepare(ready) as plan:
        ready.config.restore_recovery_database_url = SecretStr("rotated")
        with pytest.raises(MaterialError):
            plan.consume(**ready.ids, consumer=pytest.fail)


def test_B3_K12_snapshot_during_consumption(ready):
    def rotate(m):
        original = ready.config.restore_recovery_database_url
        ready.config.restore_recovery_database_url = SecretStr("rotated")
        assert m.database_url == original

    with prepare(ready) as plan:
        plan.consume(**ready.ids, consumer=rotate)


@pytest.mark.parametrize("field", ["operation_id", "claim_id", "backup_id"])
def test_B3_K14_cross_use(ready, field):
    ids = dict(ready.ids, **{field: uuid4()})
    with prepare(ready) as plan:
        forged = replace(plan, authorization=replace(plan.authorization, **ids))
        for candidate in (forged, plan):
            with pytest.raises(MaterialError):
                candidate.consume(**ids, consumer=pytest.fail)


def test_B3_K14_cleanup(ready):
    fds = []

    def fail(m):
        fds.extend(m.pass_fds)
        raise RuntimeError("consumer")

    with pytest.raises(RuntimeError, match="consumer"):
        with prepare(ready) as plan:
            plan.consume(**ready.ids, consumer=fail)
    assert len(fds) == 4
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)
    with pytest.raises(MaterialError):
        plan.consume(**ready.ids, consumer=pytest.fail)
