"""Coordinación interna de restauración aislada. Sólo laboratorio, sin registro en el arranque."""
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.services import restore_claim, restore_durable_writer as writer
from app.services import restore_execution_plan as plans, restore_physical_closure as closure
from app.services import restore_reconciliation as recovery
from app.services.backup_service import DatabaseInventory
from app.services.restore_admission_t0 import LaboratoryT0
from app.services.restore_coordinator import CoordinationError, _control, _require_enabled
from app.services.restore_profile import Profile


@dataclass(frozen=True, slots=True, repr=False)
class IsolatedRestoreRuntime:
    """Dependencias de despliegue. La política fija destino, CA, perfil, ELF y límites."""
    control: Engine
    origin: Engine
    config: Settings
    trust: LaboratoryT0
    profile: Profile
    tool: plans.ToolPin
    inventory: DatabaseInventory

    def check(self):
        _require_enabled(self.config)
        if (os.getenv("RUN_I1_COORDINATOR") != "1" or os.getenv("RUN_H81_CLOSURE") != "1"
                or os.getenv("RUN_H82_RECONCILIATION") != "1"):
            raise CoordinationError("RESTORE_DISABLED")
        try:
            writer._enabled()
            if (type(self.trust) is not LaboratoryT0 or type(self.profile) is not Profile
                    or type(self.tool) is not plans.ToolPin or type(self.inventory) is not DatabaseInventory
                    or not isinstance(self.origin, Engine) or not isinstance(self.control, Engine)):
                raise ValueError()
            policy = self.trust.policies.active
            if (policy.digest() != self.trust.policy_pin or policy.tls != "verify-full"
                    or self.profile.version != policy.perfil_version
                    or self.profile.digest() != policy.perfil_sha256
                    or self.tool.sha256 != policy.pg_restore_sha256 or not self.tool.path.is_absolute()
                    or not Path(os.environ["G1_TLS_CA"]).is_absolute()):
                raise ValueError()
        except Exception:
            raise CoordinationError("RESTORE_RUNTIME_REJECTED") from None


@dataclass(frozen=True, slots=True, repr=False)
class PhysicalRestoreCoordinator:
    runtime: IsolatedRestoreRuntime

    def recover(self, operation_id: UUID) -> recovery.Snapshot:
        """La consulta histórica sigue disponible con el despacho deshabilitado."""
        r = self.runtime
        return recovery.reconcile(r.control, r.trust, r.config, operation_id)

    def process(self, operation_id: UUID) -> recovery.Snapshot:
        """Un solo intento. Tras una interrupción sólo recover informa qué llegó a persistirse."""
        r = self.runtime
        r.check()
        # H8.2 comprueba también el esquema efímero antes de cualquier mutación.
        try:
            admission = self.recover(operation_id)
        except recovery.RecoveryRejected:
            raise CoordinationError("RESTORE_ADMISSION_REJECTED") from None
        if admission.document.fase_coordinador != "ADMITIDA":
            raise CoordinationError("RESTORE_NOT_PENDING")

        sessions = sessionmaker(bind=r.control, autoflush=False)
        # La instantánea anterior no concede la reclamación. T1 vuelve a validar bajo bloqueo.
        with _control(sessions, "I1_T1") as db:
            owner = restore_claim.claim_restore(db, operation_id, config=r.config, laboratory_t0=r.trust)
            r.check()

        # El plan vuelve a autenticar T0/T1 en otra transacción. T2 confirma y relee
        # su propio commit antes del primer DDL sobre la conexión reservada.
        r.check()
        try:
            with plans.durable_payload_plan(
                sessions, config=r.config, operation_id=operation_id, claim_id=owner,
                laboratory_t0=r.trust, profile=r.profile, tool=r.tool, inventory=r.inventory,
            ) as plan:
                r.check()
                evidence = writer.execute_attested(
                    plan, source=r.origin, operation_id=operation_id, claim_id=owner,
                    backup_id=admission.backup_id, integrated=True,
                )
        except Exception:
            raise CoordinationError("RESTORE_PHYSICAL_RESULT_UNCONFIRMED") from None

        # Nunca repetir el despacho, tampoco si se pierde el acuse de T4.
        # El cierre conserva sus propios controles, sin exigir habilitación de un nuevo inicio.
        try:
            confirmed = closure.close(sessions, r.trust, r.config, operation_id, evidence)
            persisted = self.recover(operation_id)
            if persisted.document != confirmed.document or persisted.document.id_reclamacion != owner:
                raise ValueError()
            return persisted
        except Exception:
            raise CoordinationError("RESTORE_CLOSURE_UNCONFIRMED") from None
