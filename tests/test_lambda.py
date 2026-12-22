import asyncio
import base64
import json

import pytest

import lambda_handler
import server


def post(body, **event):
    body = body if isinstance(body, str) else json.dumps(body)
    r = lambda_handler.handler({"requestContext": {"http": {"method": "POST"}}, "body": body, **event}, None)
    return r["statusCode"], json.loads(r["body"]) if r["body"] else None


def rpc(method, params=None, id_=1):
    return {"jsonrpc": "2.0", "id": id_, "method": method, **({} if params is None else {"params": params})}


@pytest.mark.parametrize("asked, given", [("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-06-18"), (None, "2025-06-18")])
def test_initialize_agrees_on_a_version(asked, given):
    status, answer = post(rpc("initialize", {"protocolVersion": asked, "clientInfo": {"name": "test"}}))
    assert (status, answer["id"], answer["result"]["protocolVersion"]) == (200, 1, given)
    assert answer["result"]["serverInfo"]["name"] == "platform-changes"


def test_lists_the_same_tools_as_the_sdk_server():
    from mcp import Client

    async def from_sdk():
        async with Client(server.mcp) as client:
            return (await client.list_tools()).tools

    def shape(tools):
        return {t["name"]: (t["description"], t["inputSchema"]) for t in tools}

    sdk = shape(t.model_dump(by_alias=True, mode="json") for t in asyncio.run(from_sdk()))
    ours = shape(post(rpc("tools/list"))[1]["result"]["tools"])
    assert ours == sdk
    assert set(ours) == {"list_sources", "recent_changes", "weekly_digest", "search_changes", "get_change"}


def test_calls_a_tool(db):
    status, answer = post(rpc("tools/call", {"name": "get_change", "arguments": {"change_id": "nope"}}))
    assert (status, answer["result"].get("isError", False)) == (200, False)
    assert "unknown change id" in answer["result"]["content"][0]["text"]


@pytest.mark.parametrize("params", [
    {"name": "no_such_tool"}, {}, {"name": "get_change", "arguments": {}}, {"name": ["x"]},
    {"name": "recent_changes", "arguments": {"days": "many"}}, {"name": "recent_changes", "arguments": "all"},
])
def test_bad_tool_call_is_an_error_result_without_a_trace(db, params):
    status, answer = post(rpc("tools/call", params))
    assert status == 200
    assert answer["result"]["isError"] is True
    assert "Traceback" not in json.dumps(answer) and ".py" not in json.dumps(answer)


def test_unknown_method_is_reported():
    assert post(rpc("resources/list"))[1]["error"]["code"] == -32601


def test_notification_gets_no_answer():
    assert post({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)


@pytest.mark.parametrize("body, code", [
    ("not json", -32700), ("", -32700), ("[" * 50_000, -32700),
    ("3", -32600), ("[]", -32600), ("{}", -32600), ('{"id": 1, "method": 5}', -32600),
    (json.dumps(rpc("tools/list", [1])), -32600), (json.dumps(rpc("initialize", "x")), -32600),
])
def test_malformed_request_is_refused(body, code):
    status, answer = post(body)
    assert status in (200, 400)
    assert answer["error"]["code"] == code


def test_odd_client_info_does_not_crash():
    assert post(rpc("initialize", {"clientInfo": "me"}))[1]["result"]["serverInfo"]


def test_batch_answers_each_request_and_skips_notifications():
    status, answer = post([rpc("ping", id_=1), {"jsonrpc": "2.0", "method": "notifications/initialized"}, 7, rpc("ping", id_=2)])
    assert status == 200
    assert [a["id"] for a in answer] == [1, None, 2]


def test_batch_has_a_limit():
    assert len(post([rpc("ping")] * 20)[1]) == 20
    assert post([rpc("ping")] * 21)[1]["error"]["code"] == -32600


def test_biggest_batch_fits_in_a_lambda_answer(db):
    for i in range(50):
        db.execute("INSERT INTO changes(id,source,platform,title,url,published,summary,first_seen) VALUES(?,'s','github',?,?,?,?,?)",
                   (str(i), "\u2014" * 300, "https://example.com/" + "x" * 200, f"2026-12-01T00:00:{i:02}+00:00", "\u2014" * 600, "2026-12-01"))
    db.commit()
    call = rpc("tools/call", {"name": "search_changes", "arguments": {"query": "\u2014", "limit": 50}}, id_="\u2014" * 200)
    r = lambda_handler.handler({"body": json.dumps([call] * 20)}, None)
    assert r["statusCode"] == 200
    assert len(r["body"].encode()) < 6_000_000
    answers = json.loads(r["body"])
    assert "result" in answers[0]
    assert answers[-1]["error"]["code"] == -32000


@pytest.mark.parametrize("id_", ["NaN", "1e999", "true", "[1]", "{}", '"' + "x" * 201 + '"'])
def test_odd_request_id_is_refused(id_):
    status, answer = post('{"jsonrpc": "2.0", "method": "ping", "id": %s}' % id_)
    assert (status, answer["id"], answer["error"]["code"]) == (200, None, -32600)


def test_base64_body_is_decoded():
    body = base64.b64encode(json.dumps(rpc("ping")).encode()).decode()
    assert post(body, isBase64Encoded=True)[1]["result"] == {}


def test_broken_base64_is_refused():
    assert post("a", isBase64Encoded=True)[0] == 400


def test_huge_body_is_refused():
    assert post("x" * 100_001)[0] == 413


def test_only_post_is_allowed():
    r = lambda_handler.handler({"requestContext": {"http": {"method": "GET"}}}, None)
    assert (r["statusCode"], r["headers"]["allow"]) == (405, "POST")
