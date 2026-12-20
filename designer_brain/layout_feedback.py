# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A small vocabulary for same-brand inspection suggestions. Never retain copy here."""
import re
from typing import Literal, get_args


ElementRole = Literal["title", "body", "caption", "image", "logo", "price", "product", "cta"]
LayoutRelation = Literal["left_edges", "right_edges", "top_edges", "bottom_edges",
                         "vertical_gap", "horizontal_gap"]


def valid_relation(value):
    return (type(value) is dict and set(value) == {"subject", "anchor", "relation"}
            and value["subject"] in get_args(ElementRole) and value["anchor"] in get_args(ElementRole)
            and value["subject"] != value["anchor"] and value["relation"] in get_args(LayoutRelation))


# The panel sends a plain note. Recognize explicit complete instructions only.
# Never persist arbitrary strings, mood, direction of change or pixel offsets.
_TITLE_BODY = (
    (r"(?:başlığın|başlığın görünen) (sol|sağ) kenarını (?:metin bloğuyla|açıklamayla) hizala", "edges"),
    (r"(?:başlıkla açıklamanın|başlık ve açıklamanın) (?:görünen )?(sol|sağ) kenarlarını hizala", "edges"),
)

_ROLE_NAMES = {
    "title": ("title", "headline", "başlık"), "body": ("body", "body text", "text block", "açıklama", "metin bloğu"),
    "caption": ("caption", "altyazı"), "image": ("image", "photo", "görsel", "fotoğraf"), "logo": ("logo",),
    "price": ("price", "fiyat"), "product": ("product", "ürün"), "cta": ("cta", "button", "buton"),
}
_ROLE_BY_NAME = {name:role for role, names in _ROLE_NAMES.items() for name in names}
_ROLE_WITH = {
    "başlıkla":"title", "başlık ile":"title", "açıklamayla":"body", "metin bloğuyla":"body",
    "altyazıyla":"caption", "alt yazıyla":"caption", "fotoğrafla":"image", "görselle":"image",
    "logoyla":"logo", "fiyatla":"price", "ürünle":"product", "butonla":"cta",
}
_ROLE_BY_NAME.update({"alt yazı":"caption", "photograph":"image"})
_DIRECTIVES = (
    (r"(?P<subject>[\w ]+) (?:ile|ve) (?P<anchor>[\w ]+) arasındaki (?P<axis>dikey|yatay) boşluğu (?:artır|azalt|kontrol et)", "gap"),
    (r"(?:increase|reduce|check) the (?P<axis>vertical|horizontal) gap between (?:the )?(?P<subject>[\w ]+) and (?:the )?(?P<anchor>[\w ]+)", "gap"),
    (r"align the (?:visible )?(?P<axis>left|right|top|bottom) edges of (?:the )?(?P<subject>[\w ]+) and (?:the )?(?P<anchor>[\w ]+)", "edges"),
    (r"(?:give|allow) (?:the )?(?P<subject>[\w ]+) and (?:the )?(?P<anchor>[\w ]+?) (?:a (?:little|bit) )?(?:more |less )?(?P<axis>vertical|horizontal) (?:breathing room|space)", "gap"),
    (r"leave (?:a (?:little|bit) )?(?:more |less )?(?P<axis>vertical|horizontal) (?:breathing room|space) between (?:the )?(?P<subject>[\w ]+) and (?:the )?(?P<anchor>[\w ]+)", "gap"),
)
_WITH_ALTERNATIVES = "|".join(re.escape(name) for name in sorted(_ROLE_WITH, key=len, reverse=True))
_TURKISH_SPACING = re.compile(
    rf"(?:(?P<with>{_WITH_ALTERNATIVES})|(?P<subject>[\w ]+) (?:ile|ve)) (?P<anchor>[\w ]+?) "
    r"arasında(?:ki)? (?P<axis>dikey|yatay)(?:de|da)? (?:biraz (?:daha )?)?"
    r"(?:(?:nefes|boşluk|mesafe|alan) bırak|(?:boşluğu|aralığı|mesafeyi) (?:aç|artır|azalt|daralt))")


