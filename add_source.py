#!/usr/bin/env python3
"""Check a candidate source before adding it. Finds the feed if there is one; otherwise tests whether the page is
stable enough to watch. Nothing is changed unless you pass --write.

    python add_source.py https://example.com/changelog
    python add_source.py https://example.com/changelog --id example --platform example --write

After --write: ./build.sh, then `cd infra && npx cdk deploy -c alertEmail=<address>` (needs a fresh `aws login`).
"""
import argparse
import json
import re
import sys
import time
import urllib.request
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import poller

ROOT = Path(__file__).parent
HEADERS = {"User-Agent": poller.UA}


def fetch(url, timeout=30):
    r = urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout)
    return r.read().decode("utf-8", "replace")


def looks_like_feed(text):
    return bool(re.match(r"\s*(<\?xml[^>]*>\s*)?(<!--.*?-->\s*)?<(rss|feed|rdf:RDF)\b", text, re.S | re.I))


def discover_feeds(html, base):
    """RSS/Atom autodiscovery: <link rel="alternate" type="application/rss+xml" href="...">"""
    found = []
    for tag in re.findall(r"<link\b[^>]*>", html, re.I):
        if re.search(r'rel=["\']?alternate', tag, re.I) and re.search(r'type=["\']?application/(rss|atom)\+xml', tag, re.I):
            m = re.search(r'href=["\']([^"\']+)', tag, re.I)
            if m:
                found.append(urljoin(base, unescape(m.group(1))))
    return rank_feeds(list(dict.fromkeys(found)), base)


def rank_feeds(feeds, page_url):
    """A page often advertises several feeds (site-wide blog, comments, this section). Prefer the one whose path sits
    under the page you asked about (/changelog/ -> /changelog/feed.xml), then one sharing its last path segment."""
    page_path = urlparse(page_url).path.rstrip("/")
    last = page_path.rsplit("/", 1)[-1]

    def score(f):
        path = urlparse(f).path
        if page_path and path.startswith(page_path + "/"):
            return 2
        return 1 if last and last in path else 0
    return sorted(feeds, key=score, reverse=True)  # sorted() is stable: ties keep the page's own order


def check_feed(url, probe):
    entries = poller.parse(fetch(url).encode(), probe)
    ids = [e["id"] for e in entries]
    print(f"  parses OK: {len(entries)} entries, {len(set(ids))} unique ids" + ("  <-- DUPLICATE IDS" if len(set(ids)) != len(ids) else ""))
    for e in entries[:3]:
        print(f"    {e['published'][:10]}  {e['title'][:80]}")
    return len(entries) > 0 and len(set(ids)) == len(ids)


def check_page(url):
    a = poller.extract_text(fetch(url, 45))
    time.sleep(4)
    b = poller.extract_text(fetch(url, 45))
    chars = sum(map(len, a))
    stable = a == b
    print(f"  extracted {chars} characters, {len(a)} lines; identical across two fetches 4 s apart: {stable}")
    if not stable:
        diff = sorted(set(a) ^ set(b))[:3]
        print("  differing lines:", [d[:60] for d in diff])
    if chars < poller.MIN_PAGE_CHARS:
        print(f"  TOO LITTLE TEXT (< {poller.MIN_PAGE_CHARS}): probably rendered by JavaScript, so it cannot be watched this way")
    return stable and chars >= poller.MIN_PAGE_CHARS


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--id")
    ap.add_argument("--name")
    ap.add_argument("--platform")
    ap.add_argument("--category", default="other")
    ap.add_argument("--tag", action="append", default=[], help="force a tag on every item from this source, e.g. policy")
    ap.add_argument("--write", action="store_true", help="append to sources.json (otherwise only report)")
    args = ap.parse_args()

    sources = json.loads((ROOT / "sources.json").read_text())
    existing = {s["url"] for s in sources} | {s["id"] for s in sources}
    host = urlparse(args.url).netloc.replace("www.", "")
    sid = args.id or re.sub(r"[^a-z0-9]+", "-", (host + urlparse(args.url).path).lower()).strip("-")
    probe = {"id": sid, "platform": args.platform or "unknown", "site": args.url}

    try:
        body = fetch(args.url)
    except Exception as e:
        sys.exit(f"Could not fetch {args.url}: {type(e).__name__}: {e}")

    entry, kind = None, None
    if looks_like_feed(body):
        print(f"{args.url} is itself a feed:")
        if check_feed(args.url, probe):
            entry, kind = {"url": args.url}, "feed"
    else:
        feeds = discover_feeds(body, args.url)
        if feeds:
            print(f"Feeds advertised by that page (best match first): {feeds}")
            if len(feeds) > 1:
                print("  NOTE: several feeds are advertised. Check that the first one is really what you want to track.")
            for f in feeds:
                print(f"Testing {f}")
                try:
                    if check_feed(f, probe):
                        entry, kind = {"url": f}, "feed"
                        break
                except Exception as e:
                    print(f"  failed: {type(e).__name__}: {e}")
        if not entry:
            print("No usable feed. Testing the page itself:")
            if check_page(args.url):
                entry, kind = {"url": args.url, "kind": "page", "min_interval_hours": 6}, "page"

    if not entry:
        sys.exit("\nRESULT: not suitable. No parseable feed, and the page is unstable or has no static text.")
    if entry["url"] in existing or sid in existing:
        sys.exit(f"\nRESULT: looks fine, but a source with that url or id ({sid}) already exists in sources.json.")

    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    entry.update({"id": sid, "name": args.name or (unescape(title.group(1)).strip()[:60] if title else sid),
                  "platform": args.platform or "UNSET", "category": args.category, "site": args.url})
    if args.tag or kind == "page":
        entry["tags"] = args.tag or ["policy"]
    print(f"\nRESULT: suitable as a {kind} source. Proposed entry:\n{json.dumps(entry, indent=2)}")
    if not args.write:
        print("\nNothing written. Re-run with --write (and --platform) to add it.")
    elif entry["platform"] == "UNSET":
        sys.exit("\n--write needs --platform (the short name agents will filter by, e.g. stripe).")
    else:
        sources.append(entry)
        (ROOT / "sources.json").write_text(json.dumps(sources, indent=2) + "\n")
        print("\nAdded to sources.json. Next: ./build.sh && (cd infra && npx cdk deploy -c alertEmail=<address>)")


if __name__ == "__main__":
    main()
