# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Server-rendered activity view. No account data is sent to third parties or cached."""
from html import escape
from urllib.parse import urlencode


STYLE = """
:root{color-scheme:light;--ink:#171b19;--muted:#505b55;--paper:#f7f7f1;--line:#c9cec4;--accent:#236647}
*{box-sizing:border-box}body{margin:0;color:var(--ink);background:var(--paper);font:16px/1.48 Inter,Arial,sans-serif}
main,header,footer{max-width:1210px;margin:auto;padding:0 clamp(16px,4vw,60px)}
header,footer,.top,.filters,.axis{display:flex;align-items:center;justify-content:space-between;gap:16px}
header{height:72px;border-bottom:1px solid var(--line)}a{color:inherit;text-underline-offset:3px}
.brand{font-size:24px;letter-spacing:-1.5px;font-weight:800;text-decoration:none}.brand:before{content:"";display:inline-block;width:10px;height:10px;background:#bc3834;border-radius:50%;margin:0 9px 2px 0}
.top{align-items:end;padding:38px 0 21px}.top p,.axis,p,small{color:var(--muted)}
h1,h2,p{margin:0}h1{font-size:clamp(34px,5vw,62px);letter-spacing:-.06em;line-height:1.05}.top p{margin-top:8px;font-variant-numeric:tabular-nums}
.filters{flex-wrap:wrap;border-block:1px solid var(--line);padding:13px 0}.periods{display:flex;gap:4px}.periods a,button{display:inline-block;padding:6px 12px;border-radius:4px;text-decoration:none;border:1px solid transparent;font-weight:600}
.periods a[aria-current=true],button{background:var(--ink);color:white}.periods a:focus-visible,a:focus-visible,input:focus-visible,button:focus-visible{outline:3px solid #a64019;outline-offset:3px}
form{display:flex;flex-wrap:wrap;align-items:center;gap:8px}input{font:inherit;max-width:14em;border:1px solid var(--line);border-radius:4px;padding:5px 7px}button{font:inherit;cursor:pointer}
.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin:26px 0;border:1px solid var(--line);background:#fff}
article{padding:18px 20px;border-right:1px solid var(--line)}article:last-child{border:0}article h2{font-weight:600;font-size:15px}article strong{display:block;font-size:clamp(27px,4vw,48px);font-variant-numeric:tabular-nums;letter-spacing:-.045em;margin:8px 0}article p,.note{font-size:14px}
section{margin:25px 0}section>h2{font-size:23px;letter-spacing:-.03em;margin-bottom:10px}.plot{height:108px;display:flex;gap:3px;align-items:end;border-bottom:1px solid #8f9a8b;background:repeating-linear-gradient(to top,transparent 0,transparent 34px,#dce1d7 35px,transparent 36px)}.slot{height:100%;flex:1;display:flex;align-items:end}.bar{width:100%;min-height:2px;background:var(--accent)}.bar.empty{background:#b1b8ae}.axis{font-size:12px;margin-top:6px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:right}th:first-child{text-align:left;white-space:nowrap}thead{background:#e8ebe2}tbody th{font-weight:500}footer{font-size:13px;padding-block:24px;border-top:1px solid var(--line)}
details{padding:18px 0 28px;border-top:1px solid var(--line)}summary{cursor:pointer;font-size:20px;font-weight:700}details p{margin:12px 0}details label{display:inline-flex;align-items:center;gap:6px;margin-right:12px}select{font:inherit;padding:5px;border:1px solid var(--line);border-radius:4px}.scroll table{margin-top:12px}@media(max-width:780px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}article{border:1px solid var(--line)}article:last-child{border:1px solid var(--line)}.filters{align-items:start;gap:12px}.top{padding-top:25px}form label{font-size:14px}}
@media(max-width:425px){.cards{grid-template-columns:1fr 1fr}article{padding:12px}.periods a{padding:5px 8px}.top{display:block}header{height:58px}}
"""


