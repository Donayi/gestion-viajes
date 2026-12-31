"""K04 antes de T2. Este plan no concede permiso de escritura ni abre el destino."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, fields, replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from threading import RLock
from time import monotonic
from typing import Callable
from uuid import UUID
from zipfile import ZipFile

from pydantic import SecretStr

from app.crud import crud_respaldos as crud
from app.schemas.restauracion_v2 import ResultadoRestauracionInternoV2 as V2
from app.services import backup_package as package, backup_service, restore_claim
from app.services import restore_coordinator as control, restore_service as service
from app.services import restore_materials as materials
from app.services import restore_extract, restore_payload
from app.services.restore_profile import Profile, VERSION
from app.services.restore_admission import backup_identity, configuration_identity
from app.services.restore_materials import Material, MaterialError, require
from app.services.restore_admission_t0 import LaboratoryT0, manifest_commitment
from app.services.restore_execution_policy import PhysicalPolicy


@dataclass(frozen=True, slots=True)
class ToolPin:
    """Política de despliegue independiente del archivo y del PATH."""
    path: Path
    sha256: str


@dataclass(frozen=True, slots=True)
class DurableHistory:
    admission_id: UUID
    start_id: UUID
    admission_seal: str = field(repr=False)
    start_seal: str = field(repr=False)
    manifest_sha256: str
    policy: PhysicalPolicy


@dataclass(frozen=True, slots=True)
class Authorization:
    operation_id: UUID
    claim_id: UUID
    correlation_id: UUID
    backup_id: UUID
    sha256: str
    size: int
    filename: str
    relative_path: str
    format_version: int
    request_identity: str
    backup_identity: str
    configuration_identity: str
    storage: Path
    limits: package.PackageValidationLimits
    timeout: int
    tool: ToolPin
    inventory: backup_service.DatabaseInventory
    host: str
    port: int
    database: str
    user: str
    system_identifier: str
    profile_digest: str | None = None
    history: DurableHistory | None = None


@dataclass(frozen=True, slots=True)
class PreparedMaterials:
    authorization: Authorization
    tool: Material
    dump: Material
    toc: Material
    execution_list: Material
    database_url: SecretStr = field(repr=False)

    @property
    def pass_fds(self):
        return self.tool.fd, self.dump.fd, self.toc.fd, self.execution_list.fd

    def check(self):
        for item in (self.tool, self.dump, self.toc, self.execution_list):
            require(item.path)


@dataclass(frozen=True, slots=True)
class AuthorizedExecutionPlan:
    authorization: Authorization
    _dispatch: Callable = field(repr=False)

    def consume(self, *, operation_id: UUID, claim_id: UUID, backup_id: UUID, consumer: Callable):
        """Préstamo síncrono único. El consumidor debe esperar a sus hijos antes de retornar."""
        return self._dispatch(self.authorization, operation_id, claim_id, backup_id, consumer)


# Sólo durante el préstamo. Una copia del dataclass o un dispatch aportado por
# el llamador no demuestra que H6.6 haya emitido este plan.
_live = {}
_live_lock = RLock()


def _payload_identity(payload, *, verify_bytes=False):
    payload.check()
    tables, descriptors = [], []
    for table in payload.tables:
        item = table.content
        if verify_bytes:
            require(package.sha256_file(item.path) == item.sha256)
        descriptors.append((item.fd, item.device, item.inode))
        tables.append((table.name, table.columns, table.rows, table.length, table.sha256))
    states = [(s.name, s.last_value, s.is_called) for s in payload.sequences]
    raw = json.dumps([payload.profile_version, tables, states], separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest(), tuple(descriptors)


def _consume_for_t2(plan, operation_id, claim_id, backup_id, inspect):
    with _live_lock:
        entry = _live.get(id(plan))
        require(entry is not None and plan is entry[0] and plan._dispatch is entry[1])
        _, dispatch, auth, identity, factory, config, laboratory, profile = entry
        require(plan.authorization is auth)

    def checked(payload):
        require(payload.authorization is auth and _payload_identity(payload, verify_bytes=True) == identity)
        return inspect(payload, identity, factory, config, laboratory, profile)

    return dispatch(auth, operation_id, claim_id, backup_id, checked)


def _history(db, config, op, claim, laboratory, tool, profile):
    verifier, verified = restore_claim._durable(db, config, op, laboratory)
    evidence, policy = verified.evidence, verified.policy
    doc = control._check_claim(op, evidence.resultado_json, claim)
    require(profile.version == policy.perfil_version == VERSION and profile.digest() == policy.perfil_sha256
            and tool.sha256 == policy.pg_restore_sha256)
    start, = [e for e in crud.restore_phase_events(db, op) if e.id_evento == claim.start_id]
    verifier.verify_claim(verified, claim.owner, start)
    require(not crud._restore_history_blocked(db, candidate=op, owner=claim.owner, verified_start=start,
                                              laboratory_t0=laboratory, config=config))
    return doc, DurableHistory(doc.id_evento_admision, start.id_evento, evidence.sello_admision_v2,
                               start.valores_posteriores["sello_reclamacion"], evidence.manifiesto_sha256, policy)


def _capture(factory, config, operation_id, claim_id, original, tool, inventory, *, durable=None):
    control._require_enabled(config)
    limits = backup_service._package_limits(config)
    timeout = config.backup_operation_timeout_seconds
    service._validate_parameters(tool.sha256, str(tool.path), timeout, limits)
    require(type(tool) is ToolPin and isinstance(tool.path, Path))
    require(isinstance(config.restore_recovery_database_url, SecretStr))
    require(type(inventory) is backup_service.DatabaseInventory
            and all(type(getattr(inventory, f.name)) is frozenset for f in fields(inventory)))
    history = None
    if durable is None:
        initial = V2.model_validate(original)
        require(initial.fase_coordinador == "ADMITIDA" and initial.model_dump(mode="json") == original)
    else:
        laboratory, profile = durable
        require(original is None and type(operation_id) is UUID and type(claim_id) is UUID
                and type(laboratory) is LaboratoryT0 and type(profile) is Profile
                and os.getenv("APP_ENV") == "test" and os.getenv("RUN_H63_T0") == "1"
                and os.getenv("RUN_H65_T1") == "1" and os.getenv("RUN_H66_PLAN") == "1")
    with control._control(factory, "K04") as db:
        if durable is not None:
            laboratory.guard(db)
        op = crud.lock_restore_candidate(db, operation_id)
        require(op and op.id_operacion == operation_id)
        claim = control._Claim(claim_id, V2.leer_operacion(op).id_evento_inicio, op.claimed_at)
        if durable is None:
            doc = control._check_claim(op, original, claim)
            admitted = restore_claim._validate_conditions(db, config, op, doc, original=original)
            restore_claim._verify_start(db, op, admitted, claim_id, claim.start_id)
            require(not crud._restore_history_blocked(db, candidate=op, owner=claim_id))
        else:
            doc, history = _history(db, config, op, claim, laboratory, tool, profile)
        record = crud.lock_restore_backup(db, op.id_respaldo)
        require(record.format_version == package.PACKAGE_FORMAT_VERSION
                and 0 < record.size_bytes <= limits.max_package_bytes
                and (history is not None or backup_identity(config, record) == doc.huella_respaldo))
        return Authorization(
            operation_id, claim_id, op.correlation_id, record.id_respaldo,
            record.sha256, record.size_bytes, record.nombre_archivo, record.ruta_relativa,
            record.format_version, doc.huella_solicitud, doc.huella_respaldo, doc.huella_configuracion,
            Path(config.backup_storage_dir), limits, timeout, tool, inventory,
            config.restore_recovery_expected_host, config.restore_recovery_expected_port,
            config.restore_recovery_expected_database, config.restore_recovery_expected_user,
            config.restore_recovery_expected_system_identifier,
            profile_digest=history.policy.perfil_sha256 if history else None, history=history,
        )


def _current(auth, config):
    # La validación experimental anterior, incluida H5, no sustituye a T2.
    require(auth.history is None)
    control._require_enabled(config)
    require(configuration_identity(config) == auth.configuration_identity
            and backup_service._package_limits(config) == auth.limits
            and config.backup_operation_timeout_seconds == auth.timeout)


def _payload(stack, auth):
    with ExitStack() as staging:
        source = materials.from_file(staging, auth.storage / auth.relative_path, auth.sha256, size=auth.size)
        manifest = service._validate_package(source.path, limits=auth.limits)
        require(manifest["backup_id"] == str(auth.backup_id)
                and manifest["format_version"] == auth.format_version)
        if auth.history is not None:
            require(manifest_commitment(manifest) == auth.history.manifest_sha256)
            require(sum(t["row_count"] for t in manifest["tables"]) <= auth.history.policy.limites.max_rows)
        files = {item["path"]: item for item in manifest["files"]}
        if auth.profile_digest is not None:
            require(files[service.RESTORE_LIST_PATH]["size_bytes"] <= restore_extract.MAX_TOC)
        with ZipFile(source.path) as archive:
            def extract(name):
                item = files[name]
                with archive.open(name) as stream:
                    return materials.seal(stack, stream, item["size_bytes"], item["sha256"])

            dump = extract(service.DATABASE_DUMP_PATH)
            toc = extract(service.RESTORE_LIST_PATH)
        require(os.pread(dump.fd, 5, 0) == b"PGDMP")
        return manifest, dump, toc


def _open_tool(stack, auth):
    tool = materials.from_file(stack, auth.tool.path, auth.tool.sha256, executable=True)
    with tool.path.open("rb") as binary:
        require(binary.read(4) == b"\x7fELF")
    return tool


def _prepare(stack, auth, url):
    _, dump, toc = _payload(stack, auth)
    tool = _open_tool(stack, auth)
    with restore_extract.pg_restore_output(
        tool, ["--version"], (), monotonic() + auth.timeout, 4096, direct=True,
    ) as lines:
        version = b"".join(lines).decode("utf-8")
    require(re.search(r"\(PostgreSQL\) " + str(backup_service.POSTGRESQL_MAJOR) + r"\b", version))
    actual = service._run_pg_restore_list(
        str(tool.path), dump.path, timeout_seconds=auth.timeout, sealed_tool=tool, dump_fd=dump.fd,
    )
    entries = service._validate_and_compare_toc(actual, toc.path.read_text("utf-8"), inventory=auth.inventory)
    # Generar exclusivamente a partir de las entradas validadas, sin comentarios.
    public = [e for e in entries if re.fullmatch(r"[0-9]+; 2615 [0-9]+ SCHEMA - public \S+", e)]
    require(len(public) == 1 and len(entries) > 1)
    remaining = tuple(e for e in entries if e != public[0])
    data = ("\n".join(remaining) + "\n").encode()
    execution = materials.seal(stack, BytesIO(data), len(data), sha256(data).hexdigest())
    require(service._semantic_toc_entries(execution.path.read_text("utf-8")) == remaining)
    return PreparedMaterials(auth, tool, dump, toc, execution, url)


def _structured(stack, auth, profile):
    deadline = monotonic() + min(auth.timeout, 300)
    with ExitStack() as source:
        manifest, dump, toc = _payload(source, auth)
        tool = _open_tool(source, auth)
        with restore_extract.pg_restore_output(tool, ["--version"], (), deadline, 4096) as lines:
            require(re.search(rb"\(PostgreSQL\) 16\b", b"".join(lines)))
        payload = restore_payload.prepare(stack, auth, profile, manifest, tool, dump, toc, deadline)
        if auth.history is not None:
            require(sum(t.length for t in payload.tables) <= auth.history.policy.limites.max_copy_bytes)
        return payload


def authorized_payload_plan(factory, *, profile: Profile, profile_digest: str, **kwargs):
    """Perfil y huella de la política de despliegue, nunca del paquete candidato."""
    require(type(profile) is Profile and profile.version == VERSION
            and profile.digest() == profile_digest)
    return _plan(factory, policy=(profile, profile_digest), **kwargs)


def durable_payload_plan(factory, *, config, operation_id, claim_id, laboratory_t0, profile, tool, inventory):
    """H6.6. Sin documento original aportado por el consumidor ni capacidad T2."""
    return _plan(factory, policy=(profile, None), config=config, operation_id=operation_id,
                 claim_id=claim_id, original=None, tool=tool, inventory=inventory,
                 durable=(laboratory_t0, profile))


def authorized_execution_plan(factory, *, config, operation_id, claim_id, original, tool, inventory):
    return _plan(factory, policy=None, config=config, operation_id=operation_id, claim_id=claim_id,
                 original=original, tool=tool, inventory=inventory)


@contextmanager
def _plan(factory, *, policy, config, operation_id, claim_id, original, tool, inventory, durable=None):
    """T1 confirmado y T0 independiente. No mantener una transacción durante la preparación."""
    with ExitStack() as stack:
        try:
            snapshot = deepcopy(config)

            def capture(settings):
                return _capture(factory, settings, operation_id, claim_id, deepcopy(original),
                                tool, inventory, durable=durable)

            def revalidate():
                if durable is None:
                    _current(auth, config)
                else:
                    require(capture(config) == auth)

            auth = capture(snapshot)
            if durable is None:
                _current(auth, config)
            if policy is None:
                prepared = _prepare(stack, auth, snapshot.restore_recovery_database_url)
            else:
                profile, digest = policy
                if durable is None:
                    auth = replace(auth, profile_digest=digest)
                prepared = _structured(stack, auth, profile)
            del snapshot
            revalidate()
        except Exception:
            raise MaterialError("RESTORE_PLAN_REJECTED") from None

        gate = RLock()
        used = False

        def dispatch(expected, operation, owner, backup, consumer):
            nonlocal used
            with gate:
                require(not used and prepared is not None and expected is auth)
                used = True
                try:
                    require((operation, owner, backup) == (auth.operation_id, auth.claim_id, auth.backup_id))
                    try:
                        prepared.check()
                        revalidate()
                    except Exception:
                        raise MaterialError("RESTORE_PLAN_REJECTED") from None
                    return consumer(prepared)
                finally:
                    if policy is not None:
                        stack.close()

        plan = AuthorizedExecutionPlan(auth, dispatch)
        try:
            if durable is not None:
                identity = _payload_identity(prepared)
                with _live_lock:
                    _live[id(plan)] = (plan, dispatch, auth, identity, factory, config, *durable)
            yield plan
        finally:
            if durable is not None:
                with _live_lock:
                    _live.pop(id(plan), None)
            with gate:
                prepared = None
                del config
