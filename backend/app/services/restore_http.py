"""Composición local explícita. El proceso HTTP sólo despacha admisiones nuevas."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import logging
import os
from pathlib import Path
import re
from uuid import uuid4

from jose import jwt
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app.services import restore_admission as admission, restore_authorization_t2 as t2
from app.services import restore_execution_plan as plans, restore_executor, restore_materials
from app.services.restore_admission import AdmissionError
from app.services.restore_admission_t0 import require
from app.services.restore_physical_coordinator import IsolatedRestoreRuntime, PhysicalRestoreCoordinator
from app.services.restore_reconciliation import RecoveryRejected


def _enabled():
    if os.getenv("APP_ENV") != "test" or os.getenv("RUN_I2_API") != "1":
        raise AdmissionError("RESTORE_DISABLED")


def _validate(runtime):
    _enabled()
    runtime.check()
    config, trust = runtime.config, runtime.trust
    policy = trust.policies.active
    trust.verifier(config, None)
    admission.configuration_identity(config)
    target = restore_executor._target_url(config)
    dest = policy.destino
    require((target.host, target.database, target.username, target.port or 5432,
             config.restore_recovery_expected_system_identifier) ==
            (dest.host, dest.database, dest.role, dest.port, dest.system_identifier))
    require(dest.host == "db_restore_test" and dest.port == 5432
            and re.fullmatch("g1_[0-9a-f]{32}", dest.database) and dest.role == dest.database + "_writer")
    mapping = runtime.control.get_execution_options()["schema_translate_map"]
    schema = mapping["public"]
    require(re.fullmatch("test_admission_[a-f0-9]{32}", schema)
            and mapping[None] == mapping["control_respaldo"] == schema)
    with sessionmaker(bind=runtime.control)() as db:
        trust.guard(db)
        control_id = restore_executor._identity(db.connection(), runtime.control.url).system_identifier
    require(control_id == t2._origin(runtime.origin) and control_id != dest.system_identifier)
    with ExitStack() as stack:
        ca = Path(os.environ["G1_TLS_CA"])
        require(0 < (size := ca.lstat().st_size) <= 65536)
        restore_materials.from_file(stack, ca, policy.ca_sha256, size=size)
        plans._open_tool(stack, runtime)
    # T0 vuelve a contrastar límites y paquete. La reserva T2 exige TLS efectivo.


class RestoreHTTP:
    def __init__(self, runtime: IsolatedRestoreRuntime):
        _validate(runtime)
        self.coordinator = PhysicalRestoreCoordinator(runtime)
        self.sessions = sessionmaker(bind=runtime.control, autoflush=False)
        self.service = admission.RestoreAdmission(
            config=runtime.config, session_factory=self.sessions, laboratory_t0=runtime.trust,
        )
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="isolated-restore")

    def shutdown(self):
        self._pool.shutdown(wait=True)

    def identity(self, token):
        _enabled()
        try:
            # Sólo extraer el candidato. Ninguna consulta antes de verificar la firma y exp.
            subject = jwt.get_unverified_claims(token)["sub"]
            require(type(subject) is str and re.fullmatch("[1-9][0-9]{0,9}", subject))
            actor = int(subject)
            require(actor <= 2147483647)
        except Exception:
            raise AdmissionError("AUTH_REQUIRED") from None
        credential = SecretStr(token)
        admission._validate_jwt(self.service.config, actor, credential)
        return dict(actor_id=actor, credential=credential, request_id=uuid4())

    def authorize(self, identity):
        _enabled()
        config = self.service.config
        with self.sessions.begin() as db:
            self.coordinator.runtime.trust.guard(db)
            admission._actor(db, config, **identity)
        admission._validate_jwt(config, identity["actor_id"], identity["credential"])

    def issue(self, identity, backup_id, body):
        self.coordinator.runtime.check()
        reply = self.service.issue(**identity, backup_id=backup_id, request=body)
        self.authorize(identity)
        return reply

    def admit(self, identity, backup_id, body, key):
        self.coordinator.runtime.check()
        result = self.service.admit(**identity, backup_id=backup_id, request=body, idempotency_key=key)
        self.authorize(identity)
        if result.created:
            # Una pérdida del despacho deja T0 bloqueante. No hay cola durable ni reenvío.
            self._pool.submit(self._dispatch, result.operation_id)
        admission._validate_jwt(self.service.config, identity["actor_id"], identity["credential"])
        return result

    def _dispatch(self, operation_id):
        try:
            _enabled()
            self.coordinator.process(operation_id)
        except Exception:
            logging.getLogger(__name__).warning("RESTORE_DISPATCH_UNCONFIRMED")

    def read(self, identity, operation_id):
        self.authorize(identity)
        snapshot = self.coordinator.recover(operation_id)
        if snapshot.authorization_mode not in (None, "T2_WRITER_H72"):
            raise RecoveryRejected("RESTORE_HISTORY_UNAVAILABLE")
        self.authorize(identity)
        return snapshot
