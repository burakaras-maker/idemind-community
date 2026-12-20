# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Start the self-hosted runtime from a private local data directory."""
from pathlib import Path
import os
import sys

def run():
    if hasattr(os, "umask"):
        os.umask(0o077)
    os.environ["IDEMIND_EDITION"]="community"
    os.environ.setdefault("IDEMIND_STUDIO","1")
    os.environ.setdefault("IDEMIND_DISPLAY_PREVIEW_WRITES","1")
    if not os.getenv("DESIGNER_DB"):
        folder=Path.home()/".idemind-community"
        if folder.is_symlink():
            raise SystemExit("Set DESIGNER_DB to a private location.")
        folder.mkdir(mode=0o700,exist_ok=True)
        os.environ["DESIGNER_DB"]=str(folder/"memory.sqlite3")
    elif not Path(os.environ["DESIGNER_DB"]).is_absolute():
        raise SystemExit("Set DESIGNER_DB to an absolute private path.")
    if os.environ.get("DESIGNER_SECRET_FILE"):
        os.environ["DESIGNER_WEB_CLIENT_SECRET"]=Path(os.environ["DESIGNER_SECRET_FILE"]).read_text().strip()
    from designer_brain.__main__ import main
    return main(sys.argv[1:])

if __name__=="__main__":
    raise SystemExit(run())
