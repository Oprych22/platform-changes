# platform-changes-mcp

An MCP server that tells an AI agent what changed this week on the platforms an app depends on: Apple and Android developer
news, Google Play and App Store policy pages, GitHub, Vercel, Cloudflare, Expo, Supabase and Firebase. Every answer links back
to the vendor's own page.

**Live at [changes.bromputers.co.uk](https://changes.bromputers.co.uk)**, where the page shows the latest changes. To use the live server
from Claude Code, with no key or sign-up:

```sh
claude mcp add --transport http platform-changes https://changes.bromputers.co.uk/mcp
```

Then ask "what changed on Apple's platforms this week?". Or call it from any terminal:

```sh
curl -s https://changes.bromputers.co.uk/mcp -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"recent_changes","arguments":{"platform":"apple","days":14,"limit":2}}}'
```

It runs on AWS and is listed in the official MCP registry as `io.github.Oprych22/platform-changes`.

## What an answer looks like

A real call through the official MCP client, against a database filled by a local poll on 2026-12-20:

```
recent_changes(platform="apple", days=7, limit=2)
```

```json
{
  "id": "apple-developer-news:https://developer.apple.com/news/get-ready-with-latest-beta-27-4",
  "platform": "apple",
  "source": "apple-developer-news",
  "title": "Get ready with the latest beta releases",
  "published": "2026-12-15T18:00:13+00:00",
  "tags": [],
  "source_url": "https://developer.apple.com/news/get-ready-with-latest-beta-27-4",
  "first_seen": "2026-12-20T20:30:24+00:00",
  "source_kind": "feed",
  "score": 1,
  "importance": "low",
  "importance_basis": "heuristic",
  "summary": "The beta versions of iOS 27.4, iPadOS 27.4, macOS 27.4, tvOS 27.4, visionOS 27.4, and watchOS 27.4 are now available."
}
```

(The first of the two results is left out here.) `importance_basis` says where the rating came from: `"heuristic"` is a keyword
score, `"model"` means Claude Haiku rated it and an `importance_reason` comes with it. Neither is checked by a person.

## Tools

| Tool | What it returns |
|---|---|
| `list_sources()` | each source, when it was last polled, how it went, how many items it holds |
| `recent_changes(platform, tag, days, limit, min_importance, by)` | newest first; `by="updated"` finds old posts the vendor edited |
| `weekly_digest(platforms, days, per_platform)` | the week's items grouped by platform, most important first |
| `search_changes(query, limit)` | plain text search over titles and summaries |
| `get_change(change_id)` | one full record |

## How it works

```mermaid
flowchart LR
  F[Vendor feeds and policy pages] -->|hourly| P[Poller]
  P -->|ratings| B[Claude Haiku on Bedrock]
  P --> D[(SQLite: changes.db)]
  D --> S[MCP server]
  S --> A[AI agents]
  C[Canary, every 15 min] -->|ping, list tools| S
```

- **Collecting** (`poller.py`): RSS and Atom feeds are fetched with ETags, parsed with `defusedxml`, and limited to 25 MB. An
  entry seen twice is stored once; an edited entry gets a new revision and loses its model rating. Six policy pages have no feed,
  so their visible text is compared with the last copy, and a change of 30 characters or more becomes an item listing what was
  added and removed.
- **Rating** (`classifier.py`): up to 40 new items an hour go to Claude Haiku 4.5. If that fails, it is tried again next hour; after two answers without a rating it keeps its keyword score.
- **Answering**: `server.py` is the MCP SDK server, for stdio and local HTTP. On AWS, `lambda_handler.py` answers the same JSON-RPC
  without the SDK, so a cold start stays small. A test checks that both list the same tools with the same input schemas.
- **Hosting** (`infra/`, CDK): an hourly EventBridge rule runs the poller Lambda, which writes the database to a private S3
  bucket. A Lambda behind CloudFront answers at `/mcp` and logs every tool call. Reserved concurrency of 10 caps cost and abuse.
  `site/` is a small landing page built from a real snapshot, with no outside requests.

## How it is watched

CloudWatch alarms email me when the poller crashes or stops, when several feeds fail, when one source has failed six polls in a row
(about six hours), when the model ratings keep failing, and when the server errors or hits its concurrency cap. A source that answers
200 with an empty or broken feed counts as failing, so a vendor changing its feed format shows up. Quiet sources do not: some go weeks
without a post.

A canary Lambda calls the public address every 15 minutes, both through CloudFront and directly, and checks that the tools are
listed and the database is under three hours old. That covers the one failure the other alarms cannot see: the server being
unreachable from outside.

## Run it locally

Needs Python 3.13 or later (CI uses 3.13; also tested on 3.14).

```sh
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python poller.py                         # fetches every source into data/changes.db; run it again to update
.venv/bin/python server.py                         # MCP over stdio
.venv/bin/python server.py --http --port 18431     # streamable HTTP at http://127.0.0.1:18431/mcp
```

Local runs do not call the model unless you set `RATE_LIMIT` and have Bedrock credentials, so every item uses the keyword score.

To use it from Claude Code over stdio:

```sh
claude mcp add platform-changes -- /path/to/.venv/bin/python /path/to/server.py
```

Tests (no network, no AWS; samples and a temporary database):

```sh
.venv/bin/python -m pytest -q
```

To deploy your own copy (this creates real AWS resources that cost money):

```sh
./build.sh                                          # packages the functions for arm64 into build/
cd infra && npm ci
cp cdk.context.example.json cdk.context.json        # then fill in your account, domain, certificate and alert email
npx cdk bootstrap                                   # once per account and Region
npx cdk deploy
```

The certificate must be an ACM certificate in `us-east-1` for your domain, because CloudFront only uses certificates from there.

## Limits

- Tags are keyword matches. The model rates importance only, and nobody checks either.
- Pages that need JavaScript to render cannot be watched. A policy page item's `published` is when the change was noticed, not when
  the vendor made it.
- A feed that keeps only its newest N entries can drop some if more than N appear between two hourly polls.
- Android's feed gives a date without a time, so a late Android post can drop out of `days=1` a couple of hours early.
- No authentication and no per-caller rate limit: only the overall concurrency cap.
- The data is only as fresh as the last hourly poll. Each warm Lambda keeps a copy of the SQLite file and asks S3 whether it has
  changed before it answers.

## How AI was used

Built with Claude Code, which wrote nearly all of the code, the tests and the infrastructure. I chose what to build, the sources
and the alarms. The history was private, so this repository starts from a clean copy.

## Licence

MIT, see `LICENSE`. The fonts in `site/fonts/` are under the SIL Open Font License; their licences are next to them.
