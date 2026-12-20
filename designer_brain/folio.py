# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Server-rendered account and activity views. No external tracking or web fonts."""
from html import escape
from pathlib import Path
from urllib.parse import urlencode
from datetime import date
from functools import lru_cache

@lru_cache(maxsize=1)
def css():
    return '<style>'+Path(__file__).with_name('folio.css').read_text(encoding='utf8')+'</style>'

def sculpture():
    return '<div class="sculpture" aria-hidden="true"><div class="stack">'+''.join('<i></i>' for _ in range(5))+'<b><img src="/assets/idemind.png" alt=""></b></div></div>'

def intro(signed,state,notice):
    active=signed and state=='active'
    label={'active':'Access enabled','paused':'Access paused','deleted':'Access closed'}[state] if signed else 'Signed out'
    link=('<a class="go" href="/account/activity">Design activity ↗</a>' if active else
          '<a class="go" href="/account/login">Sign in ↗</a>' if not signed else
          '<a class="go" href="#disconnect-title">Review access ↓</a>')
    text=('Review your work and app access.' if active else
          'Use the same login you use with ChatGPT or Codex.' if not signed else
          'Your saved work stays private while access is paused.' if state=='paused' else
          'This account cannot reconnect to Idemind.')
    return f'''<section class="folio hero" aria-labelledby="account-title"><div><span class="state {state if signed else 'off'}">{label}</span>
<h1 id="account-title">Your account</h1><p>{text}</p>{link}</div>{sculpture()}</section>{notice}'''

def gallery(items):
    if not items:
        return ''
    cards=[]
    for item in items[:4]:
        name=escape(str(item['name'])[:110])
        url='/account/preview?'+urlencode({'id':item['id']})
        cards.append(f'<a href="{url}" class="proof"><img loading="lazy" src="{url}" alt="{name}"><span>{name}</span></a>')
    return '<section class="proofs"><h2>Recently saved</h2><div>'+''.join(cards)+'</div></section>'

def activity_intro(days):
    start,end=[date.fromisoformat(x['date']) for x in (days[0],days[-1])]
    count=sum(1 for d in days if d["has_observations"])
    label='active day' if count==1 else 'active days'
    return f'''<section class="hero folio" aria-labelledby="activity-title"><div><span class="state active">{start:%b %d, %Y} – {end:%b %d, %Y}</span><h1 id="activity-title">Design activity</h1><p>{count} {label} in the last {len(days)} days</p></div>{rhythm(days)}</section>'''

def rhythm(days):
    series=days[-7:]
    values=[d.get("registered_outputs",0) or 0 for d in series]
    if not any(values):return sculpture()
    peak=max(values)
    bars="".join(f'<i style="--level:{round(v*100/peak)}%" title="{escape(d["date"])} · {int(v)}"></i>' for d,v in zip(series,values))
    return f'<div class="rhythm" aria-label="Saved outputs over the last seven days"><div>{bars}</div><span>Outputs · last 7 days</span></div>'