# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Dependency-free Idemind service and account pages. No account actions run here."""
from __future__ import annotations

from html import escape


# The existing plugin icon, served as a fixed public asset for sign-in branding.
# Keeping it in a packaged module also includes it in both Docker build paths.
IDEMIND_LOGO_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 256 256" role="img" aria-label="Idemind"><title>Idemind</title><image width="256" height="256" href="data:image/png;base64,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"/></svg>\n'
_CSS = """
:root { color-scheme: light; --paper:#f6f5f2; --ink:#151515; --muted:#535353;
  --line:#d2d0cc; --red:#bd303a; --soft:#e9e7e3; --danger:#a61d29; }
* { box-sizing:border-box; }
html { scroll-behavior:auto; }
body { margin:0; background:var(--paper); color:var(--ink);
  font-family:Arial, Helvetica, sans-serif; -webkit-font-smoothing:antialiased; }
a { color:inherit; text-underline-offset:.2em; }
a, button, input { -webkit-tap-highlight-color:transparent; }
a:focus-visible, button:focus-visible, input:focus-visible {
  outline:3px solid var(--red); outline-offset:5px; }
button, input { font:inherit; }
button, .button { min-height:48px; }
button { cursor:pointer; }
.skip { position:absolute; top:12px; left:16px; z-index:10; padding:12px 18px;
  background:var(--ink); color:var(--paper); transform:translateY(-160%); }
.skip:focus { transform:translateY(0); }
.shell { width:min(1184px, calc(100% - 88px)); margin-inline:auto; }
.topbar { display:flex; align-items:center; justify-content:space-between; gap:24px;
  min-height:104px; border-bottom:1px solid var(--line); }
.wordmark { display:inline-flex; align-items:center; gap:12px; font-size:27px;
  font-weight:800; letter-spacing:-1.5px; text-decoration:none; }
.wordmark::before { content:""; width:13px; height:13px; border-radius:50%;
  background:var(--red); margin-inline:2px; }
.nav-link { font-size:14px; font-weight:700; }
.header-actions { display:flex; flex-wrap:wrap; align-items:center; gap:20px; }
.session { display:inline-flex; align-items:center; gap:8px; font-size:13px; color:var(--muted); }
.session::before { content:""; width:6px; height:6px; background:var(--red); border-radius:50%; }
.text-button { border:0; border-bottom:1px solid currentColor; background:transparent;
  padding:4px 0; min-height:36px; color:var(--ink); font-size:14px; font-weight:700; }
.eyebrow { margin:0 0 24px; font-size:11px; font-weight:700; letter-spacing:.18em; text-transform:uppercase; }
h1, h2, h3, p { overflow-wrap:break-word; }
h1 { margin:0; font-size:clamp(48px, 7.2vw, 96px); font-weight:800; line-height:.98;
  letter-spacing:-.068em; max-width:850px; }
h2 { margin:0 0 16px; font-size:27px; line-height:1.12; letter-spacing:-.045em; }
p { margin:0; }
.intro { padding:64px 0 48px; }
.policy-intro .policy-date { margin-top:24px; line-height:1.5; }
.lead { max-width:550px; margin-top:26px; font-size:18px; line-height:1.6; color:var(--muted); }
.notice { margin:24px 0 0; padding:18px 20px; border:1px solid #cd989d;
  background:#f7e9e9; font-size:15px; line-height:1.5; overflow-wrap:anywhere; }
.button { display:inline-flex; justify-content:center; align-items:center; gap:12px;
  padding:13px 21px; border:1px solid var(--ink); border-radius:0; font-size:14px;
  font-weight:700; line-height:1.4; text-decoration:none; background:var(--ink); color:var(--paper); }
.button:hover { background:#373737; }
.button.light { background:transparent; color:var(--ink); }
.button.light:hover { background:var(--soft); }
.button.accent { background:var(--red); color:#fff; border-color:var(--red); }
.button.accent:hover { background:#98242d; border-color:#98242d; }
.button.danger { background:var(--danger); border-color:var(--danger); color:#fff; }
.button.danger:hover { background:#6b3028; }
.button-row { display:flex; flex-wrap:wrap; align-items:center; gap:18px; margin-top:30px; }
.quiet-link { font-size:14px; font-weight:700; }
.controls { display:grid; grid-template-columns:1fr 1fr; border-top:1px solid var(--ink); }
.control { display:flex; flex-direction:column; align-items:flex-start; padding:34px 0 38px; }
.control + .control { padding-left:38px; margin-left:38px; border-left:1px solid var(--line); }
.control .body { max-width:435px; font-size:15px; line-height:1.65; color:var(--muted); }
.control form { margin-top:25px; }
.small-note { max-width:440px; font-size:12px; line-height:1.6; color:var(--muted); margin-top:16px; }
.delete-section { display:grid; grid-template-columns:1fr 1fr; gap:64px; padding:35px 0 44px;
  border-top:1px solid var(--line); border-bottom:1px solid var(--line); }
.delete-section h2 { font-size:23px; }
.delete-section .body { color:var(--muted); font-size:15px; line-height:1.65; }
.delete-form { align-self:start; }
.delete-form label { display:block; font-size:13px; line-height:1.5; margin-bottom:10px; }
.delete-input-row { display:flex; gap:10px; align-items:stretch; }
input[type=text] { display:block; width:100%; min-width:0; max-width:250px;
  border:1px solid #898989; border-radius:0; padding:13px 14px; background:#fff;
  color:var(--ink); min-height:48px; letter-spacing:.12em; }
.delete-form .button { flex-shrink:0; }
.login-panel { display:grid; grid-template-columns:1.25fr 1fr; gap:60px; padding:36px;
  margin-bottom:60px; background:var(--ink); color:var(--paper); }
.login-panel .eyebrow { color:#f26a75; }
.login-panel p { max-width:450px; font-size:16px; line-height:1.65; color:#d0d0d0; }
.login-panel .button { margin-top:26px; }
.login-list { margin:0; padding-left:20px; align-self:center; color:#d0d0d0; font-size:14px; line-height:1.7; }
.login-list li + li { margin-top:12px; }
.footer { display:flex; justify-content:space-between; flex-wrap:wrap; gap:18px;
  padding:26px 0 34px; font-size:12px; line-height:1.6; color:var(--muted); }
.landing-hero { display:grid; grid-template-columns:49% 51%; min-height:590px;
  margin:32px 0 64px; background:#111; color:#fff; overflow:hidden; }
.hero-copy { display:flex; flex-direction:column; justify-content:center; align-items:start;
  padding:64px 28px 64px clamp(32px,5vw,72px); position:relative; z-index:1; }
.landing-hero .eyebrow { color:#ef6974; }
.landing-hero h1 { max-width:600px; font-size:clamp(58px,5.5vw,92px); line-height:.98; letter-spacing:-.075em; }
.landing-hero h1 em { color:#ed5a65; font-style:normal; }
.landing-hero .lead { color:#d3d3d3; font-size:17px; line-height:1.6; max-width:480px; }
.landing-hero .button { background:#fff; color:#111; border-color:#fff; }
.landing-hero .button:hover { background:#e5e5e5; }
.landing-hero .quiet-link { color:#fff; }
.hero-art { position:relative; min-height:590px; overflow:hidden; background:#202020; }
.hero-art img { width:100%; height:100%; position:absolute; inset:0; object-fit:cover;
  object-position:center 35%; filter:grayscale(1) contrast(1.16); }
.hero-art::after { content:""; position:absolute; inset:0;
  background:linear-gradient(90deg,#111 0%,rgba(17,17,17,.32) 17%,transparent 45%); pointer-events:none; }
.hero-art::before { content:""; position:absolute; right:5%; bottom:8%; width:54px; height:54px;
  background:var(--red); border-radius:50%; z-index:1; }
.art-label { position:absolute; z-index:2; right:26px; bottom:24px; padding:7px 9px;
  background:#111; color:#fff; font-size:10px; letter-spacing:.16em; text-transform:uppercase; }
.section-intro { display:grid; grid-template-columns:1fr 1fr; gap:50px; padding:0 0 32px; }
.section-intro h2 { font-size:clamp(34px,4.3vw,60px); max-width:580px; line-height:1; }
.section-intro p:last-child { align-self:end; max-width:460px; color:var(--muted); font-size:16px; line-height:1.65; }
.principles { display:grid; grid-template-columns:repeat(3, 1fr); gap:38px;
  border-top:1px solid var(--ink); padding:34px 0 42px; }
.principle h2 { font-size:23px; }
.principle p { font-size:14px; line-height:1.7; color:var(--muted); }
.boundary-note { display:flex; justify-content:space-between; align-items:start; gap:32px;
  padding:25px 0; border-top:1px solid var(--line); border-bottom:1px solid var(--line); }
.boundary-note p { max-width:740px; font-size:14px; line-height:1.7; color:var(--muted); }
.boundary-note strong { color:var(--ink); }
@media (max-width:850px) {
  .shell { width:calc(100% - 48px); }
  .landing-hero { min-height:520px; }
  .hero-art { min-height:520px; }
  .delete-section { gap:32px; }
  .delete-input-row { flex-wrap:wrap; }
  .delete-input-row input { max-width:none; }
}
@media (max-width:640px) {
  .shell { width:calc(100% - 36px); }
  .topbar { min-height:86px; gap:16px; }
  .wordmark { font-size:25px; }
  .header-actions { gap:13px; }
  .session { font-size:12px; }
  .intro { padding:42px 0 35px; }
  h1 { font-size:56px; }
  .lead { margin-top:22px; font-size:16px; }
  .controls, .delete-section, .login-panel, .landing-hero, .principles, .section-intro { grid-template-columns:1fr; }
  .control { padding:28px 0; }
  .control + .control { margin:0; padding:28px 0; border-left:0; border-top:1px solid var(--line); }
  .delete-section { gap:25px; padding:29px 0; }
  .delete-input-row { display:grid; grid-template-columns:1fr; }
  .delete-input-row input { max-width:none; }
  .login-panel { gap:30px; padding:27px 24px; margin-bottom:24px; }
  .landing-hero { margin:18px 0 44px; }
  .hero-copy { padding:44px 28px 40px; }
  .landing-hero h1 { font-size:clamp(54px,14vw,76px); }
  .hero-art { min-height:400px; }
  .hero-art::after { background:linear-gradient(0deg,transparent 75%,#111 100%); }
  .section-intro { gap:12px; }
  .principles { gap:28px; padding:29px 0; }
  .boundary-note { display:block; }
  .boundary-note .quiet-link { display:inline-block; margin-top:18px; }
  .footer { padding-top:24px; }
}
@media (prefers-contrast: more) {
  :root { --muted:#333; --line:#777; }
  .notice { border-color:var(--ink); }
}
"""


