"""AWS Lambda Function URL entry point: stateless MCP over HTTP (JSON responses, no SSE, no sessions).

Deliberately thin: it implements the few JSON-RPC methods a tools-only MCP server needs and delegates
everything else to server.mcp. The SDK's own ASGI app expects to be started once per process, which does
not fit Lambda's repeated invocations.
"""
import asyncio
import base64
import json
import math
import sys

import server

SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
MAX_BODY = 100_000
MAX_BATCH = 20
MAX_ANSWER = 5_000_000  # bytes; Lambda refuses answers over 6 MB, and answers are far bigger than questions


def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _valid_id(id_):
    if isinstance(id_, str):
        return len(id_) <= 200
    return id_ is None or type(id_) is int or type(id_) is float and math.isfinite(id_)


def _valid(msg):
    return isinstance(msg, dict) and _valid_id(msg.get("id")) and isinstance(msg.get("method"), str) and isinstance(msg.get("params") or {}, dict)


def _rpc_log(method, extra=None):
    print(json.dumps({"event": "rpc", "method": method, **(extra or {})}), file=sys.stderr, flush=True)


async def _dispatch(msg):
    method, id_, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        info = params.get("clientInfo")
        _rpc_log(method, {"client": str(info.get("name", ""))[:60] if isinstance(info, dict) else ""})
        return _result(id_, {
            "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": server.mcp.name, "version": "0.1.0"},
            "instructions": server.INSTRUCTIONS,
        })
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        _rpc_log(method)
        tools = await server.mcp.list_tools()
        return _result(id_, {"tools": [t.model_dump(exclude_none=True, by_alias=True, mode="json") for t in tools]})
    if method == "tools/call":
        try:
            res = await server.mcp.call_tool(params["name"], params.get("arguments") or {})
            return _result(id_, res.model_dump(exclude_none=True, by_alias=True, mode="json"))
        except Exception as e:  # tool failure is a normal result with isError, not a protocol error
            return _result(id_, {"content": [{"type": "text", "text": f"tool error: {type(e).__name__}"}], "isError": True})
    if id_ is None:  # notification (e.g. notifications/initialized): no response
        return None
    return _error(id_, -32601, f"method not found: {method}")


def _http(status, body=None, headers=None):
    return {"statusCode": status, "headers": {"content-type": "application/json", **(headers or {})},
            "body": "" if body is None else json.dumps(body)}


def handler(event, context):
    method = (event.get("requestContext", {}).get("http", {}) or {}).get("method", "POST")
    if method != "POST":
        return _http(405, {"error": "use POST"}, {"allow": "POST"})
    body = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8", "replace")
        if len(body) > MAX_BODY:
            return _http(413, {"error": "request too large"})
        payload = json.loads(body)
    except (ValueError, RecursionError):  # not base64, not JSON, or nested thousands deep
        return _http(400, _error(None, -32700, "parse error"))
    batch = isinstance(payload, list)
    if batch and not 0 < len(payload) <= MAX_BATCH:
        return _http(400, _error(None, -32600, f"a batch holds 1 to {MAX_BATCH} messages"))
    out, size = [], 0
    for m in (payload if batch else [payload]):
        if not _valid(m):
            out.append(_error(m.get("id") if isinstance(m, dict) and _valid_id(m.get("id")) else None, -32600, "invalid request"))
            continue
        r = asyncio.run(_dispatch(m))
        if r is None:
            continue
        size += len(json.dumps(r))
        if size > MAX_ANSWER:
            r = _error(m.get("id"), -32000, "answer too large: send fewer requests at once, or ask for fewer items")
        out.append(r)
    if not out:
        return {"statusCode": 202, "headers": {}, "body": ""}
    return _http(200, out if batch else out[0])
