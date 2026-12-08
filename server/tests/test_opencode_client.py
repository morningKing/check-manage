"""Tests for server/ai/opencode/opencode_client.py — mocked HTTP and SSE.

Contracts assert the real OpenCode 1.2.26 API (see spec §12):
- directory binds via the ?directory= query param (not body cwd)
- prompt body is {parts:[{type:text,text}]}
- there is no per-session MCP registration (handled via per-dir opencode.json)
"""

from unittest.mock import patch, MagicMock
import pytest
import json


def test_create_session_posts_title_and_binds_directory_via_query():
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"id": "ses_42", "directory": "/tmp/ws"}
    fake_resp.raise_for_status = MagicMock()

    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        client = OpenCodeClient("http://127.0.0.1:4096")
        sid = client.create_session(directory="/tmp/ws", title="t")
    assert sid == "ses_42"
    args, kwargs = post.call_args
    assert args[0].endswith("/session")
    # directory must be a query param, NOT in the body (OpenCode ignores body cwd)
    assert kwargs["params"] == {"directory": "/tmp/ws"}
    assert kwargs["json"].get("title") == "t"
    assert "cwd" not in kwargs["json"]


def test_send_prompt_async_sends_parts_array():
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async("ses_42", "hello")
    args, kwargs = post.call_args
    assert args[0].endswith("/session/ses_42/prompt_async")
    assert kwargs["json"] == {"parts": [{"type": "text", "text": "hello"}]}


def test_send_prompt_async_includes_model_when_given():
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async(
            "ses_42", "hi", model="testprovider/test-model-v1")
    _, kwargs = post.call_args
    assert kwargs["json"]["model"] == {"providerID": "testprovider", "modelID": "test-model-v1"}
    assert kwargs["json"]["parts"] == [{"type": "text", "text": "hi"}]


def test_send_prompt_async_includes_variant_when_given():
    """OC 1.19.3 prompt_async 支持顶层 `variant`（模型档位）。"""
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async(
            "ses_42", "hi", model="p/m1", variant="high")
    _, kwargs = post.call_args
    assert kwargs["json"]["variant"] == "high"
    assert kwargs["json"]["model"] == {"providerID": "p", "modelID": "m1"}


def test_send_prompt_async_omits_variant_by_default():
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async("ses_42", "hi")
    _, kwargs = post.call_args
    assert "variant" not in kwargs["json"]


def test_no_register_mcp_method():
    """MCP is wired via per-directory opencode.json, not an API call."""
    from ai.opencode.opencode_client import OpenCodeClient
    assert not hasattr(OpenCodeClient("http://x"), "register_mcp")


def test_delete_session_calls_delete():
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.delete", return_value=fake_resp) as dele:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").delete_session("ses_42")
    args, _ = dele.call_args
    assert args[0].endswith("/session/ses_42")


def test_subscribe_events_scopes_by_directory_and_parses_data_frames():
    # OpenCode emits data:-only frames; the event name is the JSON `type` field.
    raw = [
        b'data: {"type":"message.part.updated","properties":{"part":{"text":"hi"}}}\n',
        b"\n",
        b'data: {"type":"session.idle","properties":{"sessionID":"ses_42"}}\n',
        b"\n",
    ]
    fake_resp = MagicMock()
    fake_resp.iter_lines = MagicMock(return_value=iter(raw))
    fake_resp.raise_for_status = MagicMock()
    fake_resp.__enter__ = lambda self: self
    fake_resp.__exit__ = lambda self, *a: None

    with patch("ai.opencode.opencode_client.requests.get", return_value=fake_resp) as get:
        from ai.opencode.opencode_client import OpenCodeClient
        events = list(OpenCodeClient("http://127.0.0.1:4096").subscribe_events(directory="/ws"))
    # Must scope by ?directory= — a directory-scoped session's message/idle events
    # are delivered only on the per-directory event stream (un-scoped /event yields
    # only global heartbeats once prompts run with a directory).
    args, kwargs = get.call_args
    assert args[0].endswith("/event")
    assert kwargs.get("params") == {"directory": "/ws"}
    assert len(events) == 2
    assert events[0]["event"] == "message.part.updated"
    assert events[0]["data"]["properties"]["part"]["text"] == "hi"
    assert events[1]["event"] == "session.idle"


def test_send_prompt_async_includes_directory_when_given():
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async("ses_42", "hi", directory="/tmp/ws")
    _, kwargs = post.call_args
    assert kwargs["params"] == {"directory": "/tmp/ws"}
    assert kwargs["json"]["parts"] == [{"type": "text", "text": "hi"}]


