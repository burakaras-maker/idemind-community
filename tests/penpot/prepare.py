# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Configure the upstream Compose file for a single isolated CI job."""
import os
from pathlib import Path
import secrets
f = Path(os.environ['COMPOSE_FILE'])
assert str(f)=='/tmp/penpot-smoke.yaml' and not f.is_symlink()
s=f.read_text()
for a,b in [
    ('change-this-insecure-key',secrets.token_hex(48)),
    ('PENPOT_DATABASE_PASSWORD: penpot','PENPOT_DATABASE_PASSWORD: __db__'),
    ('POSTGRES_PASSWORD=penpot','POSTGRES_PASSWORD=__db__'),
    ('9001:8080','127.0.0.1:9001:8080'),
    ('8025:8025','127.0.0.1:8025:8025'),
    ('disable-email-verification enable-smtp enable-prepl-server disable-secure-session-cookies enable-mcp',
     'enable-demo-users enable-plugins disable-email-verification disable-secure-session-cookies disable-onboarding'),
    ('PENPOT_TELEMETRY_ENABLED: "true"','PENPOT_TELEMETRY_ENABLED: "false"'),
]:
    assert s.count(a)==1,a
    s=s.replace(a,b)
s=s.replace('__db__',secrets.token_hex(32))
f.chmod(0o600)
f.write_text(s)
Path('/tmp/compose-ready').touch()