def render_activity(data, *, lang="en", account_code=None, recent=()):
    from .folio import css, gallery, activity_intro
    tr = lang == "tr"

    def t(turkish, english):
        return turkish if tr else english

    account = ""
    if account_code is not None:
        label = t("Idemind hesap kodu", "Idemind account code")
        instruction = t("Codex veya ChatGPT’de “Idemind hesap kodum nedir?” diye sor. İki kodu karşılaştır.",
                        "Ask Codex or ChatGPT “What is my Idemind account code?” and compare the two codes.")
        account = f'<aside aria-label="{label}"><p><b>{label}</b> <code>{escape(account_code)}</code></p><p>{instruction}</p></aside>'

    days = data["days"]
    totals = data["totals"]
    zone = data["timezone"]
    span = len(days)
    title = t("Tasarım süreçleri", "Design activity")
    today = data["through_date"]
    coverage = data["coverage"]

    def url(**args):
        values = {"days": span, "tz": zone, "lang": lang, **args}
        return "/account/activity?" + escape(urlencode(values), quote=True)

    def metric(label, value, note):
        value = "—" if value is None else value
        return f'<article title="{escape(note,quote=True)}"><h2>{label}</h2><strong>{value}</strong><p>{note}</p></article>'

    periods = " ".join(
        f'<a href="{url(days=n)}" aria-current="{str(n == span).lower()}">{n} {t("gün", "days")}</a>'
        for n in (7, 14, 30)
    )
    opening = f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · Idemind</title><style>{STYLE}</style>{css()}</head>
