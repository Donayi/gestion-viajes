"""3.H.2.1: caracterización de fixtures PG16. No ejecuta SQL de un archivo."""
import json
import re
import subprocess

from app.services import backup_service, restore_service
from app.services.restore_profile import COPY_HEADER as _COPY, SEQUENCE_SET as _SET, Profile, VERSION, require
from app.services.restore_catalog import catalog, sequence_states


def declarations(conn, metadata, observed):
    require([row[0] for row in observed["functions"]] == ["prevent_bitacora_mutation"])
    require([row[:2] for row in observed["triggers"]] == [("bitacora_eventos", "trg_bitacora_eventos_immutable")])
    tables = {t.name: t for t in metadata.tables.values() if t.schema in (None, "public")}
    actual = {name: [] for name in tables}
    for table, _, column, *_ in observed["columns"]:
        actual[table].append(column)
    require(set(tables) == {r[0] for r in observed["relations"] if r[1] == "r"})
    require({(r[8], r[9]) for r in observed["sequences"]} == {
        (name, col.name) for name, table in tables.items() for col in table.columns
        if col.primary_key and col.autoincrement is True
    })
    require(len(observed["sequences"]) == 26 and len(tables) == 27)
    for name, table in tables.items():
        require(set(table.columns.keys()) <= set(actual[name]))
    # Declaraciones originales separadas del esquema efectivo tras el bootstrap.
    from sqlalchemy.schema import CreateTable, CreateIndex
    return {
        name: dict(ddl=str(CreateTable(table).compile(dialect=conn.dialect)),
                   indexes=sorted(str(CreateIndex(i).compile(dialect=conn.dialect)) for i in table.indexes),
                   bootstrap_columns=sorted(set(actual[name]) - set(table.columns.keys())))
        for name, table in sorted(tables.items())
    }


def _section(binary, archive, section):
    # Archivo a stdout, sin --dbname, credenciales, psql ni ejecución del texto.
    result = subprocess.run(
        [binary, "--file=/dev/stdout", "--section=" + section, "--no-owner", "--no-privileges", archive],
        env={"LC_ALL": "C"}, capture_output=True, check=True, timeout=30,
    ).stdout
    require(len(result) <= 16 * 1024**2 and b"control_respaldo" not in result)
    # PG16 actualizado introduce un par de metacomandos con clave aleatoria.
    keys = re.findall(rb"(?m)^\\(un)?restrict ([A-Za-z0-9]+)$", result)
    if keys:
        require(keys == [(b"", keys[0][1]), (b"un", keys[0][1])])
        result = re.sub(rb"(?m)^(\\(?:un)?restrict )([A-Za-z0-9]+)$", rb"\g<1><key>", result)
    return result


def data_layout(script, columns, expected_counts, expected_states):
    lines = iter(script.split(b"\n"))
    layout, copies, states = [], {}, {}
    for line in lines:
        copy = _COPY.fullmatch(line)
        setting = _SET.fullmatch(line)
        if copy:
            name = copy[1].decode()
            fields = []
            for token in copy[2].split(b", "):
                require(re.fullmatch(rb'([a-z_][a-z0-9_]*|"[a-z_][a-z0-9_]*")', token))
                fields.append(token.decode().strip('"'))
            require(name not in copies and columns.get(name) == fields)
            count = 0
            for row in lines:
                if row == b"\\.":
                    break
                require(len(row.split(b"\t")) == len(fields))
                count += 1
            else:
                raise ValueError("COPY_INCOMPLETO")
            copies[name] = count
        elif setting:
            name = setting[1].decode()
            require(name not in states)
            states[name] = (int(setting[2]), setting[3] == b"true")
            line = b"SEQUENCE SET " + setting[1]
        else:
            require(not line.startswith((b"COPY ", b"SELECT pg_catalog.setval", b"\\.")))
        layout.append(line)
    require(copies == expected_counts and states == expected_states)
    return b"\n".join(layout)


def characterize(binary, archive, inventory, observed, counts, states):
    toc = restore_service._run_pg_restore_list(binary, archive, timeout_seconds=30)
    backup_service.validate_restore_toc(toc, inventory)
    entries = restore_service._semantic_toc_entries(toc)
    require(all("control_respaldo" not in e for e in entries))
    require(len({e.split(";", 1)[0] for e in entries}) == len(entries))
    logical = tuple(re.sub(r"^\d+;\s+\d+\s+\d+\s+", "", e) for e in entries)
    pre, data, post = (_section(binary, archive, phase) for phase in ("pre-data", "data", "post-data"))
    columns = {}
    for table, _, column, *_ in observed["columns"]:
        columns.setdefault(table, []).append(column)
    layout = data_layout(data, columns, counts, states)
    return Profile(VERSION, json.dumps(observed, sort_keys=True), logical, pre, post, layout)
