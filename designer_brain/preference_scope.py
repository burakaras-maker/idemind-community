# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Typed preference applicability, never identity, capability or authorization.

The host and phase are caller reports. Scope binds an explicitly reviewed
preference to its intended use; no field proves who made the statement.
"""
from __future__ import annotations

from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ContextHost = Literal["chatgpt", "codex", "other"]
ContextPhase = Literal["source_selection", "generation", "editing", "delivery"]


class PreferenceScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    host: Literal["shared", "chatgpt", "codex"]
    kind: Literal["taste", "decision_principle", "workflow", "generation_provider", "editing_tool"]
    phase: Literal["any", "source_selection", "generation", "editing", "delivery"]

    @model_validator(mode="after")
    def check_phase(self):
        if type(self.version) is not int:
            raise ValueError("Scope version must be an integer")
        if self.kind in {"taste", "decision_principle"} and (self.host != "shared" or self.phase != "any"):
            raise ValueError("General taste and decision principles are shared; preserve conditions in applies_when")
        if self.kind == "generation_provider" and self.phase != "generation":
            raise ValueError("A generation provider applies only to generation")
        if self.kind == "editing_tool" and self.phase not in {"editing", "delivery"}:
            raise ValueError("An editing tool applies only to editing or delivery")
        return self


def parse_preference_scope(value, category):
    if value is None:
        return None
    try:
        if not isinstance(value, dict):
            raise ValueError("Scope must be an object")
        scope = PreferenceScope.model_validate(value)
        expected = {"taste": "visual_preference", "decision_principle": "decision_principle"}.get(scope.kind, "workflow")
        if category != expected:
            raise ValueError("Scope kind and memory category disagree")
        return scope.model_dump()
    except (ValidationError, ValueError, TypeError):
        from .store import BrainStoreError
        raise BrainStoreError("validation_error", "Preference scope needs a supported host, kind and phase consistent with its category", field="preference_scope") from None


def validate_context_scope(current_host, phase):
    from .store import BrainStoreError
    if current_host is not None and (not isinstance(current_host, str) or current_host not in {"chatgpt", "codex", "other"}):
        raise BrainStoreError("validation_error", "current_host must be chatgpt, codex, other or omitted", field="current_host")
    if phase is not None and (not isinstance(phase, str) or phase not in {"source_selection", "generation", "editing", "delivery"}):
        raise BrainStoreError("validation_error", "phase must be source_selection, generation, editing, delivery or omitted", field="phase")


SCOPE_SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_designer_memory_scopes(
 tenant_id TEXT NOT NULL,memory_id TEXT NOT NULL,scope_version INTEGER NOT NULL,
 host TEXT NOT NULL,kind TEXT NOT NULL,phase TEXT NOT NULL,
 PRIMARY KEY(tenant_id,memory_id),
 FOREIGN KEY(tenant_id,memory_id) REFERENCES brain_designer_memories(tenant_id,id) ON DELETE CASCADE,
 CHECK(scope_version=1),
 CHECK(host IN ('shared','chatgpt','codex')),
 CHECK(kind IN ('taste','decision_principle','workflow','generation_provider','editing_tool')),
 CHECK(phase IN ('any','source_selection','generation','editing','delivery')),
 CHECK(kind NOT IN ('taste','decision_principle') OR (host='shared' AND phase='any')),
 CHECK(kind!='generation_provider' OR phase='generation'),
 CHECK(kind!='editing_tool' OR phase IN ('editing','delivery'))
);
CREATE TRIGGER IF NOT EXISTS brain_designer_memory_scopes_no_update BEFORE UPDATE ON brain_designer_memory_scopes
BEGIN SELECT RAISE(ABORT,'Preference scope is immutable; propose a reviewed replacement'); END;
CREATE TRIGGER IF NOT EXISTS brain_designer_memory_scopes_no_delete BEFORE DELETE ON brain_designer_memory_scopes
WHEN EXISTS(SELECT 1 FROM brain_designer_memories m WHERE m.tenant_id=OLD.tenant_id AND m.id=OLD.memory_id)
 AND NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations a WHERE a.tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Preference scope cannot be detached from its memory'); END;
"""
