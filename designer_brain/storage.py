# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""SQLite only. Reject external media records, including databases from other editions."""
from hashlib import sha256
from .artwork_library import FILE_OPERATION
from .display_previews import BLOB_OPERATION
from .store import BrainStoreError, _json

PREFIX = '{"_r2":'
MAX_POINTER = 16384
# Fetch small descriptors only, never decode an unbounded media blob just to list metadata.
SIZE_SQL = ("length(CAST(response_json AS BLOB)) AS size, "
            "CASE WHEN length(CAST(response_json AS BLOB))<=16384 AND "
            "substr(response_json,1,7)='{\"_r2\":' THEN response_json END AS pointer ")


def has_pointers(connection, tenant=None):
    sql = ("SELECT 1 FROM brain_idempotency WHERE operation IN (?,?) "
           "AND substr(response_json,1,7)=?")
    args = [FILE_OPERATION, BLOB_OPERATION, PREFIX]
    if tenant is not None:
        sql += " AND tenant_id=?"
        args.append(tenant)
    return connection.execute(sql + " LIMIT 1", args).fetchone() is not None


def pointer_for(db, tenant, operation, key):
    row = db.execute("SELECT " + SIZE_SQL + "FROM brain_idempotency "
                     "WHERE tenant_id=? AND operation=? AND request_key=?", (tenant, operation, key)).fetchone()
    return bool(row and row["pointer"] is not None)



def manifest_size(row, tenant, operation, key):
    if row["pointer"] is not None:
        raise ValueError("unsupported_storage")
    return row["size"]

class PreviewBusy(BrainStoreError):
    pass

def guarded_preview(registry, callback, *, actor=None, valid=None):
    with registry.admission():
        if valid is not None and not valid():
            raise BrainStoreError("authentication_required","Sign in to view this page.")
        if actor and registry.is_held(actor):
            raise BrainStoreError("access_paused","Access is no longer available.")
        return callback(False)

def decode_media(tenant, encoded, expected_hash, operation, key, bucket=None, *, usage_db=None):
    if type(encoded) is not str or encoded.startswith(PREFIX) or bucket is not None:
        raise ValueError("unsupported_storage")
    if sha256(encoded.encode()).hexdigest()!=expected_hash:
        raise ValueError("media_payload_changed")
    return encoded

def save_media(store, operation, key, expected_hash, payload, manifest):
    from .display_previews import check_media_capacity
    from . import media_quota
    media_quota.arm(store._db)
    if has_pointers(store._db, store._tenant_id):
        raise BrainStoreError("media_unavailable", "This database requires a different storage provider.")
    check_media_capacity(store, len(_json(payload).encode()) + len(_json(manifest).encode()))
    store._remember(operation, key, expected_hash, payload)
