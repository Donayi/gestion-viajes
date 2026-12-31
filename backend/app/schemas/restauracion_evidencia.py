"""H6.2. Archivo privado T0, independiente de la fila operativa."""
from datetime import timedelta
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.backup_format import supported_format_version
from app.schemas.respaldo import HuellaInterna
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


KeyId = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")]
Username = Annotated[str, Field(min_length=1, max_length=150)]
ActorId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$")]


class Actor(Closed):
    actor_original_id: ActorId
    actor_username_snapshot: Username
    actor_role_snapshot: Literal["ADMIN"]
    actor_nombre_snapshot: str = Field(min_length=1, max_length=200)
    actor_source: Literal["USER"]

    @field_validator("actor_username_snapshot", "actor_nombre_snapshot")
    @classmethod
    def safe_snapshot(cls, value):
        if (not value.strip() or not re.fullmatch(r"[\w .@'’+-]+", value)
                or re.search(r"(?i)\bbearer\s|eyJ[\w-]+\.[\w-]+\.[\w-]+", value)):
            raise ValueError("SNAPSHOT_INVALID")
        return value


class Operation(Actor):
    id_operacion: UUID
    id_respaldo: UUID
    idempotency_key: str
    created_at: AwareDatetime
    actor_captured_at: AwareDatetime


class Backup(Closed):
    format_version: int
    sha256: HuellaInterna
    size_bytes: int = Field(gt=0, le=2**63 - 1)
    nombre_archivo: str

    @model_validator(mode="after")
    def validate_backup(self):
        if not supported_format_version(self.format_version) or not self.nombre_archivo.isascii():
            raise ValueError("BACKUP_INVALID")
        return self


class Confirmation(Closed):
    """Entrada transitoria. Sólo su compromiso autenticado se archiva."""
    id_confirmacion: UUID
    id_respaldo: UUID
    actor_original_id: ActorId
    actor_username_snapshot: Username
    actor_role_snapshot: Literal["ADMIN"]
    created_at: AwareDatetime
    expires_at: AwareDatetime
    token_hash: HuellaInterna = Field(repr=False)
    confirmation_phrase_hash: HuellaInterna = Field(repr=False)
    consumed_at: AwareDatetime | None


class Original(Closed):
    version_evidencia: Literal[1]
    tipo_evidencia: Literal["ADMISION_ORIGINAL_V2"]
    id_clave: KeyId
    id_clave_huellas: KeyId
    id_clave_base: KeyId
    version_huellas: Literal[1]
    operacion: Operation
    admision: V2
    respaldo: Backup
    version_politica_fisica: Literal[1]
    politica_sha256: HuellaInterna
    confirmacion_huella: HuellaInterna
    request_id: UUID

    @property
    def resultado_json(self):
        return self.admision.model_dump(mode="json")

    @property
    def correlation_id(self):
        return self.admision.correlation_id

    @model_validator(mode="after")
    def pending(self):
        op = self.operacion
        if (self.admision.fase_coordinador != "ADMITIDA" or not self.request_id.int
                or op.id_operacion.version != 4 or self.admision.id_evento_admision.version != 4
                or op.created_at.utcoffset() != timedelta(0) or op.actor_captured_at.utcoffset() != timedelta(0)
                or op.created_at != op.actor_captured_at or int(op.actor_original_id) > 2147483647
                or not self.respaldo.nombre_archivo.endswith(f"-{op.id_respaldo}.dafreq-backup")):
            raise ValueError("ORIGINAL_INVALID")
        V2.leer_operacion(self.historical_row())
        return self

    def historical_row(self):
        # Proyección desechable para V2.leer_operacion y cierre_seguro_v2.
        from types import SimpleNamespace
        return SimpleNamespace(
            **self.operacion.model_dump(), tipo="RESTAURACION", estado="PENDIENTE",
            resultado_json=self.resultado_json, correlation_id=self.correlation_id,
            resultado_restauracion=None, error_codigo=None, worker_id=None, claimed_at=None,
            started_at=None, heartbeat_at=None, completed_at=None,
        )


class Evidence(Original):
    sello_admision_v2: HuellaInterna


class ManifestEvidence(Evidence):
    version_evidencia: Literal[2]
    manifiesto_sha256: HuellaInterna
