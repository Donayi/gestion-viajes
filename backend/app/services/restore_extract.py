"""Lectura limitada de pg_restore sellado, sin destino ni intérprete de comandos."""
from contextlib import contextmanager
import os
from selectors import DefaultSelector, EVENT_READ
import signal
import subprocess
import sys
from time import monotonic

from app.services.restore_materials import Material, require


MIB = 1024 * 1024
MAX_TOC = MIB
MAX_SECTION = 4 * MIB
MAX_LINE = 2 * MIB
MAX_DATA = 256 * MIB

# Aplicar los límites en un proceso aislado antes de exec, sin preexec_fn en el servidor.
_LAUNCH = """
import os, resource, sys
for kind, value in [(resource.RLIMIT_AS, 256*1024**2), (resource.RLIMIT_CORE, 0),
                    (resource.RLIMIT_NOFILE, 128), (resource.RLIMIT_CPU, 120)]:
    resource.setrlimit(kind, (value, value))
os.execv(sys.argv[1], sys.argv[1:])
"""


def remaining(deadline):
    seconds = deadline - monotonic()
    require(seconds > 0)
    return seconds


def _lines(process, deadline, limit, expected_stderr=b""):
    pending = bytearray()
    diagnostic = bytearray()
    with DefaultSelector() as selector:
        selector.register(process.stdout, EVENT_READ)
        selector.register(process.stderr, EVENT_READ)
        while selector.get_map():
            for key, _ in selector.select(remaining(deadline)):
                is_error = key.fileobj is process.stderr
                available = len(expected_stderr) - len(diagnostic) if is_error else limit
                chunk = os.read(key.fd, min(65536, available + 1))
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if is_error:
                    require(len(chunk) <= available)
                    diagnostic.extend(chunk)
                    require(expected_stderr.startswith(diagnostic))
                    continue
                require(key.fileobj is process.stdout and len(chunk) <= limit and b"\0" not in chunk)
                limit -= len(chunk)
                start = 0
                while (end := chunk.find(b"\n", start)) >= 0:
                    pending.extend(chunk[start:end + 1])
                    require(len(pending) <= MAX_LINE)
                    yield bytes(pending)
                    pending.clear()
                    start = end + 1
                pending.extend(chunk[start:])
                require(len(pending) <= MAX_LINE)
    require(not diagnostic or diagnostic == expected_stderr)
    require(not pending and process.wait(timeout=remaining(deadline)) == 0)


def _resolution_message(path):
    # PostgreSQL 16, normalize_exec_path(), LC_ALL=C. Incluye el LF final.
    return f'could not resolve path "{path}" to absolute form: No such file or directory\n'.encode("ascii")


def pg_restore_output(tool, args, inherited, deadline, limit, *, direct=False):
    """Sólo para el ELF cotejado con ToolPin por _open_tool. Nunca admite conexión."""
    require(type(tool) is Material and os.pread(tool.fd, 4, 0) == b"\x7fELF")
    path = str(tool.path)
    require(path == f"/proc/self/fd/{tool.fd}")
    paths = [f"/proc/self/fd/{fd}" for fd in inherited]
    argv = list(map(str, args))
    options = ["--file=/dev/stdout", "--no-owner", "--no-privileges"]
    require((not paths and argv == ["--version"])
            or (len(paths) == 1 and argv == ["--list", paths[0]])
            or (not direct and len(paths) == 1 and any(
                argv == [*options, "--section=" + section, paths[0]] for section in ("pre-data", "post-data")))
            or (not direct and len(paths) == 2
                and argv == [*options, "--section=data", "--use-list", paths[1], paths[0]]))
    return _output(tool, argv, inherited, deadline, limit, direct, _resolution_message(path))


def output(tool, args, inherited, deadline, limit):
    """El lanzador genérico sigue rechazando cualquier byte por stderr."""
    return _output(tool, args, inherited, deadline, limit, False, b"")


@contextmanager
def _output(tool, args, inherited, deadline, limit, direct, expected_stderr):
    """El consumidor debe agotar la salida y comprobar el cierre de ambos canales."""
    remaining(deadline)
    command = [str(tool.path), *args]
    if not direct:
        command = [sys.executable, "-I", "-S", "-c", _LAUNCH, *command]
    with subprocess.Popen(
        command, env={"LC_ALL": "C"}, pass_fds=(tool.fd, *inherited), start_new_session=not direct,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    ) as process:
        stream = _lines(process, deadline, limit, expected_stderr)
        try:
            yield stream
            require(next(stream, None) is None)
        finally:
            stream.close()
            if process.poll() is None:
                try:
                    if direct:
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
