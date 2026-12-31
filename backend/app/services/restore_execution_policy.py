"""Política H6.2 suministrada por despliegue, sin descubrimiento del destino."""
from hashlib import sha256
from ipaddress import ip_address
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.bitacora import serialize_audit_json
from app.schemas.respaldo import HuellaInterna
from app.schemas.restauracion_evidencia import Closed
from app.services.restore_profile import VERSION


Oid = Annotated[int, Field(ge=1, le=4294967295)]
Name = Annotated[str, Field(pattern=r"^[a-z_][a-z_0-9]{0,62}$")]
Limit = Annotated[int, Field(gt=0, le=2**63 - 1)]


class Destination(Closed):
    host: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,251}[a-z0-9]$")
    address: str
    port: int = Field(ge=1, le=65535)
    system_identifier: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    database: Name
    database_oid: Oid
    role: Name
    role_oid: Oid
    schema_name: Literal["public"]
    schema_oid: Oid

    @model_validator(mode="after")
    def validate_identity(self):
        address = ip_address(self.address)
        if (str(address) != self.address or "%" in self.address or address.is_unspecified
                or address.is_multicast or int(self.system_identifier) >= 2**64 or ".." in self.host):
            raise ValueError("DESTINATION_INVALID")
        return self


class Limits(Closed):
    max_entries: Limit
    max_package_bytes: Limit
    max_uncompressed_bytes: Limit
    max_compression_ratio: int = Field(gt=1, le=2**31 - 1)
    stream_chunk_bytes: Limit
    operation_timeout_seconds: Limit
    max_copy_bytes: int = Field(gt=0, le=10_000_000)
    max_rows: int = Field(gt=0, le=100_000)
    statement_timeout_ms: int = Field(gt=0, le=10_000)
    lock_timeout_ms: int = Field(gt=0, le=3_000)


class PhysicalPolicy(Closed):
    version: Literal[1]
    modalidad: Literal["FISICA_ESTRUCTURADA"]
    postgres_major: Literal[16]
    perfil_version: Literal[VERSION]
    perfil_sha256: HuellaInterna
    pg_restore_sha256: HuellaInterna
    ca_sha256: HuellaInterna
    tls: Literal["verify-full"]
    destino: Destination
    limites: Limits

    def canonical(self):
        return serialize_audit_json(self.model_dump(mode="json")).encode()

    def digest(self):
        return sha256(self.canonical()).hexdigest()


class PolicyArchive:
    """Copias canónicas indexadas por pines externos. No registra candidatos al leer."""

    def __init__(self, artifacts: dict[str, bytes], *, active: str):
        checked = {}
        for pin, raw in artifacts.items():
            if type(raw) is not bytes or len(raw) > 8192 or sha256(raw).hexdigest() != pin:
                raise ValueError("POLICY_INVALID")
            policy = PhysicalPolicy.model_validate_json(raw)
            if policy.canonical() != raw:
                raise ValueError("POLICY_INVALID")
            checked[pin] = raw
        if active not in checked:
            raise ValueError("POLICY_UNKNOWN")
        self._artifacts = MappingProxyType(checked)
        self._active = active

    @property
    def active(self):
        return self.resolve(self._active)

    def resolve(self, pin):
        raw = self._artifacts.get(pin)
        if raw is None or sha256(raw).hexdigest() != pin:
            raise ValueError("POLICY_UNKNOWN")
        return PhysicalPolicy.model_validate_json(raw)
