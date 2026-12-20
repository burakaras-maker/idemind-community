# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Text-only operator policy publication, separate from internal drafting notes."""
from dataclasses import dataclass
from datetime import date
from html import escape
import json
from pathlib import Path


@dataclass(frozen=True)
class PolicyDocument:
    title: str
    sections: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PolicyPages:
    effective_date: str
    privacy: PolicyDocument
    terms: PolicyDocument


def load_policy_pages(filename):
    path = Path(filename)
    if not path.is_file() or path.stat().st_size > 128000:
        raise ValueError('Policy publication file missing or too large')
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or set(value) != {'publication_approved','effective_date','privacy','terms'} or value['publication_approved'] is not True:
        raise ValueError('An explicit operator publication decision is required')
    date.fromisoformat(value['effective_date'])
    documents = []
    for kind in ('privacy','terms'):
        raw = value[kind]
        if not isinstance(raw,dict) or set(raw) != {'title','sections'} or not isinstance(raw['sections'],list) or not 1 <= len(raw['sections']) <= 40:
            raise ValueError('Invalid policy document')
        sections = []
        for section in raw['sections']:
            if not isinstance(section,dict) or set(section) != {'heading','text'}:
                raise ValueError('Invalid policy section')
            sections.append((section['heading'],section['text']))
        for text in [raw['title'], *(part for section in sections for part in section)]:
            if not isinstance(text,str) or not text.strip() or len(text)>20000 or '\x00' in text:
                raise ValueError('Invalid policy text')
            if '[TODO' in text or '[PUBLISHER_' in text or '[PROCESSING_' in text:
                raise ValueError('Unfinished policy placeholder')
        documents.append(PolicyDocument(raw['title'],tuple(sections)))
    return PolicyPages(value['effective_date'],*documents)


def render_policy_page(pages, kind):
    from .webui import _page
    document = getattr(pages,kind)
    sections_source = document.sections
    sections = ''.join('<section class="boundary-note"><div><h2>'+escape(heading)+'</h2>'+''.join('<p>'+escape(paragraph)+'</p>' for paragraph in text.split('\n\n'))+'</div></section>' for heading,text in sections_source)
    return _page(title=document.title+' — Idemind',
        header_actions='<a class="nav-link" href="/account">Your account</a>',
        main='<section class="intro policy-intro"><p class="eyebrow">Idemind / '+kind+'</p><h1>'+escape(document.title)+'</h1><p class="policy-date">Effective date: '+escape(pages.effective_date)+'</p></section>'+sections,
        footer='<p>Idemind</p><a href="/privacy">Privacy</a><a href="/terms">Terms</a><a href="/support">Support</a>')