def _page(*, title: str, header_actions: str, main: str, footer: str,
          referrer_policy: str = "no-referrer") -> str:
    """Compose only trusted markup; caller-supplied values are escaped beforehand."""
    if referrer_policy not in {"no-referrer", "strict-origin"}:
        raise ValueError("Unsupported page referrer policy")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="{referrer_policy}">
  <title>{escape(title)}</title>
  <style>{_CSS}</style>
</head>
<body>
  <a class="skip" href="#main">Skip to content</a>
  <div class="shell">
    <header class="topbar">
      <a class="wordmark" href="/" aria-label="Idemind home">Idemind</a>
      {header_actions}
    </header>
    <main id="main">{main}</main>
    <footer class="footer">{footer}</footer>
  </div>
</body>
</html>"""


def _csrf_input(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{escape(token, quote=True)}">'


def render_account_page(*, signed_in: bool, csrf_token: str | None,
                        status_message: str | None = None,
                        referrer_policy: str = "strict-origin", access_state: dict | None = None, policies_available: bool = False) -> str:
    """Render account controls; signed-in forms require a nonempty server CSRF token."""
    if signed_in and (not isinstance(csrf_token, str) or not csrf_token.strip()):
        raise ValueError("Signed-in account controls require a server CSRF token")
    access_state = access_state if access_state is not None else {"status": "active", "revision": 0}
    if (not isinstance(access_state, dict) or access_state.get("status") not in {"active", "paused", "deleted"}
            or type(access_state.get("revision")) is not int or access_state["revision"] < 0):
        raise ValueError("Invalid account access state")
    notice = (f'<div class="notice" role="status" aria-live="polite">{escape(status_message)}</div>'
              if status_message else "")
    from .folio import css,intro as banner
    intro=css()+banner(signed_in,access_state["status"],notice)
    if not signed_in:
        return _page(
            title="Your account — Idemind",
            referrer_policy=referrer_policy,
            header_actions='<a class="nav-link" href="/">Get started</a>',
            main=intro + """
      <section class="welcome" aria-label="Account settings"><article><h2>Keep a copy</h2><p>Download your saved briefs, notes and project history.</p></article>
      <article><h2>Control access</h2><p>Pause or resume access across your connected apps.</p></article></section>
      <section><a href="/#start">Set up ChatGPT or Codex ↗</a></section>""",
            footer='<p>Idemind Memory &amp; Studio</p><a href="/">Back to Idemind</a>' + ('<a href="/privacy">Privacy</a><a href="/terms">Terms</a>' if policies_available else ''),
        )

    token = _csrf_input(csrf_token)
    if access_state["status"] == "paused":
        access_control = f"""
          <h2 id="disconnect-title">Access paused</h2>
          <p class="body">Your records remain. Signing in does not resume access automatically.</p>
          <form method="post" action="/account/resume">
            {token}<input type="hidden" name="access_revision" value="{access_state['revision']}">
            <button class="button light" type="submit">Resume access</button>
          </form>
          <p class="small-note">Resuming allows existing authorized connections to continue. It does not require each device to sign in again.</p>"""
    elif access_state["status"] == "deleted":
        access_control = """
          <h2 id="disconnect-title">Access closed</h2>
          <p class="body">This account was marked for deletion. Signing in cannot reopen its MCP access, and Resume access is unavailable.</p>"""
    else:
        access_control = f"""
          <h2 id="disconnect-title">Connected apps</h2>
          <p class="body">Stop this account's MCP connections until you explicitly resume them here. Your saved records remain.</p>
          <form method="post" action="/account/disconnect">
            {token}<button class="button light" type="submit">Pause access</button>
          </form>"""
    return _page(
        title="Your account — Idemind",
        referrer_policy=referrer_policy,
        header_actions=f"""<div class="header-actions">
        <a class="nav-link" href="/account/activity">Design activity ↗</a>
        <span class="session">Signed in</span>
        <form method="post" action="/account/logout">
          {token}<button class="text-button" type="submit">Sign out</button>
        </form>
      </div>""",
        main=intro + f"""
      <section class="controls" aria-label="Data and access controls">
        <article class="control" aria-labelledby="export-title">
          <p class="eyebrow">Keep a copy</p>
          <h2 id="export-title">Export your data</h2>
          <p class="body">Download the records stored for this Idemind account, including saved preferences, project sources and revision history.</p>
          <form method="post" action="/account/export">
            {token}<button class="button" type="submit">Download data <span aria-hidden="true">↘</span></button>
          </form>
          <p class="small-note">The export contains account records. Original local design files are managed separately.</p>
        </article>
        <article class="control" aria-labelledby="disconnect-title">
          <p class="eyebrow">Manage access</p>
          {access_control}
          <p class="small-note">Pausing does not revoke provider authorization. To remove that authorization too, revoke access with your sign-in provider.</p>
        </article>
      </section>
      <details class="critical"><summary>Delete account data</summary><section class="delete-section" aria-labelledby="delete-title">
        <div>
          <p class="eyebrow">Remove stored records</p>
          <h2 id="delete-title">Delete your Idemind data.</h2>
          <p class="body" id="delete-scope">This removes the product memory and records stored for this account. Your original local files, sign-in provider account and any external backups are separate from this action.</p>
          <p class="small-note">MCP access stays closed after deletion. A minimal access-control record is retained to prevent automatic reconnection; this account cannot resume MCP access.</p>
        </div>
        <form class="delete-form" method="post" action="/account/delete">
          {token}
          <label for="delete-confirmation">Type <strong>DELETE</strong> to confirm</label>
          <div class="delete-input-row">
            <input id="delete-confirmation" name="confirmation" type="text" required pattern="DELETE"
                   autocomplete="off" spellcheck="false" aria-describedby="delete-help delete-scope">
            <button class="button danger" type="submit">Delete my data</button>
          </div>
          <p class="small-note" id="delete-help">Enter the exact word in uppercase. Export first if you want to keep a copy.</p>
        </form>
      </section></details>""",
        footer='<p>Sign out ends only this browser session.</p><a href="/">Back to Idemind</a>' + ('<a href="/privacy">Privacy</a><a href="/terms">Terms</a>' if policies_available else ''),
    )


def render_landing_page(*, policies_available: bool = False) -> str:
    """Render the host-neutral service introduction with a bundled brand study."""
    return _page(
        title="Idemind — Personal design memory",
        header_actions='<a class="nav-link" href="/account">Your account <span aria-hidden="true">↗</span></a>',
        main="""
      <section class="landing-hero" aria-labelledby="landing-title">
        <div class="hero-copy">
          <p class="eyebrow">Idemind / Personal design memory</p>
          <h1 id="landing-title">Your work.<br>Your <em>memory.</em></h1>
          <p class="lead">Keep your preferences, client context and revision decisions close. Bring the right details into your next design in your supported creative workflow.</p>
          <div class="button-row">
            <a class="button" href="#get-started">Start with one brief</a>
            <a class="button" href="/account">Manage your account <span aria-hidden="true">↗</span></a>
            <a class="quiet-link" href="#how-it-works">How it works</a>
          </div>
        </div>
        <div class="hero-art">
          <img src="/assets/idemind-typographic-head.webp" alt="Idemind visual exploration: a sculptural head framing oversized poster typography." width="900" height="1125" fetchpriority="high">
          <span class="art-label">Visual exploration / 02</span>
        </div>
      </section>
      <section id="get-started" class="principles" aria-label="Start your first project">
        <article class="principle">
          <p class="eyebrow">01 / Connect</p><h2>Connect your account.</h2>
          <p>Enable your Idemind plugin in ChatGPT or Codex and use the host's Connect action. Sign in through the provider page; never paste a token into a conversation. If Idemind is unavailable in your host, check with <a href="/support">support</a>; this website does not install the plugin.</p>
        </article>
        <article class="principle">
          <p class="eyebrow">02 / One brief</p><h2>Start small.</h2>
          <p>Say: “Start a project for Sample Studio using this brief.” Supply one chosen brief and a project name. An archive is optional. Idemind keeps the brief, artwork references and version-bound feedback together; your existing creative tools make the artwork.</p>
        </article>
        <article class="principle">
          <p class="eyebrow">03 / Continue</p><h2>Pick up the thread.</h2>
          <p>Say: “Continue my Sample Studio project.” Check the saved project, selected brief and artwork version before editing. Similar brand names require a choice. A revised brief does not replace your current brief until you explicitly select it.</p>
        </article>
      </section>
      <section class="boundary-note" aria-label="Connection permissions">
        <p><strong>Your connection permissions.</strong> Read access retrieves your saved records. Write access stores chosen briefs, versions and feedback. Memory approval permits reviewing or forgetting preferences and deleting selected sources. Saving a source does not approve a reusable preference. You can pause access, export or delete your records from <a href="/account">your account</a>. Reconnect in the host if a required permission is missing.</p>
      </section>
      <section class="section-intro" aria-label="The everyday workflow">
        <div>
          <p class="eyebrow">Built around your work</p>
          <h2>Design in the conversation you already use.</h2>
        </div>
        <p>Bring a brief, continue a project, work through a revision. Your chosen sources and saved preferences are there to help you pick up the thread in your supported host.</p>
      </section>
      <section id="how-it-works" class="principles" aria-label="How Idemind works">
        <article class="principle">
          <p class="eyebrow">01 / Personal memory</p>
          <h2>Remember what is yours.</h2>
          <p>Choose the visual preferences and working principles you want to carry forward. You decide what to remember and when it applies.</p>
        </article>
        <article class="principle">
          <p class="eyebrow">02 / Project context</p>
          <h2>Give each client their space.</h2>
          <p>Keep brand guidelines, project details and feedback with the right work. Your current brief comes first.</p>
        </article>
        <article class="principle">
          <p class="eyebrow">03 / Clear provenance</p>
          <h2>See where a choice came from.</h2>
          <p>Return to a source, revisit a revision or stop using a preference. The decisions you keep remain open to inspection and change.</p>
        </article>
      </section>
      <section class="boundary-note" aria-label="Source selection and availability">
        <p><strong>You choose what enters memory.</strong> Start with a selected design note, brief, guideline or revision excerpt. Review what you keep, export your records or delete them from your account.</p>
        <a class="quiet-link" href="/account">Data controls ↗</a>
      </section>""",
        footer='<p>Idemind · Personal design memory</p><a href="/support">Support</a><a href="/account">Your account</a>' + ('<a href="/privacy">Privacy</a><a href="/terms">Terms</a>' if policies_available else ''),
    )


def render_support_page(*, policies_available: bool = False) -> str:
    """Public contact page for account, access and product support."""
    return _page(
        title="Support — Idemind",
        header_actions='<a class="nav-link" href="/account">Your account <span aria-hidden="true">↗</span></a>',
        main="""
      <section class="intro" aria-labelledby="support-title">
        <p class="eyebrow">Idemind / Support</p>
        <h1 id="support-title">How can we help?</h1>
        <p class="lead">For help with your account, access, or saved design memory, contact the operator of this installation.</p>
      </section>
      <section class="boundary-note" aria-label="Account controls">
        <p>You can download your Idemind records, pause access, or request deletion from your account page. Include only the details needed to explain a support issue; do not email passwords or sign-in codes.</p>
        <a class="quiet-link" href="/account">Account controls ↗</a>
      </section>""",
        footer='<p>Idemind · Personal design memory</p><a href="/">Home</a>' + ('<a href="/privacy">Privacy</a><a href="/terms">Terms</a>' if policies_available else ''),
    )
