"""Idempotent application mutations; the caller owns its table and transaction."""

import hashlib
import json

import sqlalchemy as sa
from fastapi import HTTPException


def apply_once(connection, table, actor, identifier, payload, apply, *, lock_key, compact=True):
    # Preserve each existing protocol's canonical form across upgrades.
    options = {"separators": (",", ":")} if compact else {}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, **options).encode()).hexdigest()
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
        if old["payload_hash"] != digest:
            raise HTTPException(409, "mutation_reused")
        return old["result"]
    result = apply()
    connection.execute(
        table.insert().values(user_id=actor, id=identifier, payload_hash=digest, result=result)
    )
    return result
