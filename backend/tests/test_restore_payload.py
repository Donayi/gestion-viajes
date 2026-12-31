"""H4.1. Sólo origen y control desechables. Sin destino ni aplicación de SQL del paquete."""
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import sys
from time import monotonic
from uuid import uuid4

from psycopg import sql
import pytest
from sqlalchemy.orm import Session

from app.models.models import RespaldoControl
from app.services import backup_service, restore_execution_plan as plans, restore_extract as extract
from app.services import restore_materials as materials, restore_payload as payload
from app.services.restore_admission import configuration_identity
from app.services.restore_materials import MaterialError
from test_restore_admission_persistence import case, sandbox  # noqa: F401
from test_restore_execution_plan import _claim_package
from test_restore_profile_inventory import _reference, _seed, h21_origin  # noqa: F401
from restore_profile_inventory import sequence_states


def _source_copy(conn, table, fields):
    # Identificadores del catálogo independiente, nunca del descriptor candidato.
    statement = sql.SQL("COPY public.{} ({}) TO STDOUT").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, fields)),
    )
    with conn.connection.driver_connection.cursor() as cursor, cursor.copy(statement) as stream:
        return b"".join(bytes(chunk) for chunk in stream)


def _stderr_category(chunk):
    """Sólo etiquetas cerradas. El primer fragmento puede ser una traza incompleta."""
    lower = chunk.lower()
    categories = (
        (b"error while loading shared libraries", "LOADER_LIBRARY"),
        (b"cannot open shared object file", "LOADER_LIBRARY"),
        (b"symbol lookup error", "LOADER_SYMBOL"),
        (b"failed to map segment", "LOADER_MAPPING"),
        (b"cannot allocate memory", "MEMORY"),
        (b"memoryerror", "MEMORY"),
        (b"too many open files", "FD_LIMIT"),
        (b"not allowed to raise maximum limit", "RLIMIT_HARD"),
        (b"current limit exceeds maximum limit", "RLIMIT_SOFT"),
        (b"resource.setrlimit", "LAUNCHER_SETRLIMIT"),
        (b"exec format error", "EXEC_FORMAT"),
        (b"permission denied", "PERMISSION"),
        (b"operation not permitted", "NOT_PERMITTED"),
        (b"no such file or directory", "NOT_FOUND"),
        (b"bad file descriptor", "BAD_FD"),
        (b"no module named", "PYTHON_IMPORT"),
        (b"fatal python error", "PYTHON_INIT"),
        (b"traceback (most recent call last)", "PYTHON_TRACE_PARTIAL"),
        (b"warning:", "WARNING"),
    )
    category = next((tag for marker, tag in categories if marker in lower), "UNCLASSIFIED")
    for number, line in enumerate(extract._LAUNCH.splitlines(), 1):
        if f'File "<string>", line {number},'.encode() in chunk:
            if "os.execv(" in line:
                return f"EXECV/{category}"
            if "resource.setrlimit(" in line:
                return f"SETRLIMIT/{category}"
            return f"PYTHON/{category}"
    return category


def _line_diagnostic(frame):
    local = frame.f_locals
    process, key, chunk = local["process"], local.get("key"), local.get("chunk")
    phase = "pg_restore --version" if process.args[-1] == "--version" else "pg_restore"
    if key is None or not chunk:
        return f"{phase} sin fragmento activo"
    stream = "stdout" if key.fileobj is process.stdout else "stderr" if key.fileobj is process.stderr else "unknown"
    limit = local["limit"]
    details = (f"{phase} canal={stream} bytes={len(chunk)} restante={limit} "
               f"exceso={len(chunk) > limit} nul={0 in chunk}")
    if stream == "stderr":
        details += f" categoria={_stderr_category(chunk)}"
    return details


