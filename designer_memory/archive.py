# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
import json,hashlib,re
from datetime import datetime, timezone

def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


QUOTE_PARSER_VERSION = "quote-boundary-v2"
QUOTE_BOUNDARY = re.compile(
    r"(?im)^(?:[-_]{3,}\s*(?:Original Message|Orijinal (?:[İI]leti|Mesaj)|Forwarded message).*|"
    r"(?:From|Kimden|Gönderen):\s*\S.*|On .{5,}wrote:\s*|>{1,}\s*)"
    r"|^(?:Kimden|Gönderen)[ \t]+[\"“][^\r\n\"”]+[\"”][^\r\n]*\r?\n"
    r"(?:[ \t]*\r?\n)?[ \t]*(?:Kime|Tarih|Gönderildi|Konu)[ \t]*(?::|[\"“])"
)


def split_quote(text):
    """Heuristic boundary only. Full text always remains available."""
    match = QUOTE_BOUNDARY.search(text)
    return (text[: match.start()].rstrip(), text[match.start():]) if match else (text, "")


