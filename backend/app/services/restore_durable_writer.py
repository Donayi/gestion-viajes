"""H7.2. Ejecución de laboratorio en la propia transacción autenticada por T2."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os

from psycopg.pq import TransactionStatus

from app.services import backup_service, restore_coordinator as control, restore_execution_plan as plans
from app.services.restore_admission import configuration_identity
from app.services.restore_admission_evidence import _mac, canonical
from app.services.restore_physical_history import projection
from app.services import restore_authorization_t2 as t2
from app.services import restore_structured_writer as h5
from app.services.restore_writer_identity import require


def _enabled():
    t2._enabled()
    require(os.getenv("RUN_H72_WRITER") == "1" and os.getenv("RUN_H51_WRITER") == "1")


def _format(conn):
    require(conn.exec_driver_sql("SHOW client_encoding").scalar_one() == "UTF8")
    conn.exec_driver_sql("SET LOCAL search_path = public")
    conn.exec_driver_sql("SET LOCAL DateStyle = 'ISO'")
    conn.exec_driver_sql("SET LOCAL IntervalStyle = 'postgres'")


def _verify(conn, profile, columns, rows, states):
    h5._verify(conn, profile, columns, rows, states)
    t2._check_lab_catalog(conn)
    # G1 crea los objetos con el rol escritor y sin GRANT del paquete.
    require(conn.exec_driver_sql("""
        SELECT NOT EXISTS (
            SELECT FROM pg_class c WHERE c.relnamespace=n.oid
              AND (c.relowner<>r.oid OR c.relacl IS NOT NULL
                   OR EXISTS (SELECT FROM pg_attribute WHERE attrelid=c.oid AND attacl IS NOT NULL)))
           AND NOT EXISTS (SELECT FROM pg_proc WHERE pronamespace=n.oid
                           AND (proowner<>r.oid OR proacl IS NOT NULL OR prosecdef))
           AND NOT EXISTS (SELECT FROM pg_type WHERE typnamespace=n.oid
                           AND (typowner<>r.oid OR typacl IS NOT NULL))
        FROM pg_namespace n, pg_roles r WHERE n.nspname='public' AND r.rolname=current_user
    """).scalar_one())
    # El catálogo de H5 compara todas las relaciones, funciones y triggers.
    # Excluir además objetos fuera de ese inventario y tipos ajenos a las tablas.
    require(conn.exec_driver_sql("""
        SELECT NOT EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_'
                            AND nspname NOT IN ('public','information_schema'))
           AND NOT EXISTS (SELECT FROM pg_event_trigger)
           AND NOT EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')
           AND NOT EXISTS (SELECT FROM pg_policy)
           AND NOT EXISTS (SELECT FROM pg_publication)
           AND NOT EXISTS (SELECT FROM pg_rewrite w JOIN pg_class c ON c.oid=w.ev_class
                           WHERE c.relnamespace='public'::regnamespace)
           AND NOT EXISTS (SELECT FROM pg_depend WHERE refclassid='pg_namespace'::regclass
                           AND refobjid='public'::regnamespace AND classid NOT IN (
                               'pg_class'::regclass, 'pg_proc'::regclass,
                               'pg_constraint'::regclass, 'pg_type'::regclass))
           AND NOT EXISTS (SELECT FROM pg_type t WHERE t.typnamespace='public'::regnamespace
                           AND NOT EXISTS (SELECT FROM pg_class c JOIN pg_type b ON b.oid=c.reltype
                                           WHERE c.relnamespace=t.typnamespace AND c.relkind='r'
                                             AND t.oid IN (b.oid,b.typarray)))
    """).scalar_one())


def _reader(conn, driver, observe, session, empty):
    # No repetir pg_try_advisory_lock: ocultaría una pérdida de la reserva.
    require(not conn.closed and not conn.invalidated and not conn.in_transaction()
            and conn.connection.driver_connection is driver and driver.info.transaction_status == TransactionStatus.IDLE)
    read = conn.begin()
    conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    current = observe(read, True, empty)
    expected = {k: v for k, v in session.items() if k != "acceso"}
    require(current["xid"] != session["xid"] and current == dict(expected, xid=current["xid"]))
    return read, current


def execute(plan, *, source, operation_id, claim_id, backup_id):
    """No acepta comprobantes, conexiones, callbacks de escritura ni SQL externo."""
    return _run(plan, source, operation_id, claim_id, backup_id, False, False)


def execute_attested(plan, *, source, operation_id, claim_id, backup_id,
                     stop_before_ddl=False, integrated=False):
    """Entrega T3 sellada. El llamador sólo puede impedir el inicio."""
    require(os.getenv("RUN_H81_CLOSURE") == "1" and type(stop_before_ddl) is bool)
    return _run(plan, source, operation_id, claim_id, backup_id, True, stop_before_ddl,
                integrated=integrated)


def _run(plan, source, operation_id, claim_id, backup_id, attest, stop, *, integrated=False):
    result = h5.Result("INDETERMINADA", "PLAN")
    binding = milestone = None
    cleanup = False
    primary = None

    @contextmanager
    def track_failure():
        nonlocal primary
        try:
            yield
        except Exception as exc:
            # Si la liberación de la reserva o del plan sustituye esta excepción,
            # conservar también la incidencia secundaria.
            primary = exc
            raise

    def progress(phase):
        nonlocal result
        result = replace(result, phase=phase)
        if phase in ("T2_COMMIT_UNKNOWN", "T2_CONFIRMED_UNUSABLE"):
            result = replace(result, status="INDETERMINADA")

    def inspect(payload, identity, factory, config, keys, profile):
        nonlocal result, binding, milestone, cleanup
        if integrated:
            require(attest and os.getenv("RUN_I1_COORDINATOR") == "1")
        if attest:
            require(os.getenv("RUN_H81_CLOSURE") == "1")
        result = h5.Result("NO_INICIADA", "RESERVATION")
        auth = payload.authorization
        columns, states = h5._contract(payload, profile, auth)
        target_digest = configuration_identity(config)
        origin = t2._origin(source)
        require(configuration_identity(config) == target_digest)
        with t2._reserved(auth, config, origin, physical=True) as reserved, track_failure():
            session, continuity, lease, tx, observe = reserved
            conn, driver = lease._session, lease._driver
            progress("T2_PENDING")
            receipt, signed = t2._confirm(payload, identity, factory, config, keys, profile,
                                          target_digest, session, continuity, progress)
            proof = json.loads(signed)
            require(proof["modo"] == "T2_WRITER_H72" and proof["sesion"] == session
                    and proof["autorizacion"] == str(receipt.authorization_id)
                    and proof["materiales"] == identity[0] and receipt.operation_id == operation_id)

            if attest:
                binding = signed, keys.active
                milestone = "PRE_DISPATCH_UNKNOWN"

            def check(*, empty=False):
                _enabled()
                control._require_enabled(config)
                require(conn is lease._session and driver is lease._driver
                        and configuration_identity(config) == target_digest
                        and keys.policy_pin == keys.policies.active.digest() == proof["politica"]
                        and profile.digest() == proof["perfil"]
                        and backup_service._package_limits(config) == auth.limits
                        and config.backup_operation_timeout_seconds == auth.timeout
                        and plans._payload_identity(payload) == identity
                        and observe(tx, False, empty) == session)

            # Sólo se llega aquí tras el acuse y la lectura autenticada independiente.
            continuity()
            _format(conn)
            require(plans._payload_identity(payload, verify_bytes=True) == identity)
            check(empty=True)
            if attest and (stop or os.getenv("RUN_H81_CLOSURE") != "1"
                           or (integrated and os.getenv("RUN_I1_COORDINATOR") != "1")):
                tx.rollback()
                read, _ = _reader(conn, driver, observe, session, True)
                read.rollback()
                milestone = "STOP_EMPTY"
                return
            result = h5.Result("INDETERMINADA", "STRUCTURE", (session["pid"], session["xid"]))
            try:
                milestone = "DISPATCH_UNKNOWN"
                tables = h5._structure(conn, columns)
                check()
                progress("COPY")
                rows = h5._load(driver, payload, columns)
                check()
                progress("SEQUENCES")
                h5._sequences(driver, states)
                check()
                progress("CONSTRAINTS")
                h5._constraints(conn, tables)
                check()
                progress("VERIFY")
                _verify(conn, profile, columns, rows, states)
                check()
            except Exception:
                # Una transacción abortada por PostgreSQL ya no admite SELECT.
                # Tras el rollback se exige la misma sesión y un catálogo vacío.
                if (not conn.closed and not conn.invalidated and conn.get_transaction() is tx
                        and tx.is_active and conn.connection.driver_connection is driver
                        and driver.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR)):
                    try:
                        tx.rollback()
                        read, _ = _reader(conn, driver, observe, session, True)
                        read.rollback()
                        milestone = "ROLLBACK_EMPTY"
                        result = replace(result, status="REVERTIDA")
                    except Exception:
                        cleanup = True
                        result = replace(result, cleanup_failed=True)
                raise

            progress("COMMIT")
            milestone = "PREVERIFIED_COMMIT_UNKNOWN"
            h5._commit(tx)
            if attest:
                require(not tx.is_active and not conn.in_transaction())
            milestone = "COMMITTED"
            result = replace(result, status="APLICADA_NO_VERIFICADA", phase="POST_COMMIT")
            read, current = _reader(conn, driver, observe, session, False)
            result = replace(result, reader=(current["pid"], current["xid"]))
            _format(conn)
            _verify(conn, profile, columns, rows, states)
            require(observe(read, True, False) == current)
            milestone = "POSTVERIFIED"
            result = replace(result, status="VERIFICADA", phase="CLEANUP")
            read.rollback()
        progress("DONE")

    try:
        _enabled()
        plans._consume_for_t2(plan, operation_id, claim_id, backup_id, inspect)
    except Exception as exc:
        if milestone in ("STOP_EMPTY", "POSTVERIFIED") or (
                primary is not None and exc is not primary):
            cleanup = True
        cause = getattr(exc, "orig", exc)
        result = replace(result, cleanup_failed=result.cleanup_failed or result.phase in ("CLEANUP", "DONE"),
                         error_type=type(cause).__name__, sqlstate=getattr(cause, "sqlstate", None))
    if attest:
        # Tras cerrar reserva y materiales. Nunca firmar el Result de compatibilidad.
        if binding is None:
            raise control.CoordinationError("H81_NO_CONFIRMED_T2")
        signed, generation = binding
        body, _ = projection(json.loads(signed), milestone, cleanup, generation.id_clave)
        return canonical(dict(body, sello_resultado=_mac(generation.evidence, b"physical-result/1", body)))
    return result