def _plan_failure(rejected, trusted):
    """Diagnóstico exclusivo de pruebas. No imprimir mensajes, argumentos ni locales."""
    cause = rejected.__context__
    trace = [type(cause).__name__]
    pre = nullability = False
    tb = cause.__traceback__ if cause is not None else None
    while tb is not None:
        frame = tb.tb_frame
        code = frame.f_code
        if frame.f_globals.get("__name__", "").startswith("app."):
            trace.append(f"{code.co_name}@{tb.tb_lineno}")
        if code is extract._lines.__code__:
            trace.append(_line_diagnostic(frame))
        if code is payload.prepare.__code__:
            for phase in ("pre-data", "post-data", "data"):
                if "--section=" + phase in frame.f_locals.get("args", ()):
                    trace.append(phase)
        if code is payload._compare.__code__:
            pre = frame.f_locals["expected"] is trusted.pre
        if pre and code is payload._match.__code__:
            expected = frame.f_locals["expected"]
            nullability = (b"nombre_razon_social " in expected and b" NOT NULL" in expected
                           and frame.f_locals["line"] == expected.replace(b" NOT NULL", b"", 1))
        tb = tb.tb_next
    return isinstance(cause, MaterialError) and nullability, " > ".join(trace)


@pytest.mark.skipif(os.getenv("RUN_H41_PAYLOAD") != "1", reason="Requiere origen PostgreSQL 16 en db_test")
@pytest.mark.parametrize("drift", [False, True], ids=["complete", "changed_nullability"])
def test_H41_real_payload(h21_origin, case, tmp_path, drift):
    source, _ = h21_origin
    trusted, config, inventory, catalog, *_ = _reference(source, tmp_path)
    pin = trusted.digest()
    with Session(source) as db, db.begin():
        _seed(db)
        db.connection().exec_driver_sql("SELECT setval('public.roles_id_rol_seq', 12, false)")
        if drift:
            db.connection().exec_driver_sql("ALTER TABLE public.clientes ALTER COLUMN nombre_razon_social DROP NOT NULL")
    columns = {}
    for table, _, column, *_ in catalog["columns"]:
        columns.setdefault(table, []).append(column)
    with source.connect() as conn:
        expected = {name: _source_copy(conn, name, fields) for name, fields in columns.items()}
        states = sequence_states(conn, catalog)
    assert {called for _, called in states.values()} == {True, False}
    with Session(source) as db:
        result = backup_service.generate_logical_backup(
            db, trigger="MANUAL", application_version="h41", database_engine=source, config=config,
        )
    with Session(source) as reader:
        record = reader.get(RespaldoControl, result.backup_id)
        assert record.format_version == 1 and record.sha256 == result.package_sha256
    # Sólo la admisión T0 es sintética. T1 y el paquete provienen de los mecanismos reales.
    with case.db.begin() as db:
        row = db.get(RespaldoControl, case.ids[0])
        row.id_respaldo = result.backup_id
        row.nombre_archivo = row.ruta_relativa = result.package_path.name
        row.manifest_json = result.manifest
    case.ids[0] = result.backup_id
    t = _claim_package(case, tmp_path, result.package_path, inventory)
    t.config.backup_operation_timeout_seconds = 60
    if configuration_identity(t.config) != t.raw["huella_configuracion"]:
        pytest.fail("H41: configuración distinta de T0", pytrace=False)
    context = plans.authorized_payload_plan(t.db, profile=trusted, profile_digest=pin, **t.args)

    fds = []

    def inspect(data):
        assert data.authorization == plan.authorization
        assert data.authorization.profile_digest == pin and data.profile_version == trusted.version
        assert data.authorization.sha256 == result.package_sha256
        assert data.authorization.configuration_identity == t.raw["huella_configuracion"]
        assert len(data.tables) == 27 and {x.name for x in data.tables} == expected.keys()
        assert len(data.sequences) == 26
        assert {s.name: (s.last_value, s.is_called) for s in data.sequences} == states
        for table in data.tables:
            fds.append(table.content.fd)
            raw = table.content.path.read_bytes()
            assert table.columns == tuple(columns[table.name])
            assert table.rows == raw.count(b"\n")
            assert table.length == len(raw) and table.sha256 == sha256(raw).hexdigest()
            assert sorted(raw.split(b"\n")) == sorted(expected[table.name].split(b"\n"))
            with pytest.raises(OSError):
                os.pwrite(table.content.fd, b"x", 0)

    with ExitStack() as lease:
        try:
            plan = lease.enter_context(context)
        except MaterialError as rejected:
            nullability, diagnostic = _plan_failure(rejected, trusted)
            if drift and nullability and rejected.args == ("RESTORE_PLAN_REJECTED",):
                return
            pytest.fail(f"H41 rechazo inesperado: {diagnostic}", pytrace=False)
        if drift:
            pytest.fail("Se aceptó una definición distinta")
        assert plan.authorization.claim_id == t.owner and plan.authorization.operation_id == t.oid
        assert plan.authorization.backup_id == result.backup_id
        forged = replace(plan, authorization=replace(plan.authorization, profile_digest="0" * 64))
        with pytest.raises(MaterialError):
            forged.consume(**t.ids, consumer=pytest.fail)
        plan.consume(**t.ids, consumer=inspect)
        with pytest.raises(MaterialError):
            plan.consume(**t.ids, consumer=pytest.fail)
    assert len(set(fds)) == 27
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


