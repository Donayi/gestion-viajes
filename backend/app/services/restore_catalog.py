"""Inventario de relaciones y secuencias de un destino aislado."""
from app.services import backup_service
from app.services.restore_profile import require


_QUERIES = {
    "relations": """
        SELECT relname, relkind, relpersistence, relrowsecurity, relforcerowsecurity,
               relreplident, reloptions
        FROM pg_class WHERE relnamespace='public'::regnamespace ORDER BY relname""",
    "columns": """
        SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid,a.atttypmod),
               a.attnotnull, pg_get_expr(d.adbin,d.adrelid), a.attidentity, a.attgenerated,
               a.attcollation::regcollation::text
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
          AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum""",
    "sequences": """
        SELECT c.relname, format_type(s.seqtypid,NULL), s.seqstart, s.seqincrement,
               s.seqmin, s.seqmax, s.seqcache, s.seqcycle, t.relname, a.attname, d.deptype
        FROM pg_sequence s JOIN pg_class c ON s.seqrelid=c.oid
        LEFT JOIN pg_depend d ON d.objid=c.oid AND d.classid='pg_class'::regclass
          AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')
        LEFT JOIN pg_class t ON t.oid=d.refobjid
        LEFT JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid
        WHERE c.relnamespace='public'::regnamespace ORDER BY c.relname""",
    "constraints": """
        SELECT c.relname,k.conname,k.contype,pg_get_constraintdef(k.oid,false),
               k.convalidated,k.condeferrable,k.condeferred
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        WHERE k.connamespace='public'::regnamespace ORDER BY c.relname,k.conname""",
    "indexes": """
        SELECT c.relname,i.indisprimary,i.indisunique,i.indisvalid,i.indisready,
               pg_get_indexdef(i.indexrelid)
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
        WHERE c.relnamespace='public'::regnamespace ORDER BY c.relname""",
    "functions": """
        SELECT p.proname,pg_get_function_identity_arguments(p.oid),l.lanname,
               p.prosecdef,p.proconfig,p.provolatile,pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_language l ON l.oid=p.prolang
        WHERE p.pronamespace='public'::regnamespace ORDER BY 1,2""",
    "triggers": """
        SELECT c.relname,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid,false)
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        WHERE c.relnamespace='public'::regnamespace AND NOT t.tgisinternal ORDER BY 1,2""",
}


def catalog(conn):
    backup_service.get_postgres_server_version(conn)
    result = {key: [tuple(row) for row in conn.exec_driver_sql(query)] for key, query in _QUERIES.items()}
    require(all(row[1] in ("r", "i", "S") for row in result["relations"]))
    return result


def sequence_states(conn, observed):
    states = {}
    for name, *_ in observed["sequences"]:
        # Identificadores del catálogo controlado. Jamás interpolar nombres del paquete.
        quoted = conn.dialect.identifier_preparer.quote_identifier(name)
        states[name] = tuple(conn.exec_driver_sql(f"SELECT last_value,is_called FROM public.{quoted}").one())
    return states
