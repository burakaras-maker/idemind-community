# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded, report-only meaningful-design labels, separate from file history.

This policy classifies caller-reported changes. It does not inspect pixels,
authenticate a user's instruction, approve a design, or authorize execution.
"""
from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

POLICY_VERSION = "meaningful-design-v1"
MAX_EVENT_BYTES = 16384


class DesignVersionBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    artifact_id: Annotated[str, Field(min_length=1, max_length=200)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @field_validator("artifact_id")
    @classmethod
    def valid_identifier(cls, value):
        if value != value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("Invalid artifact identity")
        return value


class DesignChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    assessment: Literal["significant", "minor", "uncertain"]
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    current_instruction: Literal["new_milestone", "retain_milestone"] | None = None
    base: DesignVersionBase | None = None

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value):
        if not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("Reason must be bounded plain text")
        return value


class DesignVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    schema_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    policy_version: Literal["meaningful-design-v1"]
    milestone: Annotated[int, Field(strict=True, ge=1, le=9007199254740991)] | None
    decision: Literal["initial", "new_milestone", "retain_milestone", "unclassified"]
    basis: Literal["current_user_instruction", "reported_assessment", "unassessed"]
    assessment: Literal["significant", "minor", "uncertain"]
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    base: DesignVersionBase | None
    semantic_verified: Annotated[bool, Field(strict=True)]
    authorizes_execution: Annotated[bool, Field(strict=True)]

    _valid_reason = field_validator("reason")(DesignChange.valid_reason.__func__)

    @model_validator(mode="after")
    def consistent_record(self):
        if self.semantic_verified is not False or self.authorizes_execution is not False:
            raise ValueError("Design labels cannot verify semantics or grant authority")
        if (self.milestone is None) != (self.decision == "unclassified"):
            raise ValueError("Unclassified designs have no meaningful milestone")
        if self.decision == "initial" and (self.milestone != 1 or self.base is not None):
            raise ValueError("Initial design identity is invalid")
        if self.decision in {"new_milestone", "retain_milestone"} and self.base is None:
            raise ValueError("A classified change requires its exact base")
        return self


def classify_design_version(change, *, base, base_version, first_artifact,
                            maximum_milestone, identical_bytes):
    """Pure decision; callers verify identities and hold their write/CAS lock."""
    assessment = change["assessment"] if change else "uncertain"
    instruction = change.get("current_instruction") if change else None
    reason = change["reason"] if change else "No meaningful-change assessment was supplied."
    basis = "current_user_instruction" if instruction else "reported_assessment" if change else "unassessed"
    milestone = base_version["milestone"] if base_version else None
    decision = "retain_milestone" if milestone is not None else "unclassified"
    if first_artifact:
        milestone, decision = 1, "initial"
    elif not identical_bytes and (instruction == "new_milestone" or
                                 instruction is None and assessment == "significant"):
        milestone, decision = maximum_milestone + 1, "new_milestone"
    record = dict(schema_version=1, policy_version=POLICY_VERSION, milestone=milestone,
                  decision=decision, basis=basis, assessment=assessment, reason=reason,
                  base=base, semantic_verified=False, authorizes_execution=False)
    return DesignVersion.model_validate(record).model_dump()