# Formato COPY de pg_dump. Las filas no pasan por el reconocimiento de instrucciones.
_HEADER = b"COPY public.viajes (id, destino) FROM stdin;\n"
_ROW = b"1\tA;SELECT 1;\\tB\\nC\\\\N\n"
_END = b"\\.\n"
_STATE = b"SELECT pg_catalog.setval('public.viajes_id_seq', 41, false);\n"
_LAYOUT = _HEADER + b"SEQUENCE SET viajes_id_seq\n"
_SCRIPT = _HEADER + _ROW + _END + _STATE


def _parse(stack, script, count=1, layout=_LAYOUT):
    return payload._data(stack, iter(BytesIO(script)), layout, {"viajes": ["id", "destino"]},
                         {"viajes": count}, {"viajes_id_seq": (1, 100)}, monotonic() + 5)


@pytest.mark.parametrize("row", [b"", _ROW, b"1\t\\N\n", b"1\t\n", b"1\t\\\\.\n", "1\tMéxico\n".encode()])
def test_H41_copy_bytes(row):
    with ExitStack() as stack:
        tables, states = _parse(stack, _HEADER + row + _END + _STATE, int(bool(row)))
        assert tables[0].content.path.read_bytes() == row
        assert tables[0].sha256 == sha256(row).hexdigest()
        assert states == (payload.SequenceState("viajes_id_seq", 41, False),)


@pytest.mark.parametrize("script", [
    _SCRIPT.replace(b"public.viajes ", b"public.otra "),
    _SCRIPT.replace(b"id, destino", b"destino, id"),
    _SCRIPT.replace(b"viajes_id_seq", b"otra_seq"),
    _SCRIPT + _SCRIPT, _SCRIPT + _STATE, _SCRIPT[:-1], _STATE, _HEADER + _ROW,
    _SCRIPT.replace(_END, b""), _SCRIPT.replace(_ROW, _ROW + _ROW),
    _SCRIPT.replace(_ROW, b"1\tX\tY\n"), _SCRIPT.replace(_ROW, b"1\t\\connect\n"),
    _SCRIPT.replace(b"41", b"101"), _SCRIPT.replace(b"false", b"NULL"),
    _SCRIPT + b"COMMIT;\n", b"\\! echo\n" + _SCRIPT, _SCRIPT + b"\\connect other\n",
    _SCRIPT.replace(_ROW, b"1\tA\0B\n"), _SCRIPT.replace(_STATE, b""),
])
def test_H41_reject_data(script):
    with ExitStack() as stack, pytest.raises(MaterialError):
        _parse(stack, script)


