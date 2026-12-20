# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Derived-cache expiration only; no model work, original deletion or migration."""
from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import threading
import time

PURGE_INTERVAL_SECONDS=60

def purge_connection(db, now=None, tenant_id=None):
    """Caller owns the transaction. Secure-delete expired preview rows only."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='brain_workspace_previews'").fetchone():return 0
    from .selected_previews import live_condition
    query='DELETE FROM brain_workspace_previews WHERE NOT ' + live_condition()
    args=[time.time() if now is None else now]
    if tenant_id is not None:query+=' AND tenant_id=?';args.append(tenant_id)
    if db.execute(query.replace('DELETE FROM','SELECT 1 FROM',1) + ' LIMIT 1',args).fetchone() is None:
        return 0
    db.execute('PRAGMA secure_delete=ON')
    return db.execute(query,args).rowcount

def purge_database(path):
    from .store import SCHEMA_VERSION
    path=Path(path).resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=1)) as db:
        if db.execute('SELECT version FROM brain_schema_info').fetchall()!=[(SCHEMA_VERSION,)]:raise ValueError('Preview maintenance requires the current schema; never migrates')
        db.execute('BEGIN IMMEDIATE')
        count=purge_connection(db);db.commit()
        # Busy readers may delay physical WAL truncation; never rewind them.
        checkpoint=db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
    return {'expired_preview_rows_removed':count,'wal_checkpoint_busy':bool(checkpoint[0])}

class PreviewMaintenance:
    """One process-lifetime worker; stopped services purge on next startup.

    Backup/export also exclude expired cache independently. Immutable historical
    backups have their own operator retention and are not rewritten here.
    """
    def __init__(self,path,interval=PURGE_INTERVAL_SECONDS):
        self.path=path;self.interval=interval;self.stop_event=threading.Event();self.thread=None
    def run_once(self):return purge_database(self.path)
    def start(self):
        self.run_once()
        self.thread=threading.Thread(target=self._run,name='idemind-preview-retention',daemon=True);self.thread.start()
    def _run(self):
        while not self.stop_event.wait(self.interval):
            try:self.run_once()
            except Exception:logging.getLogger('designer_brain').error('Preview expiration cleanup failed; next maintenance cycle will retry')
    def stop(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=2)
    def __enter__(self):self.start();return self
    def __exit__(self,*args):self.stop()

if __name__=='__main__':
    import argparse,json
    parser=argparse.ArgumentParser(description='Purge expired derived previews only; no migration or original deletion')
    parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(purge_database(args.db)))