<body><header><a class="brand" href="/">Idemind</a><a href="/account">{t("Hesabım","My account")}</a></header>
<main>{activity_intro(days)}
<div class="filters"><nav class="periods" aria-label="{t('Dönem','Period')}">{periods}</nav>
<form action="/account/activity" method="get"><input type="hidden" name="days" value="{span}"><input type="hidden" name="lang" value="{lang}">
<label for="tz">{t('Saat dilimi','Time zone')}</label><input id="tz" name="tz" maxlength="64" value="{escape(zone,quote=True)}" list="zones">
<datalist id="zones"><option>UTC</option><option>Europe/Istanbul</option><option>Europe/London</option><option>America/New_York</option><option>Asia/Tokyo</option></datalist>
<button>{t('Uygula','Apply')}</button></form></div>
"""
    closing = f"""</main><footer><span>Idemind</span><a href="/support">{t('Destek','Support')}</a></footer></body></html>"""
    if coverage.get("state") == "limited":
        reason = coverage.get("limit_reason")
        if reason == "sqlite_instruction_budget":
            code = reason
            cause = t("Ölçüm sorgusu izin verilen işlem sınırına ulaştı.",
                      "The measurement query reached its processing limit.")
        elif isinstance(reason, str) and reason.startswith("row_budget_"):
            code = reason if reason in {
                "row_budget_artifact_origins", "row_budget_relevant_trace_history", "row_budget_project_starts",
                "row_budget_registered_files", "row_budget_revision_requests", "row_budget_traced_files",
                "row_budget_correction_events"} else "row_budget"
            cause = t("Seçili dönemde taranacak kayıt sayısı sınırı aştı.",
                      "The number of records to scan exceeded the limit for this period.")
        else:
            code = "metrics_query_limited"
            cause = t("Seçili dönemin ölçüm sorgusu tamamlanamadı.", "The query for this period did not complete.")
        action = (t("Daha kısa bir dönem seçebilirsiniz.", "Try a shorter period.") if span > 7
                  else t("Destek isterken tanı kodunu paylaşabilirsiniz.", "Include the diagnostic code when contacting support."))
        heading = t("Bu dönem için hesaplama tamamlanamadı", "Activity could not be calculated for this period")
        notice = (f'<section role="status"><h2>{heading}</h2><p>{cause} {action}</p>'
                  f'<p>{t("Tanı kodu","Diagnostic code")} <code>{code}</code></p></section>')
        return opening + notice + account + closing

    project = metric(t("Aktif proje", "Active projects"), totals["active_projects"],
                     t("Dönem içinde kayıt görülen tekil projeler.", "Distinct projects with recorded activity in the period."))
    readings = metric(t("Kaydedilen çıktı", "Registered outputs"), totals["registered_outputs"],
                      t("Idemind’e kaydedilen farklı çıktılar.", "Distinct outputs registered with Idemind."))
    revisions = metric(t("Revizyon talebi", "Revision requests"), totals["revision_requests"],
                       t("Müşterinin yeni taleplerini de içerir.", "Includes new requests from the client."))
    first = totals["first_drafts_reviewed"]
    selected = totals["first_drafts_selected"]
    rate = f"{selected} / {first}" if first else "—"
    decisions = metric(t("Aynı gün ilk taslak seçimi", "Same-day first-draft selection"), rate,
                       t("Aynı gün açık karar gelen ilk taslaklar içinde seçilenler.",
                         "Selected among first drafts with an explicit decision that day."))
    directions = metric(t("İlk taslaktan seçilen yön", "First-draft directions chosen"),
                        totals["first_draft_directions_chosen"],
                        t("Açık yön seçimi kaydı olan ilk taslaklar.", "First drafts with an explicit working direction choice."))
    maximum = max((d["revision_requests"] or 0 for d in days), default=0)
    bars = []
    for row in days:
        date = row["date"]
        count = row["revision_requests"]
        observed = row["has_observations"]
        height = round(100 * (count or 0) / max(maximum, 1))
        description = (str(count) if observed else t("Kayıt yok", "No records"))
        bars.append(f'<div class="slot" title="{escape(date)} · {description}">'
                    f'<i class="bar {"empty" if not observed else ""}" style="height:{height}%"></i></div>')
    rows = []
    for day in reversed(days):
        date = escape(day["date"])
        when = " " + t("(bugün)", "(today)") if day["date"] == today else ""
        counts = ("active_projects", "registered_outputs", "traced_outputs", "revision_requests",
                  "rejected_outputs", "reopened_outputs")
        cells = "".join(f'<td>{day[k] if day["has_observations"] else "—"}</td>' for k in counts)
        rows.append(f'<tr><th scope="row"><time>{date}</time>{when}</th>{cells}</tr>')
    columns = (t("Tarih","Date"), t("Proje","Projects"), t("Kaydedilen çıktı","Registered outputs"),
               t("İz kaydı olan çıktı","Traced outputs"), t("Revizyon talebi","Revision requests"),
               t("Reddedilen çıktı","Rejected outputs"), t("Yeniden açılan çıktı","Reopened outputs"))
    headings = "".join(f'<th scope="col">{c}</th>' for c in columns)
    compare = _compare(days, tr) + _compare_reviews(days, tr)
    peak = str(maximum)
    issues = _issues(totals, tr)
    coverage_text = t(
        "Ölçümler bu hesaba ulaşan kayıtlara dayanır. Yerelde kalan işler ve bildirilmemiş müşteri kararları görünmez. Bugünün sayıları gün içinde değişir. Tablodaki çizgi o gün kayıt bulunmadığını gösterir.",
        "Only records received for this account are counted. Local-only jobs and unreported client decisions are outside coverage. Today is still in progress. A dash in the table means there are no records for that day.")
    if not any(d["has_observations"] for d in days):
        coverage_text = t("Seçili dönemde gözlenmiş iş kaydı yok. ", "No work records were observed for this period. ") + coverage_text

    if account:
        account='<details><summary>Check your account code</summary>'+account+'</details>'
    more=('<details><summary>Daily records and insights</summary>'+account)
    return opening + gallery(recent) + f"""<div class="cards">{project}{readings}{revisions}{decisions}{directions}</div>