def test_send_prompt_async_omits_directory_when_empty():
    fake_resp = MagicMock()
    fake_resp.status_code = 204
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async("ses_42", "hi")
    _, kwargs = post.call_args
    assert kwargs.get("params") is None


def test_missing_session_id_rejected_before_http():
    """空/None 的 oc id 必须在客户端边界拦下（不能拼 /session/None/...）。"""
    from ai.opencode.opencode_client import OpenCodeClient, OpenCodeError

    c = OpenCodeClient("http://127.0.0.1:4096")
    with patch("ai.opencode.opencode_client.requests.get") as get, \
         patch("ai.opencode.opencode_client.requests.post") as post, \
         patch("ai.opencode.opencode_client.requests.delete") as delete:
        calls = [
            lambda: c.get_messages(None),
            lambda: c.get_messages(""),
            lambda: c.delete_session(None),
            lambda: c.send_prompt_async(None, "x"),
            lambda: c.abort_session(None),
            lambda: c.summarize_session(None, "p", "m"),
        ]
        for call in calls:
            with pytest.raises(OpenCodeError, match="missing opencode session id"):
                call()
        get.assert_not_called()
        post.assert_not_called()
        delete.assert_not_called()


def test_list_mcp_scopes_by_directory_and_returns_servers():
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"check-manage": {"status": "connected"}}
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.get", return_value=fake_resp) as get:
        from ai.opencode.opencode_client import OpenCodeClient
        out = OpenCodeClient("http://127.0.0.1:4096").list_mcp("/ws")
    assert out == {"check-manage": {"status": "connected"}}
    args, kwargs = get.call_args
    assert args[0].endswith("/mcp")
    assert kwargs["params"] == {"directory": "/ws"}


def test_list_mcp_omits_directory_when_empty():
    fake_resp = MagicMock()
    fake_resp.json.return_value = {}
    fake_resp.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.get", return_value=fake_resp) as get:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").list_mcp()
    assert get.call_args.kwargs.get("params") is None


def test_list_commands_scopes_by_directory():
    fake = MagicMock(); fake.json.return_value = [{"name": "init", "description": "x"}]; fake.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.get", return_value=fake) as get:
        from ai.opencode.opencode_client import OpenCodeClient
        out = OpenCodeClient("http://x").list_commands("/ws")
    assert out == [{"name": "init", "description": "x"}]
    a, k = get.call_args; assert a[0].endswith("/command"); assert k["params"] == {"directory": "/ws"}


def test_list_skills_scopes_by_directory():
    fake = MagicMock(); fake.json.return_value = [{"name": "clawhub", "description": "y"}]; fake.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.get", return_value=fake) as get:
        from ai.opencode.opencode_client import OpenCodeClient
        out = OpenCodeClient("http://x").list_skills("/ws")
    assert out[0]["name"] == "clawhub"
    a, k = get.call_args; assert a[0].endswith("/skill"); assert k["params"] == {"directory": "/ws"}


def test_abort_session_posts_to_abort_with_directory():
    fake = MagicMock(); fake.status_code = 200; fake.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://x").abort_session("ses_1", directory="/ws")
    a, k = post.call_args
    assert a[0].endswith("/session/ses_1/abort")
    assert k["params"] == {"directory": "/ws"}


def test_run_command_posts_command_and_arguments():
    fake = MagicMock(); fake.status_code = 202; fake.raise_for_status = MagicMock()
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://x").run_command("ses_1", "init", "do it",
                                                model="testprovider/test-model-v1", directory="/ws")
    a, k = post.call_args
    assert a[0].endswith("/session/ses_1/command")
    assert k["params"] == {"directory": "/ws"}
    assert k["json"]["command"] == "init"
    assert k["json"]["arguments"] == "do it"
    assert k["json"]["model"] == "testprovider/test-model-v1"   # command endpoint wants model as a STRING


def test_send_prompt_async_appends_agent_parts():
    fake_resp = MagicMock(); fake_resp.raise_for_status.return_value = None
    with patch("ai.opencode.opencode_client.requests.post", return_value=fake_resp) as post:
        from ai.opencode.opencode_client import OpenCodeClient
        OpenCodeClient("http://127.0.0.1:4096").send_prompt_async(
            "ses_42", "ask @general please",
            agent_parts=[{"name": "general", "value": "@general", "start": 4, "end": 12}],
        )
        body = post.call_args.kwargs["json"]
        assert body["parts"][0] == {"type": "text", "text": "ask @general please"}
        assert {"type": "agent", "name": "general",
                "source": {"value": "@general", "start": 4, "end": 12}} in body["parts"]
