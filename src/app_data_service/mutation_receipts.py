"""Idempotent application mutations; the caller owns its table and transaction."""

import hashlib
import json

import sqlalchemy as sa
from fastapi import HTTPException


def apply_once(
    connection,
    table,
    actor,
    identifier,
    payload,
    apply,
    *,
    lock_key,
    compact=True,
    legacy_payload=None,
):
    # Preserve each existing protocol's canonical form across upgrades.
    options = {"separators": (",", ":")} if compact else {}

    def fingerprint(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, **options).encode()).hexdigest()

    digest = fingerprint(payload)
    connection.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:actor,:key))"),
        {"actor": actor, "key": lock_key},
    )
    old = (
        connection.execute(
            sa.select(table).where(table.c.user_id == actor, table.c.id == identifier)
        )
        .mappings()
        .one_or_none()
    )
    if old:
        if old["payload_hash"] != digest and (
            legacy_payload is None or old["payload_hash"] != fingerprint(legacy_payload)
        ):
            raise HTTPException(409, "mutation_reused")
        return old["result"]
    result = apply()
    connection.execute(
        table.insert().values(user_id=actor, id=identifier, payload_hash=digest, result=result)
    )
    return result