<section><h2>{t('Günlük revizyon talepleri','Daily revision requests')}</h2><div class="plot" aria-hidden="true">{''.join(bars)}</div>
<div class="axis"><span>{escape(data["from_date"])}</span><span>{t('En yüksek','Peak')} {peak}</span><span>{escape(today)}</span></div></section>
{more}{compare}{issues}<section><h2>{t('Gün gün','Daily records')}</h2><div class="scroll" tabindex="0" role="region" aria-label="{t('Günlük ölçüm tablosu','Daily activity table')}">
<table><thead><tr>{headings}</tr></thead><tbody>{''.join(rows)}</tbody></table></div></section>
<section><h2>{t('Ölçüm kapsamı','Measurement coverage')}</h2><p class="note">{coverage_text}</p></section></details>
""" + closing


def _compare(days, tr):
    """Use two equally long completed calendar windows. Keep the sample visible."""
    if any(d["first_drafts_mature"] is None for d in days):
        return ""
    complete = days[:-7]
    n = len(complete) // 2
    if not n:
        msg = ("İki tamamlanmış dönemi karşılaştırmak için 14 veya 30 günü seçin."
               if tr else "Select 14 or 30 days to compare two completed follow-up periods.")
        return f'<section><p class="note">{msg}</p></section>'
    windows = (complete[-2*n:-n], complete[-n:])
    parts = []
    for window in windows:
        selected = sum(d["first_drafts_selected_7d"] for d in window)
        seen = sum(d["first_drafts_reviewed_7d"] for d in window)
        mature = sum(d["first_drafts_mature"] for d in window)
        value = (f"{selected} / {seen} ({round(100 * selected / seen)}%)" if seen
                 else ("Açık karar yok" if tr else "No explicit decisions"))
        coverage = (f"{seen}/{mature} " + ("taslakta karar kayıtlı" if tr else "drafts with a recorded decision")
                    if mature else ("Uygun ilk taslak kaydı yok" if tr else "No eligible first-draft records"))
        parts.append(f'<p>{escape(window[0]["date"])} – {escape(window[-1]["date"])} · <b>{value}</b> · {coverage}</p>')
    heading = "İlk taslak seçimi nasıl değişti?" if tr else "How did first-draft selection change?"
    note = ("İlk taslakları izleyen yedi takvim günü içinde kayda geçen ilk kararlar karşılaştırılır. Dönemler eşit uzunluktadır. Karar sayısı ve kapsama, oranla birlikte gösterilir."
            if tr else "Two equal periods compare the first recorded decision within seven calendar days of each first draft. Counts show how many eligible drafts received a decision.")
    return f'<section><h2>{heading}</h2>{"".join(parts)}<p class="note">{note}</p></section>'



def _compare_reviews(days, tr):
    """Compare file-day review observations, preserving the denominator for each period."""
    complete = days[:-1]
    n = len(complete) // 2
    if not n or any(d["document_reviews"] is None for d in complete):
        return ""
    title = "Belge incelemelerinde sorun oranı" if tr else "Issues found during publication review"
    note = ("İki eşit dönemde, en az bir kontrolü başarısız olan incelemeler / tüm incelemeler. "
            "Aynı dosyanın bir gündeki son incelemesi bir gözlemdir. Bugün hariçtir."
            if tr else "Two equal periods show reviews with at least one failed check / all reviews. "
            "The last review of a file each day is one observation. Today is excluded.")
    parts = []
    for window in (complete[-2*n:-n], complete[-n:]):
        failed = sum(d["document_reviews_with_failures"] for d in window)
        count = sum(d["document_reviews"] for d in window)
        value = (f"{failed} / {count} ({round(100 * failed / count)}%)" if count else
                 ("İnceleme kaydı yok" if tr else "No reviews recorded"))
        parts.append(f'<p>{escape(window[0]["date"])} – {escape(window[-1]["date"])} · <b>{value}</b></p>')
    return f'<section><h2>{title}</h2>{"".join(parts)}<p class="note">{note}</p></section>'


def _issues(totals, tr):
    heading = "Hangi konularda düzeltme istendi?" if tr else "What needed a correction?"
    codes = totals.get("correction_checks")
    if codes is None:
        return ""
    labels = {
        "protected_elements": ("Korunması gereken öğeler", "Protected elements"),
        "reference_fit": ("Referansa uygunluk", "Reference fit"),
        "brand_world": ("Markanın görsel dili", "Brand visual language"),
        "alternative_number": ("Alternatif numarası", "Alternative number"),
        "asset_variant": ("Görsel öğe varyantı", "Asset variant"),
        "delivery_format": ("Teslim formatı", "Delivery format"),
        "optical_alignment":("Optik hizalama","Optical alignment"), "spacing":("Boşluk","Spacing"),
        "reading_order":("Okuma sırası","Reading order"), "text_hierarchy":("Yazı hiyerarşisi","Type hierarchy"),
        "source_fidelity":("Kaynağa sadakat","Source fidelity"), "typography":("Tipografi","Typography"),
        "layout_relationship":("Öğeler arası ilişki","Layout relationship")}
    def label(key):
        return escape(labels[key][0 if tr else 1] if key in labels else key.replace("_", " "))

    items = "".join(f"<li>{label(k)} · <b>{v}</b></li>"
                    for k, v in sorted(codes.items(), key=lambda item: (-item[1], item[0])) if v)
    if not items:
        message = ("Seçili dönemde türü kaydedilmiş düzeltme notu yok." if tr
                   else "No classified correction notes were recorded in this period.")
        body = f"<p>{message}</p>"
    else:
        body = f"<ul>{items}</ul>"
    note = ("Bir not birden fazla konu içerebilir. Talebin nedeni ayrıca kaydedilmediyse bir tasarım hatası olduğu varsayılmaz."
            if tr else "One note can cover several topics. A request alone does not establish a design defect.")
    section = f'<section><h2>{heading}</h2>{body}<p class="note">{note}</p></section>'
    checks = totals.get("document_checks") or {}
    checked = totals.get("document_reviews")
    categories = {"series":("Seri tutarlılığı","Series consistency"),
                  "finishing_zones":("Baskı bölgeleri","Finishing areas"),
                  "captions":("Künyeler","Captions"), "source_treatment":("Kaynağa uygunluk","Source treatment")}
    title = "Belge kontrolleri" if tr else "Publication checks"
    if not checked:
        text = "Bu dönemde kayıtlı belge incelemesi yok." if tr else "No publication reviews were recorded in this period."
        return section + f"<section><h2>{title}</h2><p>{text}</p></section>"
    head = ("Kontrol", "Geçti", "Kaldı", "Belirsiz", "Uygulanmaz", "Bildirilmedi") if tr else (
        "Check", "Passed", "Failed", "Unknown", "Not applicable", "Unreported")
    headings = "".join(f'<th scope="col">{v}</th>' for v in head)
    rows = []
    for key, names in categories.items():
        if key in checks:
            cells = "".join(f'<td>{checks[key][k]}</td>' for k in ("pass", "fail", "unknown", "not_applicable", "unreported"))
            rows.append(f'<tr><th scope="row">{names[0 if tr else 1]}</th>{cells}</tr>')
    text = (f"{checked} inceleme. Aynı proje, brief ve dosya için dönemdeki son rapor sayılır." if tr else
            f"{checked} reviews. Each project, brief and output counts once using its latest review in the period.")
    return section + (f'<section><h2>{title}</h2><p>{text}</p><div class="scroll">'
                      f'<table><thead><tr>{headings}</tr></thead><tbody>{"".join(rows)}</tbody></table></div></section>')
