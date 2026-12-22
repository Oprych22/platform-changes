#!/usr/bin/env python3
"""Render site/index.html (and an initial site/digest.json) from a REAL snapshot of the feed database.

    ../.venv/bin/python build.py

index.html contains the snapshot so it works without JavaScript and is fully readable by crawlers. In production the
hourly poller overwrites digest.json and app.js swaps the list for it. The page never calls the MCP endpoint.
"""
import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
import digest  # noqa: E402
import store  # noqa: E402

ENDPOINT = "https://changes.bromputers.co.uk/mcp"
REGISTRY_NAME = "io.github.Oprych22/platform-changes"
REGISTRY_URL = f"https://registry.modelcontextprotocol.io/v0.1/servers?search={REGISTRY_NAME}"
COMMAND = f"claude mcp add --transport http platform-changes {ENDPOINT}"


def li(i):
    d = datetime.fromisoformat(i["published"]).strftime("%d %b %Y")
    return (f'<li><span class="meta">{html.escape(i["platform"])} &middot; {d}</span>'
            f'<span class="t"><a href="{html.escape(i["url"], quote=True)}" rel="noopener">{html.escape(i["title"])}</a></span>'
            f'<span class="chip" data-i="{i["importance"]}">{i["importance"]}</span></li>')


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>platform-changes: a live, sourced changes feed for AI agents (MCP)</title>
<meta name="description" content="Free remote MCP server: what changed on Apple, Android, Google Play, GitHub, Vercel, Cloudflare, Expo, Supabase and Firebase, with source links. So your agent stops answering from stale training data.">
<meta property="og:title" content="platform-changes: your agent's training ended. The platforms didn't.">
<meta property="og:description" content="A live, sourced feed of platform changes for AI agents, served over MCP.">
<meta name="color-scheme" content="dark">
<link rel="stylesheet" href="style.css">
<link rel="preload" href="fonts/archivo-black-latin-400-normal.woff2" as="font" type="font/woff2" crossorigin>
<script src="app.js" defer></script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<div class="wrap">
<header class="top">
  <span class="mark">platform-changes</span>
  <span class="label live">live &middot; polled hourly</span>
</header>

<main id="main">
<div class="hero">
  <p class="label">An MCP server for AI agents</p>
  <h1>Your agent&rsquo;s training ended. The platforms <em>didn&rsquo;t.</em></h1>
  <p class="lede">A live, sourced feed of changes to Apple, Android, Google Play, GitHub, Vercel, Cloudflare, Expo, Supabase and Firebase, including the store policy pages.
    <span>Ask it before your agent answers from memory about what a platform does today.</span></p>

  <div class="connect">
    <div class="bar"><span class="label">Connect &middot; Claude Code</span><button class="copy" type="button" id="copy">Copy</button></div>
<pre id="cmd"><span class="prompt">$ </span>__COMMAND__</pre>
  </div>
  <p class="note">Free, no key. Tested in Claude Code. Other MCP clients: point them at the URL above (untested there). It is early, so tell me what is missing.</p>
</div>

<section aria-labelledby="tl">
  <p class="label" id="snaplabel">Real data, snapshot taken __SNAP__ UTC</p>
  <h2 id="tl">What changed <em>after</em> the cutoff</h2>
  <p class="sub">These are real items from the live feed, ranked by AI-rated importance, with at most two per platform so a noisy source cannot take over. Every title links to the official source.</p>
  <div class="cutoff label" aria-hidden="true"><span>your agent&rsquo;s training cutoff</span></div>
  <ol class="index">
__ROWS__
  </ol>
  <p class="snap">This list refreshes hourly from a static data file. The page never calls the MCP server.</p>
</section>

<section aria-labelledby="tools">
  <p class="label">Five tools</p>
  <h2 id="tools">Ask it <em>first</em></h2>
  <ol class="tools">
    <li><code>weekly_digest</code><p>Ranked overview, a few items per platform. The best first call.</p></li>
    <li><code>recent_changes</code><p>Newest first, or by last update. Filter by platform, tag (deprecation, breaking, deadline, policy, security, pricing) or minimum importance.</p></li>
    <li><code>search_changes</code><p>Text search over titles and summaries.</p></li>
    <li><code>get_change</code><p>The full stored record for one item, with its source link.</p></li>
    <li><code>list_sources</code><p>Which platforms and official pages are monitored, and when each was last polled.</p></li>
  </ol>
</section>

<section aria-labelledby="skeptic">
  <div class="skeptic">
    <div>
      <p class="label">Read this part</p>
      <h2 id="skeptic">Be <em>sceptical</em></h2>
    </div>
    <ul>
      <li>__FEEDS__ official feeds, plus __PAGES__ policy pages (Google Play and Apple) that have no feed. For those we compare the page with the last version we saw: you get a summary of what was added or removed, dated when we noticed it, not when the vendor changed it.</li>
      <li>If a vendor edits an old post, we flag it as revised. Posts a vendor removes stay in our history.</li>
      <li>Importance is rated by an AI model (Claude Haiku 4.5), with a one-line reason. It can still be wrong. Anything not yet rated falls back to a keyword heuristic, and the API says which one you got. Tags are keyword-based.</li>
      <li>Summaries come from the feeds. Always follow the source link before acting.</li>
      <li>An experiment. Free while I find out whether it is useful. A paid tier only if it earns one.</li>
      <li>No cookies, no analytics, no sign-up. Server-side, each tool call is logged (tool and arguments only, no personal data).</li>
    </ul>
  </div>
</section>
</main>

<footer>
  <span>Registry: <code>__REGISTRY__</code> &middot; <a href="__REGISTRY_URL__" rel="noopener">view the listing</a></span>
  <span>Endpoint: <code>__ENDPOINT__</code></span>
</footer>
</div>
</body>
</html>
"""

if __name__ == "__main__":
    db = store.connect()
    data = digest.build(db)
    db.close()
    out = (PAGE.replace("__COMMAND__", html.escape(COMMAND)).replace("__ENDPOINT__", html.escape(ENDPOINT))
           .replace("__REGISTRY__", REGISTRY_NAME).replace("__REGISTRY_URL__", html.escape(REGISTRY_URL, quote=True))
           .replace("__SNAP__", datetime.now(timezone.utc).strftime("%d %b %Y %H:%M"))
           .replace("__ROWS__", "\n".join("    " + li(i) for i in data["items"])))
    out = (out.replace("__FEEDS__", str(sum(1 for s in store.SOURCES if s.get("kind", "feed") == "feed")))
              .replace("__PAGES__", str(sum(1 for s in store.SOURCES if s.get("kind") == "page"))))
    (HERE / "index.html").write_text(out)
    (HERE / "digest.json").write_text(json.dumps(data))
    print(f"wrote site/index.html and site/digest.json with {len(data['items'])} real items")