@pytest.mark.parametrize("bad", [
    b"CREATE TABLE t (a int);\n", b"\\connect db\n", b"DDL\nDROP TABLE t;\n",
    b"\\restrict a\nDDL\n\\unrestrict b\n",
])
def test_H41_reject_structure(bad):
    with pytest.raises(MaterialError):
        payload._compare(iter(BytesIO(bad)), b"\\restrict <key>\nDDL\n\\unrestrict <key>\n")


@pytest.mark.parametrize("change", ["pin", "version"])
def test_H41_profile_identity(change):
    p = payload.Profile(plans.VERSION, "{}", (), b"", b"", b"")
    if change == "version":
        p = replace(p, version="unknown")
    with pytest.raises(MaterialError):
        plans.authorized_payload_plan(None, profile=p, profile_digest=p.digest() if change == "version" else "0" * 64)


@pytest.mark.parametrize("fault", ["id", "name", "extra", "missing"])
def test_H41_toc_selection(fault):
    trusted = ["TABLE public x owner", *[f"TABLE DATA public t{i} owner" for i in range(27)],
               *[f"SEQUENCE SET public s{i} owner" for i in range(26)]]
    entries = [f"{i}; 0 0 {value}" for i, value in enumerate(trusted, 1)]
    with ExitStack() as stack:
        selected = payload._select_entries(stack, entries, trusted)
        assert selected.path.read_text().splitlines() == entries[1:]
        if fault == "id":
            entries[1] = entries[1].replace("2;", "1;")
        elif fault == "name":
            entries[1] = entries[1].replace("t0 ", "unknown ")
        elif fault == "extra":
            entries.append("55; 0 0 TABLE DATA public extra owner")
        else:
            entries.pop()
        with pytest.raises(MaterialError):
            payload._select_entries(stack, entries, trusted)


def test_H41_changed_before_sealing(monkeypatch):
    finish = materials._finish

    def changed(stack, fd, *args):
        os.pwrite(fd, b"2", 0)
        return finish(stack, fd, *args)

    monkeypatch.setattr(materials, "_finish", changed)
    with ExitStack() as stack, pytest.raises(MaterialError):
        _parse(stack, _SCRIPT)


def test_H41_cleanup_after_late_error():
    with pytest.raises(MaterialError):
        with ExitStack() as stack:
            tables, _ = _parse(stack, _SCRIPT)
            fd = tables[0].content.fd
            _parse(stack, _SCRIPT + b"extra\n")
    with pytest.raises(OSError):
        os.fstat(fd)


def test_H41_seals_prevent_reopened_writes():
    with ExitStack() as stack:
        tables, _ = _parse(stack, _SCRIPT)
        item = tables[0].content
        os.chmod(item.path, 0o600)
        with item.path.open("r+b", buffering=0) as other:
            with pytest.raises(PermissionError):
                other.write(b"x")
            with pytest.raises(PermissionError):
                other.truncate(0)
        assert item.path.read_bytes() == _ROW


# Procesos locales reales sobre ELF sellado, sin SQL ni PostgreSQL.
@pytest.mark.parametrize("fault", ["limit", "timeout", "diagnostic", "unterminated", "exit", "long_line"])
def test_H41_process_limits(fault):
    code = {
        "limit": "import os; os.write(1,b'x\\n'*1000000)",
        "timeout": "import time; time.sleep(30)",
        "diagnostic": "import os; os.write(2,b'error')",
        "unterminated": "import os; os.write(1,b'end')",
        "exit": "raise SystemExit(1)",
        "long_line": "import os; os.write(1,b'x'*2200000+b'\\n')",
    }[fault]
    with ExitStack() as stack:
        binary = Path(sys.executable).resolve().read_bytes()
        tool = materials.seal(stack, BytesIO(binary), len(binary), sha256(binary).hexdigest(), executable=True)
        limit = 3 * extract.MIB if fault == "long_line" else 1024
        with pytest.raises(MaterialError):
            with extract.output(tool, ["-I", "-S", "-c", code], (), monotonic() + (0.5 if fault == "timeout" else 5),
                                limit) as lines:
                list(lines)
