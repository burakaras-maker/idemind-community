# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Non-secret operational switches; rollback keeps the current schema and erasure paths."""
import os


LEARNING_OPERATIONS = frozenset({
    "propose_learning_candidate", "get_learning_candidate", "plan_learning_evaluation",
    "get_learning_evaluation", "evaluate_learning_candidate", "review_learning_candidate",
    "rollback_learning_candidate",
})


def learning_enabled():
    value = os.environ.get("DESIGNER_RSI_ENABLED", "1")
    if value not in {"0", "1"}:
        raise ValueError("DESIGNER_RSI_ENABLED must be 0 or 1")
    return value == "1"
