"""I.3. Proceso único, exclusivamente para el proyecto Compose desechable."""
import os
from pathlib import Path
import secrets
from uuid import uuid4

from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema

CA = Path("/run/g1-public/ca.crt")


def guard():
    if (os.getenv("APP_ENV") != "test" or os.getenv("RUN_I3_LOCAL") != "1"
            or os.getenv("G1_TLS_CA") != str(CA) or os.getenv("G1_DOCKER_ONLY") != "0"
            or any(k.startswith("PG") and v for k, v in os.environ.items())
            or not all(os.getenv(k) == "1" for k in (
                "RUN_I2_API", "RUN_I1_COORDINATOR", "RUN_H82_RECONCILIATION", "RUN_H81_CLOSURE",
                "RUN_H72_WRITER", "RUN_H71_T2", "RUN_H66_PLAN", "RUN_H65_T1", "RUN_H63_T0",
                "RUN_H51_WRITER", "RUN_G1_WRITER"))):
        raise RuntimeError("RESTORE_DISABLED")


def destination(origin):
    from app.services.restore_executor import _identity

    admin = URL.create("postgresql+psycopg", "restore_test_user", os.environ.pop("I3_TARGET"),
                       "db_restore_test", 5432, "logistica_restore_test")
    options = dict(sslmode="verify-full", sslrootcert=str(CA), gssencmode="disable", connect_timeout=5)
    name = "g1_" + uuid4().hex
    role, password = name + "_writer", secrets.token_hex(24)
    with create_engine(admin, poolclass=NullPool, isolation_level="AUTOCOMMIT",
                       connect_args=options).connect() as db:
        identity = _identity(db, admin)
        with origin.connect() as source:
            if identity.system_identifier == _identity(source, origin.url).system_identifier:
                raise RuntimeError("SAME_CLUSTER")
        with db.connection.driver_connection.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
        db.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0 CONNECTION LIMIT 1')
    inspector = create_engine(admin.set(database=name), poolclass=NullPool,
                              connect_args=dict(options, hostaddr=identity.address))
    with inspector.begin() as conn:
        conn.exec_driver_sql(f'GRANT CREATE ON SCHEMA public TO "{role}"')
        conn.exec_driver_sql(f'GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO "{role}"')
        oid, schema, user = conn.exec_driver_sql(
            "SELECT oid, 'public'::regnamespace::oid, %s::regrole::oid "
            "FROM pg_database WHERE datname=current_database()", (role,)
        ).one()
    return admin.set(database=name, username=role, password=password), dict(
        host=admin.host, address=identity.address, port=5432, system_identifier=identity.system_identifier,
        database=name, database_oid=oid, role=role, role_oid=user, schema_name="public", schema_oid=schema)


def reference(source, cfg):
    from app.db.base import Base
    from app.services import backup_service as backup, restore_profile_inventory as profile

    dump, restore = backup.validate_postgresql_tools()
    archive = cfg.backup_temp_dir / "reference.custom"
    archive.parent.mkdir(parents=True, exist_ok=True)
    args, env = backup._connection_parameters(cfg.database_url)
    with source.connect() as conn:
        snapshot = backup.export_snapshot(conn)
        observed = profile.catalog(conn)
        profile.declarations(conn, Base.metadata, observed)
        inventory = backup._load_inventory(conn)
        counts = {r["name"]: r["row_count"] for r in backup.count_public_tables(conn, inventory)}
        if len(counts) != 27 or any(counts.values()):
            raise RuntimeError("REFERENCE_NOT_EMPTY")
        states = profile.sequence_states(conn, observed)
        backup._run_pg_dump(dump, connection_args=args, environment=env, snapshot_id=snapshot, dump_path=archive)
    return profile.characterize(restore.executable, archive, inventory, observed, counts, states), inventory


