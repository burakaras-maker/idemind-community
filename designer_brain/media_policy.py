# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded operator configuration for permanent media; never a tool override.

Defaults retain the qualified 256/512 MiB budgets. Configuration only changes
admission for future writes; it never deletes retained media or replaces the
independent per-file, transaction and physical free-space guards.
"""
from __future__ import annotations

import os
import re

MIB = 1024 * 1024
ACCOUNT_ENV = 'DESIGNER_MEDIA_ACCOUNT_MIB'
SERVICE_ENV = 'DESIGNER_MEDIA_SERVICE_MIB'
# The current runtime/custody database inspector is bounded to 1 GiB. Keep
# permanent media below it; larger deployments require separate qualification.
ACCOUNT_RANGE_MIB = (256, 768)
SERVICE_RANGE_MIB = (512, 768)


class MediaPolicyError(ValueError):
    code = 'media_configuration_invalid'


def _configured_bytes(name, fallback, allowed):
    value = os.environ.get(name)
    if value is None:
        return fallback
    # Reject empty, signed, whitespace-padded, exponent, non-ASCII and boolean
    # spellings instead of silently changing the intended operator budget.
    if (type(value) is not str or not 1 <= len(value) <= 4
            or re.fullmatch(r'[1-9][0-9]*', value) is None):
        raise MediaPolicyError('Permanent media limits need canonical integer MiB values')
    amount = int(value)
    if not allowed[0] <= amount <= allowed[1]:
        raise MediaPolicyError('Permanent media limit is outside its bounded operator range')
    return amount * MIB


def media_limits():
    """Read validated service configuration, independent of tenant/model input."""
    from .artwork_library import ACCOUNT_BYTES, SERVICE_BYTES
    account = _configured_bytes(ACCOUNT_ENV, ACCOUNT_BYTES, ACCOUNT_RANGE_MIB)
    service = _configured_bytes(SERVICE_ENV, SERVICE_BYTES, SERVICE_RANGE_MIB)
    configured = ACCOUNT_ENV in os.environ or SERVICE_ENV in os.environ
    if configured and account > service:
        raise MediaPolicyError('Account media limit cannot exceed the service limit')
    return {'account_bytes': account, 'service_bytes': service,
            'source': 'operator_environment' if configured else 'qualified_defaults',
            'retained_media_modified': False}
