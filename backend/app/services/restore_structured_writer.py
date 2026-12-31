"""Estructura confiable, COPY nativo y verificacion del contenido sellado."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json

from psycopg import sql
from sqlalchemy import MetaData
from sqlalchemy.schema import AddConstraint, CreateIndex, CreateTable

from app.bootstrap import schema_bootstrap
from app.db.base import Base
from app.services import restore_catalog as inventory
from app.services.restore_payload import PreparedPayload
from app.services.restore_profile import Profile
from app.services.restore_writer_identity import require


@dataclass(frozen=True)
class Result:
    status: str
    phase: str
    writer: tuple | None = None
    reader: tuple | None = None
    cleanup_failed: bool = False
    error_type: str | None = None
    sqlstate: str | None = None


def _structure(conn, columns):
    # AddConstraint puede cambiar el comportamiento de compilación de la tabla.
    # Trabajar en metadata privada; las FK se validan cuando ya existen todas las filas.
    metadata = MetaData()
    tables = {t.name: t.to_metadata(metadata) for t in Base.metadata.tables.values()
              if t.schema in (None, "public")}
    require(tables.keys() == columns.keys())
    for name, table in tables.items():
        require([c.name for c in table.columns] == columns[name])
        conn.execute(CreateTable(table, include_foreign_key_constraints=[]))
    return tables


def _constraints(conn, tables):
    for table in tables.values():
        for index in sorted(table.indexes, key=lambda i: i.name):
            conn.execute(CreateIndex(index))
    for table in tables.values():
        for fk in sorted(table.foreign_key_constraints, key=lambda k: tuple(k.column_keys)):
            conn.execute(AddConstraint(fk))
    schema_bootstrap._install_bitacora_immutability(conn)


def _copy_sql(name, fields, direction):
    return sql.SQL("COPY public.{} ({}) ").format(
        sql.Identifier(name), sql.SQL(", ").join(map(sql.Identifier, fields)),
    ) + direction


def _load(driver, data, columns):
    # Comparación exacta como multiconjunto de líneas COPY. Límites adicionales del laboratorio.
    require(sum(t.length for t in data.tables) <= 10_000_000 and sum(t.rows for t in data.tables) <= 100_000)
    expected = {}
    with driver.cursor() as cursor:
        for table in data.tables:
            rows = Counter()
            digest = sha256()
            statement = _copy_sql(table.name, columns[table.name], sql.SQL("FROM STDIN"))
            with table.content.path.open("rb") as source, cursor.copy(statement) as stream:
                for row in source:
                    require(row.endswith(b"\n"))
                    digest.update(row)
                    rows[row] += 1
                    stream.write(row)
            require(sum(rows.values()) == table.rows and digest.hexdigest() == table.sha256)
            expected[table.name] = rows
    return expected


def _sequences(driver, states):
    with driver.cursor() as cursor:
        for name, (value, called) in states.items():
            cursor.execute("SELECT pg_catalog.setval(%s::regclass, %s, %s)",
                           (sql.Identifier("public", name).as_string(driver), value, called))
            require(cursor.fetchone() == (value,))


def _verify(conn, profile, columns, expected, states):
    observed = inventory.catalog(conn)
    require(json.dumps(observed, sort_keys=True) == profile.catalog_json)
    require(inventory.sequence_states(conn, observed) == states)
    require(conn.exec_driver_sql("SELECT to_regnamespace('control_respaldo') IS NULL").scalar_one())
    with conn.connection.driver_connection.cursor() as cursor:
        for name, fields in columns.items():
            pending = expected[name].copy()
            with cursor.copy(_copy_sql(name, fields, sql.SQL("TO STDOUT"))) as stream:
                for chunk in stream:
                    row = bytes(chunk)
                    require(pending[row] > 0)
                    pending[row] -= 1
            require(not any(pending.values()))


def _contract(data, profile, auth):
    require(type(data) is PreparedPayload and data.authorization is auth and type(profile) is Profile)
    require(data.profile_version == profile.version)
    columns, bounds = profile.contract(auth.profile_digest)
    require(len(data.tables) == len(columns) and {t.name for t in data.tables} == columns.keys())
    require(all(t.columns == tuple(columns[t.name]) for t in data.tables))
    states = {s.name: (s.last_value, s.is_called) for s in data.sequences}
    require(len(data.sequences) == len(states) and states.keys() == bounds.keys())
    for name, (value, called) in states.items():
        require(type(called) is bool and type(value) is int and bounds[name][0] <= value <= bounds[name][1])
    data.check()
    return columns, states


def _commit(transaction):
    transaction.commit()
