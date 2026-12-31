"""Perfil PG16 de H2.1. La huella esperada procede de una política independiente."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

VERSION = "dafreq/public/pg16/h2.1"


def require(condition):
    if not condition:
        raise ValueError("PERFIL_NO_AUTORIZADO")


@dataclass(frozen=True, slots=True)
class Profile:
    version: str
    catalog_json: str
    toc: tuple[str, ...]
    pre: bytes
    post: bytes
    data_layout: bytes

    def verify(self, candidate):
        require(self.version == VERSION and type(candidate) is Profile and candidate == self)

    def fingerprints(self):
        return {name: sha256(value).hexdigest() for name, value in {
            "catalog": self.catalog_json.encode(), "toc": "\n".join(self.toc).encode(),
            "pre": self.pre, "post": self.post, "data_layout": self.data_layout,
        }.items()}

    def digest(self):
        data = json.dumps([self.version, self.fingerprints()], sort_keys=True, separators=(",", ":"))
        return sha256(data.encode()).hexdigest()

    def contract(self, expected_digest):
        require(self.version == VERSION and self.digest() == expected_digest)
        catalog = json.loads(self.catalog_json)
        sizes = dict(columns=320, constraints=115, indexes=51, sequences=26, functions=1, triggers=1)
        require(all(len(catalog[key]) == size for key, size in sizes.items()))
        columns = {}
        for table, _, column, *_ in catalog["columns"]:
            columns.setdefault(table, []).append(column)
        sequences = {row[0]: (row[4], row[5]) for row in catalog["sequences"]}
        require(len(columns) == 27 and len(sequences) == 26)
        require(all(len(set(fields)) == len(fields) for fields in columns.values()))
        return columns, sequences


COPY_HEADER = re.compile(rb'COPY public\.([a-z0-9_]+) \((.+)\) FROM stdin;')
SEQUENCE_SET = re.compile(rb"SELECT pg_catalog\.setval\('public\.([a-z0-9_]+)', (-?[0-9]+), (true|false)\);")