def explicit_panel_relation(note):
    if len(note) > 240:
        return None
    normalized = " ".join(note.lower().replace("i\u0307", "i").strip().rstrip(".!").split())
    normalized = normalized.removeprefix("lütfen ").removeprefix("please ")
    spacing = _TURKISH_SPACING.fullmatch(normalized)
    if spacing:
        subject = _ROLE_WITH.get(spacing["with"]) or _ROLE_BY_NAME.get(spacing["subject"])
        anchor = _ROLE_BY_NAME.get(spacing["anchor"])
        if subject and anchor and subject != anchor:
            relation = "vertical_gap" if spacing["axis"] == "dikey" else "horizontal_gap"
            return {"subject":subject, "anchor":anchor, "relation":relation}
    for pattern, kind in _TITLE_BODY:
        match = re.fullmatch(pattern, normalized)
        if match:
            axis = {"sol":"left", "sağ":"right"}[match[1]]
            return {"subject":"title", "anchor":"body", "relation":axis + "_" + kind}
    for pattern, kind in _DIRECTIVES:
        match = re.fullmatch(pattern, normalized)
        if match:
            subject = _ROLE_BY_NAME.get(match["subject"])
            anchor = _ROLE_BY_NAME.get(match["anchor"])
            if subject and anchor and subject != anchor:
                axis = {"dikey":"vertical", "yatay":"horizontal"}.get(match["axis"], match["axis"])
                return {"subject":subject, "anchor":anchor, "relation":axis + "_" + kind}
    return None


# Historical classification is an explicit owner-authorized action. Require
# the cited statement to mention the two elements and the proposed relation;
# a clarification is needed when the selected note only says "make it better".
_ELEMENT_WORDS = {
    "title": r"başlı[kğ]|title|headline", "body": r"met[iı]n|metn|açıklama|body|text block",
    "caption": r"alt ?yazı|caption", "image": r"görsel|fotoğraf|image|photo",
    "logo": r"logo", "price": r"fiyat|price", "product": r"ürün|product", "cta": r"buton|düğme|button|cta",
}
_AXIS_WORDS = {
    "left_edges":r"sol|left", "right_edges":r"sağ|right", "top_edges":r"üst\b|top", "bottom_edges":r"alt\b|bottom",
    "horizontal_gap":r"yatay|horizontal|yanına|yanında|beside", "vertical_gap":r"dikey|vertical|altında|üstünde|below|above",
}


def supports_annotation(source, quote, relation):
    if quote.strip() != source.strip() and quote.strip() not in [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", source)]:
        return False
    normalized = quote.lower().replace("i\u0307", "i")
    if ("?" in normalized or re.search(r"\b(?:not|never|don't|don’t|do not|değil\w*|istemiyorum|"
                                       r"bırakma|hizalama(?:yın)?|artırma|azaltma)\b", normalized)):
        return False
    if not re.search(r"\b(?:bırak|artır|azalt|daralt|genişlet|hizala\b|düzelt|kontrol et|isteniyor|gerekiyor|"
                     r"sıkışık|kaymış|dengesiz|fazla|çok yakın|çok uzak|too |tight|misalign|uneven|"
                     r"increase|reduce|adjust|align\b|move|leave|give|should|needs? to)\w*", normalized):
        return False
    terms = [_ELEMENT_WORDS[relation[side]] for side in ("subject", "anchor")]
    terms.append(_AXIS_WORDS[relation["relation"]])
    terms.append(r"boşlu[kğ]|mesafe|aralı[kğ]|ara[smy]|nefes|yakın|uzak|gap|spac|room|distance"
                 if relation["relation"].endswith("_gap") else r"kenar|hiza|aks|align|edge|flush")
    return all(re.search(r"\b(?:" + pattern + ")", normalized) for pattern in terms)
