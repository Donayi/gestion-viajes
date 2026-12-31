"""3.H.4.7. Sólo --version, sin fixtures de base, paquetes ni escritor."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import signal
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace

import pytest

from app.services import restore_extract as extract, restore_materials as materials
from app.services.backup_package import sha256_file


_BINARY = Path("/usr/lib/postgresql/16/bin/pg_restore")
_LIMIT = 4096
_TIMEOUT = 10


def _sanitize(raw):
    text = raw.decode("utf-8", "backslashreplace")
    text = re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://\S+", "<URI>", text)
    text = re.sub(r"(?i)\b(?:password|pgpassword|secret|token|authorization|user|host|dbname)\s*[:=].*",
                  "<REDACTED>", text)
    text = re.sub(r"""(["'])(?:/|\.\.?/)[^\n]*?\1""", r"\1<PATH>\1", text)
    return re.sub(r"""(?<!\w)(?:/|\.\.?/)[^\s'":,;]*""", "<PATH>", text)


def _issuer(stderr, isolated):
    if not stderr:
        return "sin stderr"
    if any(s in stderr for s in (b"error while loading shared libraries", b"symbol lookup error",
                                 b"ld.so:", b"cannot open shared object file", b"failed to map segment",
                                 b"version lookup error")):
        return "cargador dinamico"
    if isolated and b'Traceback (most recent call last)' in stderr:
        for n, line in enumerate(extract._LAUNCH.splitlines(), 1):
            if f'File "<string>", line {n},'.encode() in stderr:
                if "os.execv(" in line:
                    return "Python/execv"
                if "resource.setrlimit(" in line:
                    return "Python/setrlimit"
        return "Python"
    if b"Fatal Python error" in stderr or b"Python path configuration" in stderr:
        return "Python"
    if re.search(rb"(?m)^(?:pg_restore|(?:/proc/self/fd/)?[0-9]+): (?:error|warning|fatal|detail|hint):", stderr):
        return "PostgreSQL"
    return "no determinado"


def _collect(proc):
    deadline = monotonic() + _TIMEOUT
    buffers = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    reason = None
    try:
        with DefaultSelector() as selector:
            for pipe in buffers:
                selector.register(pipe, EVENT_READ)
            while selector.get_map() and not reason:
                left = deadline - monotonic()
                if left <= 0:
                    reason = "timeout"
                    break
                for key, _ in selector.select(left):
                    buf = buffers[key.fileobj]
                    chunk = os.read(key.fd, _LIMIT - len(buf) + 1)
                    if not chunk:
                        selector.unregister(key.fd)
                    elif len(buf) + len(chunk) > _LIMIT:
                        buf.extend(chunk[:_LIMIT - len(buf)])
                        reason = "limite_stdout" if key.fileobj is proc.stdout else "limite_stderr"
                        break
                    else:
                        buf.extend(chunk)
        if not reason:
            try:
                proc.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                reason = "timeout"
    finally:
        if proc.poll() is None:
            try:
                if proc.args[0] == sys.executable:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
    return bytes(buffers[proc.stdout]), bytes(buffers[proc.stderr]), reason


def _probe(tool, isolated):
    # Misma ruta del mismo fd. Drenar ambos canales antes del veredicto permite
    # conservar el código natural de salida y los fragmentos de un traceback.
    command = [str(tool.path), "--version"]
    if isolated:
        command = [sys.executable, "-I", "-S", "-c", extract._LAUNCH, *command]
    result = {"mode": "3.H.4" if isolated else "3.F", "exit": None}
    try:
        with subprocess.Popen(
            command, pass_fds=(tool.fd,), env={"LC_ALL": "C"}, start_new_session=isolated,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        ) as proc:
            stdout, stderr, reason = _collect(proc)
            result.update(exit=proc.returncode, interruption=reason,
                          stdout=_sanitize(stdout), stderr=_sanitize(stderr),
                          stdout_bytes=len(stdout), stderr_bytes=len(stderr),
                          issuer=_issuer(stderr, isolated))
            exact = (f'could not resolve path "/proc/self/fd/{tool.fd}" to absolute form: '
                     'No such file or directory\n').encode("ascii")
            if stderr == exact:
                result.update(issuer="PostgreSQL", exact_fd=True)
            ok = (reason is None and proc.returncode == 0 and stderr in (b"", exact) and b"\0" not in stdout
                  and re.search(rb"\(PostgreSQL\) 16\b", stdout) is not None)
            return result, ok, stdout
    except OSError as error:
        result.update(issuer="inicio Python" if isolated else "exec directo",
                      errno=error.errno, diagnosis=os.strerror(error.errno) if error.errno else "OSERROR")
        return result, False, None


def test_H47_same_sealed_pg_restore_version():
    with ExitStack() as stack:
        tool = materials.from_file(stack, _BINARY, sha256_file(_BINARY), executable=True)
        with tool.path.open("rb") as binary:
            assert binary.read(4) == b"\x7fELF"
        direct, direct_ok, first = _probe(tool, False)
        isolated, isolated_ok, second = _probe(tool, True)
        identical = first is not None and first == second
        print("H47_VERSION=" + json.dumps({
            "elf_sha256": tool.sha256, "same_stdout": identical,
            "direct": direct, "isolated": isolated,
        }, ensure_ascii=True))
        if not (direct_ok and isolated_ok and identical):
            pytest.fail("H47: invocaciones no conformes. Consultar H47_VERSION.", pytrace=False)
        for mode in (True, False):
            with extract.pg_restore_output(
                tool, ["--version"], (), monotonic() + _TIMEOUT, _LIMIT, direct=mode,
            ) as lines:
                assert b"".join(lines) == first


_EXACT = b'could not resolve path "/proc/self/fd/12" to absolute form: No such file or directory\n'
_VERSION = b"pg_restore (PostgreSQL) 16.16\n"


@pytest.mark.parametrize("case,diagnostic,code,accepted", [
    ("silent", b"", 0, True),
    ("exact", _EXACT, 0, True),
    ("fragmented", _EXACT, 0, True),
    ("wrong_fd", _EXACT.replace(b"/12", b"/13"), 0, False),
    ("additional", _EXACT + b"warning\n", 0, False),
    ("duplicate", _EXACT * 2, 0, False),
    ("truncated", _EXACT[:-1], 0, False),
    ("changed", _EXACT.replace(b"resolve", b"RESOLVE"), 0, False),
    ("generic_error", b"No such file or directory\n", 0, False),
    ("nul", _EXACT[:-1] + b"\0", 0, False),
    ("exit", _EXACT, 1, False),
    ("generic_launcher", _EXACT, 0, False),
    ("stdout_limit", _EXACT, 0, False),
    ("stdout_nul", _EXACT, 0, False),
    ("stdout_partial", _EXACT, 0, False),
])
def test_H49_channels(monkeypatch, case, diagnostic, code, accepted):
    expected = extract._resolution_message("/proc/self/fd/12")
    assert expected == _EXACT
    stdout = {"stdout_nul": b"\0\n", "stdout_partial": _VERSION[:-1]}.get(case, _VERSION)
    limit = len(_VERSION) - int(case == "stdout_limit")
    with ExitStack() as stack:
        def pipe(data):
            reader, writer = os.pipe()
            stream = stack.enter_context(os.fdopen(reader, "rb", buffering=0))
            with os.fdopen(writer, "wb") as sink:
                sink.write(data)
            return stream

        proc = SimpleNamespace(stdout=pipe(stdout), stderr=pipe(diagnostic), wait=lambda timeout: code)
        read = os.read

        def fragmented(fd, size):
            return read(fd, min(size, 1) if fd == proc.stderr.fileno() else size)

        if case in ("fragmented", "additional", "truncated", "wrong_fd"):
            monkeypatch.setattr(os, "read", fragmented)
        args = () if case == "generic_launcher" else (expected,)
        lines = extract._lines(proc, monotonic() + _TIMEOUT, limit, *args)
        if accepted:
            assert list(lines) == [_VERSION]
        else:
            with pytest.raises(materials.MaterialError):
                list(lines)
