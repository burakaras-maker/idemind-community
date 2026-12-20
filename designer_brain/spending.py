# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Guardrails for a single-instance deployment. All byte amounts are logical, not provider invoices."""
from datetime import datetime, timezone
from threading import Lock
import logging
from hashlib import sha256
import os
MIB=1024*1024
log=logging.getLogger(__name__)

class Traffic:
    # File-backed services reserve in the durable ledger. Only in-memory tests use this fallback.
    def __init__(self):
        self.lock=Lock()
        self.date=None
        self.counts={}
    def allow(self,kind,tenant,amount=1,*,db=None):
        if db and str(db)!=":memory:":
            from .studio.meter import reserve
            return reserve(db,tenant,**{kind:amount})
        per_user,total={'preview':(128*MIB,256*MIB),'operations':(5000,25000),'archive_write':(1024,4096)}[kind]
        day=datetime.now(timezone.utc).date()
        if type(amount)!=int or amount<=0:return False
        with self.lock:
            if day!=self.date:self.counts.clear();self.date=day
            user=self.counts.get((kind,tenant),0)
            all_used=self.counts.get(kind,0)
            if user+amount>per_user or all_used+amount>total:return False
            if all_used*5<total*4<=(all_used+amount)*5:
                log.warning("Daily %s budget reached 80 percent",kind)
            self.counts[kind,tenant]=user+amount
            self.counts[kind]=all_used+amount
            return True
traffic=Traffic()
