# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Request-independent operational error reporting at the MCP boundary."""

from __future__ import annotations

import logging
import sqlite3
import uuid
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
_LOG = logging.getLogger("designer_brain")


def report_failure(operation: str, error: Exception) -> str:
    """Return a support code. Never pass exception objects or arguments to logging."""
    from .service import OPERATIONS

    incident = uuid.uuid4().hex
    try:
        # All operation labels come from the server, never the inbound JSON.
        if operation not in OPERATIONS and operation != "show_artwork_preview":
            operation = "unknown"
        category = "internal"
        for kind, label in (
            (sqlite3.Error, "storage"),
            (TimeoutError, "timeout"),
            (ConnectionError, "connection"),
            (OSError, "io"),
            (ValueError, "value"),
            (TypeError, "type"),
        ):
            if isinstance(error, kind):
                category = label
                break
        # Take line numbers only from installed package modules. Exclude the
        # exception type name, its message, local variables and absolute paths.
        locations = []
        frame = error.__traceback__
        while frame:
            path = Path(frame.tb_frame.f_code.co_filename)
            if path.parent == _PACKAGE and path.suffix == ".py" and path.stem.isidentifier():
                locations.append(f"{path.stem}:{frame.tb_lineno}")
            frame = frame.tb_next
        _LOG.error(
            "Design operation failed operation=%s incident=%s category=%s location=%s",
            operation,
            incident,
            category,
            ",".join(locations[-5:]) or "unknown",
        )
    except Exception:
        # Reporting must never turn a sanitized reply into a raw exception.
        pass
    return incident
