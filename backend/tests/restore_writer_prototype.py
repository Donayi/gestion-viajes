"""3.G.1 exclusivamente para la muestra de dos filas de db_test. Sin API productiva."""
from contextlib import contextmanager
import os
import re
import subprocess

from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.services import restore_executor as executor
from app.services.restore_writer_identity import Rejected, Target as TLSTarget, _url, check, distinct, require


class Target(TLSTarget):
    def options(self):
        if self.ca is None:
            options = self._options()
            require(os.getenv("G1_DOCKER_ONLY") == "1" and not os.getenv("G1_TLS_CA"))
            return dict(options, sslmode="disable")
        return super().options()


# Sólo la gramática emitida para el fixture. Ninguna línea se ejecuta como SQL.
_HEADER = {
    b"SET statement_timeout = 0;", b"SET lock_timeout = 0;",
    b"SET idle_in_transaction_session_timeout = 0;", b"SET client_encoding = 'UTF8';",
    b"SET standard_conforming_strings = on;", b"SELECT pg_catalog.set_config('search_path', '', false);",
    b"SET check_function_bodies = false;", b"SET xmloption = content;",
    b"SET client_min_messages = warning;", b"SET row_security = off;",
    b"SET default_tablespace = '';", b"SET default_table_access_method = heap;",
}
_DDL = [b"CREATE TABLE public.viajes (", b"    id integer,", b"    destino text", b");"]
_COPY = b"COPY public.viajes (id, destino) FROM stdin;"


def copy_block(script):
    require(len(script) <= 65536 and b"\r" not in script and b"\0" not in script)
    lines = iter(script.split(b"\n"))
    key = None
    state = "header"
    rows = []
    for line in lines:
        if state == "data":
            if line == b"\\.":
                state = "end"
            else:
                require(re.fullmatch(rb"[0-9]+\t[^\t]+", line))
                rows.append(line + b"\n")
            continue
        if not line or line.startswith(b"--"):
            continue
        if state == "header" and line in _HEADER:
            continue
        if state == "header" and key is None and re.fullmatch(rb"\\restrict [a-zA-Z0-9]+", line):
            key = line.split()[1]
        elif state == "header" and line == _DDL[0]:
            require([next(lines, None) for _ in range(3)] == _DDL[1:])
            state = "copy"
        elif state == "copy" and line == _COPY:
            state = "data"
        elif state == "end" and key and line == b"\\unrestrict " + key:
            state = "closed"
        else:
            raise Rejected("G1_UNSUPPORTED_SCRIPT")
    require(state == ("closed" if key else "end") and len(rows) == 2)
    return b"".join(rows)


def generate(m):
    # Sin DSN, entorno heredado, shell ni psql. Sólo salida de archivo a stdout.
    return subprocess.run(
        [m.tool.path, "--file=/dev/stdout", "--no-owner", "--no-privileges", "--no-comments",
         "--no-tablespaces", "--exit-on-error", "--use-list", m.execution_list.path, m.dump.path],
        env={"LC_ALL": "C"}, pass_fds=m.pass_fds, check=True, timeout=10, capture_output=True,
    ).stdout


@contextmanager
def writer(m, target, source):
    url = _url(m)
    require(source.url.host == "db_test" and source.url.database == "logistica_test")
    with source.connect() as db:
        origin = executor._identity(db, source.url).system_identifier
    engine = create_engine(url, poolclass=NullPool, connect_args=target.options(),
                           isolation_level="READ COMMITTED")
    try:
        # NullPool cierra el socket y libera la reserva incluso tras un rollback.
        with engine.connect() as conn, conn.begin():
            identity = executor._identity(conn, url)
            distinct(origin, identity.system_identifier)
            require(identity.address == target.address and identity.system_identifier == m.authorization.system_identifier)
            if not conn.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one():
                raise Rejected("G1_RESERVATION_BUSY")
            reservation = executor.RecoveryReservation(
                url.host, SecretStr(url.password), identity, conn, conn.connection.driver_connection,
            )
            token = check(reservation, target, m, origin)
            executor._check_empty(conn)
            yield reservation, origin, token
            require(check(reservation, target, m, origin) == token)
    finally:
        engine.dispose()


def apply(m, target, source):
    data = copy_block(generate(m))
    with writer(m, target, source) as lease:
        return write(m, target, lease, data)


def write(m, target, lease, data):
    reservation, origin, token = lease
    require(check(reservation, target, m, origin) == token)
    conn = reservation._session
    executor._check_empty(conn)
    conn.exec_driver_sql("CREATE TABLE public.viajes (id integer, destino text)")
    require(check(reservation, target, m, origin) == token)
    with reservation._driver.cursor() as cursor:
        with cursor.copy("COPY public.viajes (id, destino) FROM STDIN") as stream:
            stream.write(data)
        cursor.execute("SELECT pg_backend_pid(), pg_current_xact_id()::text")
        require(cursor.fetchone() == token)
    require(check(reservation, target, m, origin) == token)
    require(conn.exec_driver_sql("SELECT * FROM public.viajes ORDER BY id").all() == [(1, "A"), (2, "B")])
    return token
