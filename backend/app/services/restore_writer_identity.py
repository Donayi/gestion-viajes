"""Identidad y continuidad del escritor TLS en el entorno aislado."""
from dataclasses import dataclass
from ipaddress import ip_address
import os
from pathlib import Path
import re
from types import SimpleNamespace

from app.services import restore_executor as executor


class Rejected(Exception):
    pass


def require(ok):
    if not ok:
        raise Rejected("G1_REJECTED")


@dataclass(frozen=True)
class Target:
    address: str
    database_oid: int
    schema_oid: int
    role_oid: int
    ca: Path | None

    def _options(self):
        require(os.getenv("APP_ENV") == "test" and os.getenv("RUN_G1_WRITER") == "1")
        return dict(hostaddr=str(ip_address(self.address)), connect_timeout=5, gssencmode="disable",
                    options="-c search_path=pg_catalog -c statement_timeout=10000 -c lock_timeout=3000")

    def options(self):
        options = self._options()
        require(self.ca is not None)
        require(self.ca.is_absolute() and self.ca.is_file())
        return dict(options, sslmode="verify-full", sslrootcert=str(self.ca))


def _url(m):
    a = m.authorization
    require(a.host == "db_restore_test" and a.port == 5432
            and re.fullmatch(r"g1_[0-9a-f]{32}", a.database) and a.user == a.database + "_writer")
    return executor._target_url(SimpleNamespace(
        restore_recovery_enabled=True, restore_recovery_database_url=m.database_url,
        restore_recovery_expected_host=a.host, restore_recovery_expected_port=a.port,
        restore_recovery_expected_database=a.database, restore_recovery_expected_user=a.user,
        restore_recovery_expected_system_identifier=a.system_identifier,
    ))


def check(reservation, target, m, origin):
    reservation.check_session()
    conn = reservation._session
    identity = executor._identity(conn, _url(m))
    require(identity == reservation.identity and identity.address == target.address
            and identity.system_identifier == m.authorization.system_identifier
            and identity.system_identifier != origin and reservation.host == m.authorization.host)
    conn.exec_driver_sql("SELECT pg_stat_clear_snapshot()")
    row = conn.exec_driver_sql("""
        SELECT d.oid, n.oid, r.oid, session_user = current_user,
               NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls),
               d.datconnlimit = 1 AND d.datdba <> r.oid AND n.nspowner = 'pg_database_owner'::regrole
                 AND has_schema_privilege(r.oid, n.oid, 'CREATE')
                 AND NOT has_database_privilege(r.oid, d.oid, 'CREATE'),
               NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid=d.oid AND pid<>pg_backend_pid()),
               NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database=current_database()),
               (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()),
               pg_current_xact_id()::text
        FROM pg_database d, pg_namespace n, pg_roles r
        WHERE d.datname=current_database() AND n.nspname='public' AND r.rolname=current_user
    """).one()
    require(row[:3] == (target.database_oid, target.schema_oid, target.role_oid)
            and all(row[3:8]) and row[8] == (target.ca is not None))
    return identity.backend_pid, row[9]


def distinct(origin, destination):
    if origin == destination:
        raise Rejected("SOURCE_TARGET_SAME_CLUSTER")
