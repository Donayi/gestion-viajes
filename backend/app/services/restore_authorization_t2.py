"""H7.1 y H7.2. Frontera de laboratorio. El recibo nunca es una capacidad."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC
import os
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool

from app.crud import crud_respaldos as crud
from app.services import backup_service, restore_coordinator as control, restore_execution_plan as plans
from app.services import restore_executor as executor, restore_materials as materials
from app.services.audit_context import build_system_audit_context
from app.services.audit_engine import AuditEngine
from app.services.restore_admission import configuration_identity
from app.services.restore_admission_evidence import canonical
from app.services.restore_physical_history import ACTION, _document, _proof, _read
from app.services import restore_writer_identity as g1
from app.services.restore_writer_identity import require


@dataclass(frozen=True, slots=True)
class Receipt:
    operation_id: UUID
    authorization_id: UUID


def _enabled():
    require(os.getenv("APP_ENV") == "test" and os.getenv("G1_DOCKER_ONLY", "0") == "0"
            and all(os.getenv(k) == "1" for k in (
                "RUN_H63_T0", "RUN_H65_T1", "RUN_H66_PLAN", "RUN_G1_WRITER", "RUN_H71_T2"))
            and not any(k.startswith("PG") and v for k, v in os.environ.items()))


def _origin(source):
    url = source.url
    require(url.drivername == "postgresql+psycopg" and url.host == "db_test" and url.port == 5432
            and not url.query and url.username == "logistica_test_user"
            and re.fullmatch("h21_[0-9a-f]{32}", url.database))
    with source.connect() as db:
        return executor._identity(db, url).system_identifier


def _check_lab_catalog(conn):
    """Perfil fijo de template0 + concesiones G1, independiente del candidato."""
    require(conn.exec_driver_sql("""
        SELECT NOT EXISTS (SELECT FROM pg_catalog.pg_largeobject_metadata)
           AND NOT EXISTS (SELECT FROM pg_catalog.pg_publication)
           AND NOT EXISTS (SELECT FROM pg_catalog.pg_foreign_server)
           AND NOT EXISTS (SELECT FROM pg_catalog.pg_foreign_data_wrapper)
           AND NOT EXISTS (SELECT FROM pg_catalog.pg_default_acl)
           AND NOT EXISTS (SELECT FROM pg_catalog.pg_db_role_setting
                           WHERE setdatabase=d.oid OR (setdatabase=0 AND setrole=r.oid))
           AND d.datacl IS NULL AND d.datdba='restore_test_user'::regrole
           AND NOT EXISTS (
               SELECT FROM pg_catalog.aclexplode(n.nspacl) a
               WHERE a.grantee <> n.nspowner AND (
                   a.is_grantable OR NOT (
                       (a.grantee=0 AND a.privilege_type='USAGE') OR
                       (a.grantee=r.oid AND a.privilege_type='CREATE'))))
           AND EXISTS (SELECT FROM pg_catalog.pg_extension
                       WHERE extname='plpgsql' AND extnamespace='pg_catalog'::regnamespace)
           AND current_setting('session_replication_role')='origin'
        FROM pg_catalog.pg_database d, pg_catalog.pg_roles r, pg_catalog.pg_namespace n
        WHERE d.datname=current_database() AND r.rolname=current_user AND n.nspname='public'
    """).scalar_one())


def _observe(lease, target, m, origin, tx, sealed, readonly=True, empty=True):
    conn = lease._session
    require(not conn.closed and not conn.invalidated and tx.is_active and conn.get_transaction() is tx
            and sealed.path == target.ca)
    pid, xid = g1.check(lease, target, m, origin)
    driver = lease._driver
    params = driver.info.get_parameters()
    require(params.get("sslmode") == "verify-full" and params.get("sslrootcert") == str(sealed.path)
            and params.get("hostaddr") == target.address and params.get("host") == lease.host)
    _check_lab_catalog(conn)
    if empty:
        executor._check_empty(conn)
    row = conn.exec_driver_sql("""
        SELECT a.backend_start, s.version, n.nspowner, d.datdba,
               current_setting('transaction_read_only') = 'on',
               r.rolcanlogin AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid),
               has_schema_privilege(r.oid,n.oid,'USAGE') AND has_database_privilege(r.oid,d.oid,'CONNECT'),
               NOT has_schema_privilege(r.oid,n.oid,'CREATE WITH GRANT OPTION'),
               has_function_privilege(r.oid,'pg_catalog.pg_control_system()','EXECUTE')
        FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid), pg_namespace n, pg_database d, pg_roles r
        WHERE a.pid=pg_backend_pid() AND n.nspname='public' AND d.datname=current_database()
          AND r.rolname=current_user AND s.ssl
    """).one()
    require(row[4] is readonly and all(row[5:]) and row[1] in ("TLSv1.2", "TLSv1.3"))
    return dict(pid=pid, xid=xid, inicio_backend=row[0].astimezone(UTC).isoformat(),
                tls=row[1], propietario_esquema=row[2], propietario_base=row[3],
                postgres=lease.identity.version, origen_control=origin,
                **({} if readonly else {"acceso": "READ WRITE"}))


@contextmanager
def _reserved(auth, config, origin, *, physical=False):
    policy = auth.history.policy
    dest = policy.destino
    m = SimpleNamespace(authorization=auth, database_url=config.restore_recovery_database_url)
    url = g1._url(m)
    ca = Path(os.environ["G1_TLS_CA"])
    require(ca.is_absolute() and 0 < (size := ca.lstat().st_size) <= 65536)
    with ExitStack() as stack:
        sealed = materials.from_file(stack, ca, policy.ca_sha256, size=size)
        target = g1.Target(dest.address, dest.database_oid, dest.schema_oid, dest.role_oid, sealed.path)
        options = target.options()
        require(options["sslmode"] == "verify-full" and options["sslrootcert"] == str(sealed.path)
                and options["hostaddr"] == dest.address and options["gssencmode"] == "disable")
        engine = create_engine(url, connect_args=options, poolclass=NullPool, isolation_level="READ COMMITTED")
        stack.callback(engine.dispose)
        conn = stack.enter_context(engine.connect())
        tx = conn.begin()
        stack.callback(lambda: tx.rollback() if tx.is_active else None)
        if physical:
            _enabled()
            require(os.getenv("RUN_H72_WRITER") == "1" and os.getenv("RUN_H51_WRITER") == "1")
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")
        else:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        identity = executor._identity(conn, url)
        g1.distinct(origin, identity.system_identifier)
        require(identity.system_identifier == dest.system_identifier and identity.address == dest.address)
        require(conn.exec_driver_sql("SELECT pg_try_advisory_lock(42606, 1)").scalar_one())
        lease = executor.RecoveryReservation(url.host, SecretStr(url.password), identity, conn,
                                             conn.connection.driver_connection)
        driver = lease._driver

        def observe(transaction, readonly, empty):
            require(lease._driver is driver and lease._session is conn)
            return _observe(lease, target, m, origin, transaction, sealed, readonly, empty)

        observed = observe(tx, not physical, True)

        def continuity():
            require(observe(tx, not physical, True) == observed)

        if physical:
            yield observed, continuity, lease, tx, observe
        else:
            yield observed, continuity
            continuity()


def read_history(factory, keys, config, operation_id):
    with control._control(factory, "H71_READ") as db:
        keys.guard(db)
        return _read(db, crud.lock_restore_candidate(db, operation_id), keys, config)


def _issue(db, config, keys, auth, profile, session, digest, check):
    keys.guard(db)
    op = crud.lock_restore_candidate(db, auth.operation_id)
    require(executor._identity(db.connection(), db.get_bind().url).system_identifier == session["origen_control"])
    claim = control._Claim(auth.claim_id, auth.history.start_id, op.claimed_at)
    doc, history = plans._history(db, config, op, claim, keys, auth.tool, profile)
    require(history == auth.history and op.id_respaldo == auth.backup_id
            and op.correlation_id == auth.correlation_id and doc.huella_configuracion == auth.configuration_identity
            and doc.huella_respaldo == auth.backup_identity and doc.huella_solicitud == auth.request_identity)
    check()
    now = crud.restore_now(db)
    require(now >= claim.started_at)
    identifier = uuid4()
    body = _proof(auth, session, digest, identifier, now, keys.active.id_clave)
    proof = dict(body, sello_autorizacion=keys.verifier(config, None).seal_authorization(body))
    with AuditEngine(config=config).operation(db, build_system_audit_context(op.correlation_id)) as audit:
        result = audit.restore_authorized_v2(
            authorization_id=identifier, occurred=now, categoria="FUNCIONAL", modulo="RESPALDOS",
            accion=ACTION, entidad_tipo="OPERACION_RESPALDO", entidad_id=str(op.id_operacion),
            evento_relacionado_id=claim.start_id, valores_posteriores=proof,
            datos_evento=dict(id_respaldo=str(op.id_respaldo), id_reclamacion=str(claim.owner)),
        )
        require(result.event_id == identifier and not result.skipped and not result.committed)
        document = _document(op.resultado_json, claim.owner, claim.start_id, identifier, now)
        crud._write_authorization(db, op, claim.owner, document)
        require(_read(db, op, keys, config) == canonical(proof))

    def final(session):
        require(not session.dirty and not session.deleted and not session.new)
        session.refresh(op)
        require(_read(session, op, keys, config) == canonical(proof))
        check()

    event.listen(db, "before_commit", final, once=True)
    return Receipt(op.id_operacion, identifier), canonical(proof)


def _confirm(payload, identity, factory, config, keys, profile, target_digest, session, continuity, progress):
    auth = payload.authorization
    policy = auth.history.policy

    def check():
        _enabled()
        if "acceso" in session:
            require(os.getenv("RUN_H72_WRITER") == "1" and os.getenv("RUN_H51_WRITER") == "1")
        control._require_enabled(config)
        require(keys.policy_pin == keys.policies.active.digest() == policy.digest()
                and configuration_identity(config) == target_digest
                and backup_service._package_limits(config) == auth.limits
                and config.backup_operation_timeout_seconds == auth.timeout
                and profile.digest() == policy.perfil_sha256
                and plans._payload_identity(payload) == identity)
        continuity()

    with control._control(factory, "H71") as db:
        receipt, signed = _issue(db, config, keys, auth, profile, session, identity[0], check)

        def committing(_):
            progress("T2_COMMIT_UNKNOWN")

        # Tras el último control, toda falta de acuse se trata como incierta.
        event.listen(db, "before_commit", committing, once=True)
    progress("T2_CONFIRMED_UNUSABLE")
    require(read_history(factory, keys, config, auth.operation_id) == signed)
    check()
    return receipt, signed
