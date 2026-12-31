"""H4.1. Preparación sin conexión. Ningún texto del archivo se ejecuta como SQL."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import re
from typing import TYPE_CHECKING

from app.services import restore_extract as extract, restore_materials as materials, restore_service
from app.services.restore_materials import Material, require
from app.services.restore_profile import COPY_HEADER, SEQUENCE_SET, Profile

if TYPE_CHECKING:
    from app.services.restore_execution_plan import Authorization


@dataclass(frozen=True, slots=True)
class TableData:
    name: str
    columns: tuple[str, ...]
    rows: int
    content: Material

    @property
    def length(self):
        return self.content.size

    @property
    def sha256(self):
        return self.content.sha256


@dataclass(frozen=True, slots=True)
class SequenceState:
    name: str
    last_value: int
    is_called: bool


@dataclass(frozen=True, slots=True)
class PreparedPayload:
    authorization: Authorization
    profile_version: str
    tables: tuple[TableData, ...]
    sequences: tuple[SequenceState, ...]

    def check(self):
        for table in self.tables:
            require(table.content.path)


def _match(line, expected, key):
    # Sólo se permite la clave aleatoria en las dos posiciones del perfil confiable.
    if expected == b"\\restrict <key>\n":
        match = re.fullmatch(rb"\\restrict ([A-Za-z0-9]{1,256})\n", line)
        require(key is None and match)
        return match[1]
    if expected == b"\\unrestrict <key>\n":
        require(key and line == b"\\unrestrict " + key + b"\n")
        return None
    require(line == expected)
    return key


def _compare(stream, expected):
    key = None
    for line in BytesIO(expected):
        key = _match(next(stream, b""), line, key)
    require(key is None and next(stream, None) is None)


def _rows(stream, width, count, deadline):
    seen = 0
    for row in stream:
        extract.remaining(deadline)
        if row == b"\\.\n":
            require(seen == count)
            return
        seen += 1
        require(seen <= count and row.endswith(b"\n") and b"\r" not in row
                and b"\0" not in row and row.count(b"\t") == width - 1)
        row.decode("utf-8", "strict")
        for value in row[:-1].split(b"\t"):
            if value != b"\\N" and b"\\" in value:
                # COPY text producido por pg_dump. Rechazar otros escapes y terminadores.
                for escape in re.finditer(rb"\\(.|$)", value):
                    require(escape[1] in (b"b", b"f", b"n", b"r", b"t", b"v", b"\\"))
        yield row
    require(False)


def _data(stack, stream, layout, columns, counts, bounds, deadline):
    tables, states = {}, {}
    key = None
    require(counts.keys() == columns.keys())
    for expected in BytesIO(layout):
        line = next(stream, b"")
        if expected.startswith(b"SEQUENCE SET "):
            match = SEQUENCE_SET.fullmatch(line[:-1])
            require(match and line.endswith(b"\n") and expected == b"SEQUENCE SET " + match[1] + b"\n")
            name = match[1].decode()
            require(name in bounds and name not in states and len(match[2]) <= 20)
            value = int(match[2])
            require(bounds[name][0] <= value <= bounds[name][1] and str(value).encode() == match[2])
            states[name] = SequenceState(name, value, match[3] == b"true")
            continue
        key = _match(line, expected, key)
        if expected.startswith(b"COPY "):
            match = COPY_HEADER.fullmatch(line[:-1])
            require(match)
            name = match[1].decode()
            fields = tuple(token.decode().strip('"') for token in match[2].split(b", "))
            require(name not in tables and name in columns and fields == tuple(columns[name]))
            rows = _rows(stream, len(fields), counts[name], deadline)
            count, content = materials.seal_rows(stack, rows)
            tables[name] = TableData(name, fields, count, content)
    require(key is None and next(stream, None) is None)
    require(tables.keys() == columns.keys() and states.keys() == bounds.keys())
    return tuple(tables.values()), tuple(states.values())


def _selection(stack, auth, profile, dump, toc, tool, deadline):
    require(toc.size <= extract.MAX_TOC)
    with extract.pg_restore_output(tool, ["--list", dump.path], (dump.fd,), deadline, extract.MAX_TOC) as lines:
        actual = b"".join(lines).decode()
    entries = restore_service._validate_and_compare_toc(
        actual, toc.path.read_bytes().decode(), inventory=auth.inventory,
    )
    return _select_entries(stack, entries, profile.toc)


def _select_entries(stack, entries, trusted):
    require(len(entries) == len(trusted))
    ids, selected = set(), []
    objects = {"TABLE DATA": set(), "SEQUENCE SET": set()}
    for entry, expected in zip(entries, trusted, strict=True):
        match = re.fullmatch(r"([1-9][0-9]{0,9}); [0-9]+ [0-9]+ (.+)", entry)
        require(match and int(match[1]) <= 2147483647 and match[1] not in ids and match[2] == expected)
        ids.add(match[1])
        if expected.startswith(("TABLE DATA public ", "SEQUENCE SET public ")):
            kind, name = expected.split(" public ", 1)
            objects[kind].add(name.split()[0])
            selected.append(entry)
    require(len(selected) == 53 and len(objects["TABLE DATA"]) == 27 and len(objects["SEQUENCE SET"]) == 26)
    raw = ("\n".join(selected) + "\n").encode()
    return materials.seal(stack, BytesIO(raw), len(raw), sha256(raw).hexdigest())


def prepare(stack, auth, profile, manifest, tool, dump, toc, deadline):
    require(type(profile) is Profile)
    columns, bounds = profile.contract(auth.profile_digest)
    counts = {item["name"]: item["row_count"] for item in manifest["tables"]}
    require(len(counts) == len(manifest["tables"]) and all(t["schema"] == "public" for t in manifest["tables"]))
    require(set(columns) == auth.inventory.tables and set(bounds) == auth.inventory.sequences)
    options = ["--file=/dev/stdout", "--no-owner", "--no-privileges"]
    with ExitStack() as local:
        selection = _selection(local, auth, profile, dump, toc, tool, deadline)
        for phase, reference in (("pre-data", profile.pre), ("post-data", profile.post)):
            args = [*options, "--section=" + phase, dump.path]
            with extract.pg_restore_output(tool, args, (dump.fd,), deadline, extract.MAX_SECTION) as lines:
                _compare(lines, reference)
        args = [*options, "--section=data", "--use-list", selection.path, dump.path]
        limit = min(extract.MAX_DATA, auth.limits.max_uncompressed_bytes)
        if auth.history is not None:
            # Cota conservadora: incluye también las cabeceras y estados de secuencia.
            limit = min(limit, auth.history.policy.limites.max_copy_bytes)
        with extract.pg_restore_output(tool, args, (dump.fd, selection.fd), deadline, limit) as lines:
            tables, states = _data(stack, lines, profile.data_layout, columns, counts, bounds, deadline)
    extract.remaining(deadline)
    return PreparedPayload(auth, profile.version, tables, states)
