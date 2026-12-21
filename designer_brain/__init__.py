# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tenant-isolated Designer Brain product domain."""

__version__ = "0.7.116.dev1"

from .store import BrainStore, BrainStoreError

__all__ = ["BrainStore", "BrainStoreError"]
