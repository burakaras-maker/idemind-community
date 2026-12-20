# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit caller-reported revision/alternative edges, never inferred selection."""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .design_version import DesignVersionBase, MAX_EVENT_BYTES


class CreativeRelation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["revision", "alternative"]
    base: DesignVersionBase


def checked_creative_relation(store, project_id, value):
    from .store import BrainStoreError
    from .artwork_source import require_artwork_source
    from .display_preview_policy import require_creative_relation_write
    require_creative_relation_write()
    try:
        relation = CreativeRelation.model_validate(value).model_dump()
    except (ValueError, TypeError):
        raise BrainStoreError("validation_error", "Use an explicit creative relation and exact base artifact/hash") from None
    base = relation["base"]
    _, artifact = store._workspace_artifact(project_id, base["artifact_id"], base["sha256"])
    store._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
    require_artwork_source(store, artifact)
    return relation


def artifact_creative_relation(store, artifact):
    """Return only the creation-event-bound edge; legacy absence stays unknown."""
    row = store._db.execute(
        "SELECT CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
        "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' "
        "AND entity_id=? AND revision=1 AND event_type='artifact_version_created' ORDER BY event_id LIMIT 1",
        (MAX_EVENT_BYTES, store._tenant_id, artifact["project_id"], artifact["id"])).fetchone()
    try:
        if row is None:
            return None
        value = json.loads(row["payload_json"])
        if type(value) is not dict or any(value.get(key) != artifact[key] for key in
                ("id", "brand_id", "project_id", "sha256", "uri", "name", "project_revision")):
            return None
        if value.get("creative_relation") is None:
            return None
        relation = CreativeRelation.model_validate(value["creative_relation"]).model_dump()
        base = relation["base"]
        found = store._db.execute(
            "SELECT 1 FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND id=? AND sha256=? AND project_revision<?",
            (store._tenant_id, artifact["project_id"], base["artifact_id"], base["sha256"], artifact["project_revision"])).fetchone()
        return relation if found else None
    except (ValueError, TypeError, KeyError):
        return None