def application():
    guard()
    control_url = URL.create("postgresql+psycopg", "logistica_test_user", os.environ.pop("I3_SOURCE"),
                             "db_test", 5432, "logistica_test")
    name = "h21_" + uuid4().hex
    source_url = control_url.set(database=name)
    # Configurar el proceso antes de importar settings y el motor del bootstrap.
    os.environ.update(DATABASE_URL=source_url.render_as_string(hide_password=False),
                      SECRET_KEY=secrets.token_hex(32), AUDIT_IP_HMAC_KEY=secrets.token_hex(32))
    from fastapi import FastAPI
    from app.api import routes_auth, routes_respaldos, routes_restauraciones
    from app.bootstrap import schema_bootstrap as bootstrap
    from app.bootstrap.audit_context import AuditContextMiddleware
    from app.bootstrap.cors import configure_cors
    from app.core.config import settings
    from app.core.security import get_password_hash
    from app.db.database import engine
    from app.db.deps import get_db
    from app.models import models as m
    from app.services.backup_package import sha256_file
    from app.services.backup_service import generate_logical_backup
    from app.services.restore_admission_evidence import Generation
    from app.services.restore_admission_t0 import LaboratoryT0
    from app.services.restore_execution_plan import ToolPin
    from app.services.restore_execution_policy import PhysicalPolicy, PolicyArchive

    # Evitar que pg_dump herede claves de firma y auditoría del proceso web.
    for key in ("DATABASE_URL", "SECRET_KEY", "AUDIT_IP_HMAC_KEY"):
        os.environ.pop(key)
    if (engine.url != source_url or settings.is_production_environment() or settings.backup_enabled
            or settings.cors_allowed_origins != ["http://127.0.0.1:3103"]):
        raise RuntimeError("INVALID_LOCAL_SETTINGS")
    schema = "test_admission_" + uuid4().hex
    control = create_engine(control_url, hide_parameters=True).execution_options(
        schema_translate_map={None: schema, "public": schema, "control_respaldo": schema})
    with control.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
    bootstrap.run_schema_bootstrap()
    password_hash = get_password_hash(os.environ.pop("I3_ADMIN"))
    target, dest = destination(engine)
    profile, inventory = reference(engine, settings)
    profile.contract(profile.digest())
    cfg = settings.model_copy(update=dict(
        restore_coordinator_enabled=True, restore_recovery_enabled=True,
        restore_recovery_database_url=SecretStr(target.render_as_string(hide_password=False)),
        restore_recovery_expected_database=target.database, restore_recovery_expected_user=target.username,
        restore_recovery_expected_host=target.host, restore_recovery_expected_system_identifier=dest["system_identifier"],
        backup_max_upload_bytes=10_000_000, backup_max_uncompressed_bytes=10_000_000,
        backup_stream_chunk_bytes=1024, backup_operation_timeout_seconds=60))
    binary = Path("/usr/lib/postgresql/16/bin/pg_restore")
    tool = ToolPin(binary, sha256_file(binary))
    policy = PhysicalPolicy.model_validate(dict(
        version=1, modalidad="FISICA_ESTRUCTURADA", postgres_major=16, perfil_version=profile.version,
        perfil_sha256=profile.digest(), pg_restore_sha256=tool.sha256, ca_sha256=sha256_file(CA),
        tls="verify-full", destino=dest,
        limites=dict(max_entries=16, max_package_bytes=10_000_000, max_uncompressed_bytes=10_000_000,
                     max_compression_ratio=100, stream_chunk_bytes=1024, operation_timeout_seconds=60,
                     max_copy_bytes=10_000_000, max_rows=100_000, statement_timeout_ms=10000, lock_timeout_ms=3000)))
    pin = policy.digest()
    keys = Generation("E1", "F1", "B1", secrets.token_bytes(32), secrets.token_bytes(32))
    trust = LaboratoryT0(keys, PolicyArchive({pin: policy.canonical()}, active=pin), pin)
    with control.begin() as conn:
        conn.execute(CreateSchema(schema))
        for model in (m.Rol, m.Usuario, m.Operador, m.RespaldoControl, m.ConfirmacionRestauracionControl,
                      m.OperacionRespaldoControl, m.BitacoraEvento):
            model.__table__.create(conn)
        for ddl in (bootstrap._BITACORA_FUNCTION_SQL, bootstrap._BITACORA_TRIGGER_SQL):
            conn.exec_driver_sql(ddl.replace("public.", f'"{schema}".'))
    with Session(control) as db, db.begin():
        role = m.Rol(nombre="ADMIN")
        db.add(role)
        db.flush()
        db.add(m.Usuario(username="admin_i3", nombre="Validación", apellido="Local", id_rol=role.id_rol,
                         password_hash=password_hash))
    with Session(engine) as db, db.begin():
        db.add(m.Cliente(nombre_razon_social="Cliente sintético I.3"))
    with Session(control) as db:
        generate_logical_backup(db, trigger="MANUAL", application_version=settings.app_version,
                                database_engine=engine, config=cfg)

    def session():
        with Session(control, autoflush=False) as db:
            yield db

    app = FastAPI(title=settings.app_name, openapi_url=None)
    configure_cors(app)
    app.add_middleware(AuditContextMiddleware, config=settings)
    app.dependency_overrides[get_db] = session
    for module in (routes_auth, routes_respaldos, routes_restauraciones):
        app.include_router(module.router)
    routes_restauraciones.configure_isolated_restores(
        app, control=control, origin=engine, config=cfg, trust=trust, profile=profile, tool=tool, inventory=inventory)
    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(application(), host="0.0.0.0", port=8000, access_log=False, proxy_headers=False)
