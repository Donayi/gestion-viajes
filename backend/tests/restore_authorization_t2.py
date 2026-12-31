"""Sonda de solo lectura H7.1."""
from app.services import restore_authorization_t2 as t2
from app.services.restore_admission import configuration_identity
from app.services.restore_writer_identity import require


class AuthorizationError(RuntimeError):
    pass


def authorize(plan, *, source, operation_id, claim_id, backup_id):
    stage = "T2_REJECTED"

    def inspect(payload, identity, factory, config, keys, profile):
        auth = payload.authorization
        target_digest = configuration_identity(config)
        origin = t2._origin(source)
        require(configuration_identity(config) == target_digest)
        with t2._reserved(auth, config, origin) as (session, continuity):
            def progress(value):
                nonlocal stage
                stage = value

            receipt, _ = t2._confirm(payload, identity, factory, config, keys, profile, target_digest,
                                  session, continuity, progress)
        # La conexión ya está cerrada. Este recibo no se acepta como entrada.
        return receipt

    try:
        t2._enabled()
        return t2.plans._consume_for_t2(plan, operation_id, claim_id, backup_id, inspect)
    except Exception:
        raise AuthorizationError(stage) from None
