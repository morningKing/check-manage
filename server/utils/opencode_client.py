"""Thin wrapper over `opencode serve` HTTP API (verified against v1.2.26).

Contracts (see spec §12):
- A session binds to a directory via the ?directory= query param. The body
  `cwd`/`directory` are ignored by OpenCode.
- prompt_async body is {parts:[{type:"text","text":...}]}.
- MCP is NOT registered through this client; each session's workspace carries
  an opencode.json with the MCP entry (see utils.workspace). The one exception
  is push_mcp (POST /mcp runtime-add), used to hot-swap a changed entry.

SSE is exposed as an iterator of {"event": str, "data": dict} dicts. OpenCode
emits a {type, properties} envelope; callers map event names themselves.
"""

import ipaddress
import json
import logging
import socket
import time
import requests
from typing import Iterator
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


class OpenCodeError(RuntimeError):
    pass


def push_target_allowed(url: str) -> tuple[bool, str]:
    """push_mcp 的目标边界（服务端请求只打本机 OpenCode serve）。

    只允许 http/https、禁止 userinfo；域名解析后必须全部是本机环回地址——部署
    契约是 OC serve 与后端同机（OPENCODE_BASE_URL 默认 http://127.0.0.1:4096），
    私网、链路本地、公网等非环回地址一律不发。返回 (是否放行, 原因)。
    """
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https'):
        return False, 'OpenCode 地址只支持 http/https'
    host = parts.hostname
    if not host or parts.username or parts.password:
        return False, 'OpenCode 地址缺少主机名或携带了 userinfo'
    try:
        addrinfos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as e:
        return False, f'OpenCode 地址无法解析：{type(e).__name__}'
    for info in addrinfos:
        if not ipaddress.ip_address(info[4][0]).is_loopback:
            return False, 'OpenCode 地址不是本机环回地址，拒绝运行时推送'
    return True, ''


class OpenCodeClient:
    def __init__(self, base_url: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _require_session_id(opencode_session_id) -> str:
        """Reject empty/None ids before any HTTP call.

        会话行在 OpenCode 创建失败/导入/DB 种子等场景下可能没有 oc id；此前
        这类会话会被拼成 `/session/None/message` 发给 OpenCode，换回一个 500
        与一整段 ERROR 栈（生产实测）。这里在客户端边界统一拦下，语义明确
        且不发请求。"""
        sid = opencode_session_id.strip() if isinstance(opencode_session_id, str) else ''
        if not sid:
            raise OpenCodeError('missing opencode session id')
        return sid

    def create_session(self, *, directory: str, title: str = "") -> str:
        t0 = time.monotonic()
        try:
            resp = requests.post(
                self._url("/session"),
                params={"directory": directory},
                json={"title": title},
                # 目录首次初始化可能触发 OpenCode 的后台依赖安装（插件等），
                # 冷目录的 bootstrap 可达 60-90s —— 30s 默认超时会把好端端的
                # 创建打成 ReadTimeout（批任务子任务全挂）。宽松上限只用于
                # 创建；其余调用保持默认。
                timeout=max(self.timeout, 120),
            )
            resp.raise_for_status()
        except Exception as e:
            logger.warning('opencode create_session failed dir=%s: %s', directory, e)
            raise
        oc_id = resp.json()["id"]
        logger.info('opencode create_session ok id=%s dir=%s %.0fms',
                    oc_id, directory, (time.monotonic() - t0) * 1000)
        return oc_id

    def delete_session(self, opencode_session_id: str) -> None:
        opencode_session_id = self._require_session_id(opencode_session_id)
        try:
            resp = requests.delete(
                self._url(f"/session/{opencode_session_id}"),
                timeout=self.timeout,
            )
            if resp.status_code not in (200, 204, 404):
                resp.raise_for_status()
        except requests.RequestException as e:
            raise OpenCodeError(str(e))

    def get_messages(self, opencode_session_id: str, directory: str = "") -> list:
        """GET the session's messages (REST). Each item is
        ``{'info': {...}, 'parts': [...]}``; an assistant message carries
        ``info.finish`` (terminal reasons like 'stop' vs continuation 'tool-calls')
        and ``info.time.completed`` — a *deterministic* completion signal, unlike
        the one-shot ``session.idle`` event the batch worker used to race for.
        """
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        resp = requests.get(
            self._url(f"/session/{opencode_session_id}/message"),
            params=params,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def send_prompt_async(self, opencode_session_id: str, content: str,
                          model: str = "", directory: str = "", agent: str = "",
                          agent_parts=None, image_parts=None,
                          variant: str = "") -> None:
        """Send a prompt. `model` ("<providerID>/<modelID>") is passed explicitly
        because OpenCode does NOT honor the per-directory opencode.json `model`
        field for prompt selection — without it the server falls back to its
        own default model.

        `directory` (absolute path) is passed as the ?directory= query param so
        this turn's tools (bash/write/edit) run with cwd=directory — i.e. the
        session's workspace. Without it OpenCode uses the server's launch cwd.

        `agent` (optional) selects a named primary agent for this turn. When
        empty, OpenCode uses the session's current agent.

        `agent_parts` (optional): list of {name, source?} dicts; each becomes an
        OpenCode AgentPartInput {type:'agent', name, source?} appended after the
        text part, so an `@name` mention delegates to that subagent for this turn.

        `image_parts` (optional): list of {name, mime, url} dicts; each becomes an
        OpenCode file part {type:'file', mime, url} appended after the text part
        (before agent parts). `url` is a data: URL (IMAGE_PART_MODE='dataurl',
        see routes/ai_chat.py) or a file:// path fallback.

        `variant` (optional): reasoning-effort variant name from the model's
        /provider `variants` map (e.g. low/high/max). Sent as the top-level
        prompt_async field; empty keeps the model default.
        """
        opencode_session_id = self._require_session_id(opencode_session_id)
        parts = [{"type": "text", "text": content}]
        for img in (image_parts or []):
            parts.append({"type": "file", "mime": img.get("mime") or "image/png",
                          "url": img.get("url")})
        for m in (agent_parts or []):
            name = (m.get("name") or "").strip()
            if not name:
                continue
            part = {"type": "agent", "name": name}
            src = m.get("source") if isinstance(m.get("source"), dict) else m
            if all(k in src for k in ("value", "start", "end")):
                part["source"] = {"value": src["value"], "start": src["start"], "end": src["end"]}
            parts.append(part)
        body = {"parts": parts}
        if model and "/" in model:
            provider_id, model_id = model.split("/", 1)
            body["model"] = {"providerID": provider_id, "modelID": model_id}
        if agent:
            body["agent"] = agent
        if variant:
            body["variant"] = variant
        params = {"directory": directory} if directory else None
        t0 = time.monotonic()
        logger.info('opencode send_prompt_async -> session=%s model=%s variant=%s '
                    'agent=%s parts=%d len=%d',
                    opencode_session_id, model or 'default',
                    variant or 'default', agent or 'default',
                    len(parts), len(content))
        try:
            resp = requests.post(
                self._url(f"/session/{opencode_session_id}/prompt_async"),
                params=params,
                json=body,
                timeout=self.timeout,
            )
            resp.raise_for_status()
        except Exception as e:
            # Covers the "sent but hung / no reply" case: a timeout or HTTP error
            # here is exactly what makes a session look stuck.
            logger.warning('opencode send_prompt_async FAILED session=%s %.0fms: %s',
                           opencode_session_id, (time.monotonic() - t0) * 1000, e)
            raise
        logger.info('opencode send_prompt_async accepted session=%s %.0fms',
                    opencode_session_id, (time.monotonic() - t0) * 1000)

    def list_providers(self) -> dict:
        """Return OpenCode's provider/model catalogue.

        Shape:
          { "all": [{"id", "name", "models": {<modelID>: {...}}, ...}, ...],
            "default": {<providerID>: <modelID>},
            "connected": {<providerID>: bool} }

        Used by the frontend's model picker. The /provider endpoint is not
        directory-scoped so no `directory` param.
        """
        resp = requests.get(self._url("/provider"), timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_commands(self, directory: str = "") -> list:
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/command"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_skills(self, directory: str = "") -> list:
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/skill"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_agents(self, directory: str = "") -> list:
        """Return OpenCode's agent list. Each item has name/description/mode
        ('primary' | 'subagent'). Not strictly directory-scoped, but accept the
        param for parity with list_skills/list_commands."""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/agent"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def run_command(self, opencode_session_id: str, command: str, arguments: str = "",
                    model: str = "", directory: str = "") -> None:
        opencode_session_id = self._require_session_id(opencode_session_id)
        body = {"command": command, "arguments": arguments}
        # NOTE: unlike prompt_async (which wants {providerID, modelID}), the command
        # endpoint wants `model` as a "provider/model" STRING (verified live; object -> 400).
        if model:
            body["model"] = model
        params = {"directory": directory} if directory else None
        # Unlike /prompt_async, /command blocks until the model turn completes — that
        # can be minutes. Keep a short connect timeout but no read timeout so a slow
        # command doesn't 500 the route (output still streams via SSE in parallel).
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/command"),
            params=params, json=body, timeout=(10, None),
        )
        resp.raise_for_status()

    def abort_session(self, opencode_session_id: str, directory: str = "") -> None:
        """Abort the in-flight turn for this session. OpenCode then emits a
        session.idle on the SSE so the UI clears its "thinking" state."""
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/abort"),
            params=params, timeout=self.timeout,
        )
        resp.raise_for_status()

    def summarize_session(self, opencode_session_id: str, provider_id: str,
                          model_id: str, directory: str = "") -> None:
        """Trigger context compaction for the session (the TUI's /compact): the
        built-in `compaction` agent summarizes the conversation so far into a
        condensed context the next turn builds on. Like run_command, this runs
        a full model turn and blocks until it completes — keep a short connect
        timeout and no read timeout. Body is the {providerID, modelID} OBJECT
        form (verified live on opencode 1.2.26: {} → 400 invalid_type on both
        paths — unlike /command, which wants a "provider/model" string)."""
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/summarize"),
            params=params, json={"providerID": provider_id, "modelID": model_id},
            timeout=(10, None),
        )
        resp.raise_for_status()

    def list_questions(self, directory: str = "") -> list:
        """Pending QuestionRequest objects (OpenCode's built-in interactive
        multi-choice tool, e.g. `{id, sessionID, questions:[{question, header,
        options:[{label,description}], multiple?, custom?}], tool}`) across the
        given directory. Used to rehydrate a question a client missed while its
        SSE connection was down (the event is fire-once; unlike batch turns,
        interactive sessions have no server-side persistence of pending state)."""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/question"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def reply_question(self, request_id: str, answers: list, directory: str = "") -> bool:
        """Answer a pending QuestionRequest. `answers` is a list of string
        lists, one per `questions[i]`, each holding the selected option
        label(s) (or free-typed text when that question allows `custom`)."""
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/question/{request_id}/reply"),
            params=params, json={"answers": answers}, timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def reject_question(self, request_id: str, directory: str = "") -> bool:
        """Decline a pending QuestionRequest; the underlying tool call resolves
        as rejected and the model continues without an answer."""
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/question/{request_id}/reject"),
            params=params, timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def list_permissions(self, directory: str = "") -> list:
        """Pending permission requests (OpenCode's permission gate). Fired when
        the config asks for approval — e.g. `external_directory: ask` and the
        model reads a file outside the session workspace. Each item:
        {id, sessionID, permission, patterns, metadata: {filepath, parentDir},
        always, tool}. NOTE: invisible on the un-scoped /permission list —
        callers must scope by the session's workspace directory (same as
        list_questions)."""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/permission"),
                            params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def reply_permission(self, request_id: str, reply: str,
                         directory: str = "") -> None:
        """Answer a pending permission request: `reply` is
        'once' | 'always' | 'reject' ('always' whitelists the patterns in the
        global config for future turns)."""
        import re
        from urllib.parse import quote
        # request_id 进 URL 路径段：白名单校验（OpenCode 的 id 形如 per_<hex>）
        # + percent-encode 双重防护，杜绝路径拼接注入
        if not request_id or not re.fullmatch(r'[A-Za-z0-9_-]+', request_id):
            raise ValueError(f'invalid permission request id: {request_id!r}')
        if reply not in ('once', 'always', 'reject'):
            raise ValueError(f'invalid permission reply: {reply!r}')
        params = {"directory": directory} if directory else None
        path = "/permission/%s/reply" % quote(request_id, safe='')
        resp = requests.post(self._url(path), params=params,
                             json={"reply": reply}, timeout=self.timeout)
        resp.raise_for_status()

    def get_project(self, directory: str = "") -> dict:
        """GET /project/current：{'id','vcs','worktree',...}。文件撤销能力分级
        用（vcs != 'git' 或 worktree ≠ 会话工作区 → 快照不保护文件，spec E9）。
        非 directory-scoped 的读端点，参数仅用于 OC 解析对应 project。"""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/project/current"), params=params,
                            timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def revert_session(self, opencode_session_id: str, message_id: str,
                       directory: str = "") -> dict:
        """软撤销（undo-redo spec §2.5，v1 API；OC2 迁移点：
        POST /api/session/:id/revert/stage {messageID}）。返回会话信息，
        撤销态在 ['revert']（{messageID, partID, snapshot, diff}）。
        回合运行中 → 409 SessionBusyError（requests.HTTPError，E5）。
        不存在的 messageID → 200 且无 revert 态（E6，调用方必须校验）。"""
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/revert"),
            params=params, json={"messageID": message_id},
            timeout=max(self.timeout, 20))
        resp.raise_for_status()
        return resp.json()

    def unrevert_session(self, opencode_session_id: str,
                         directory: str = "") -> None:
        """撤销重做（v1 API；OC2 迁移点：DELETE /api/session/:id/revert）。
        还原文件 + 清撤销标记；无撤销态时 no-op（E4）。"""
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/unrevert"),
            params=params, timeout=max(self.timeout, 20))
        resp.raise_for_status()

    # ---- runtime 抽象同形别名（undo-redo T7 接线缺口修复）：编排层经
    # get_runtime().get_client() 拿到的是本类，调的是 stage/clear 形；
    # StubClient 侧同名方法由 T3 提供。 ----
    def revert_stage(self, opencode_session_id: str, oc_message_id: str,
                     directory: str = "") -> dict:
        return self.revert_session(opencode_session_id, oc_message_id,
                                   directory=directory)

    def revert_clear(self, opencode_session_id: str,
                     directory: str = "") -> None:
        self.unrevert_session(opencode_session_id, directory=directory)

    # ---- 会话分叉（2026-12-01 fork design §2.6；v1.19.3 活体实测）----
    def fork_session(self, opencode_session_id: str, message_id: str | None = None,
                     directory: str = "") -> dict:
        """从某条消息复制前缀到新会话（E1/E2）。

        `message_id` 给定时只复制**严格早于**该消息的内容；None 则整会话
        克隆。返回新会话对象（['id'] 为 ses* 新 id；同 directory、parentID
        为空、标题追加 (fork #N)）。复制出的消息 id 全部重建，parts 与
        time.created 保真。"""
        opencode_session_id = self._require_session_id(opencode_session_id)
        params = {"directory": directory} if directory else None
        body = {"messageID": message_id} if message_id else {}
        resp = requests.post(
            self._url(f"/session/{opencode_session_id}/fork"),
            params=params, json=body, timeout=max(self.timeout, 60))
        resp.raise_for_status()
        return resp.json()

    def move_session(self, opencode_session_id: str, directory: str) -> None:
        """把会话迁到另一个项目目录（E3，experimental 面，204）。

        分叉出的 OC 会话出生于源工作区；平台把新会话工作区独立复制后，
        必须把 OC 会话迁过去，否则会话 directory 指向源工作区（权限/工具
        cwd/快照全部错位）。moveChanges=False：本地未提交改动不随迁——
        新工作区已经是源工作区的完整副本。"""
        opencode_session_id = self._require_session_id(opencode_session_id)
        resp = requests.post(
            self._url("/experimental/control-plane/move-session"),
            json={"sessionID": opencode_session_id,
                  "destination": {"directory": directory},
                  "moveChanges": False},
            timeout=self.timeout)
        if resp.status_code not in (200, 204):
            resp.raise_for_status()

    def list_mcp(self, directory: str = "") -> dict:
        """Return configured MCP servers + connection status for `directory`, e.g.
        {"check-manage": {"status": "connected"}}. The un-scoped /mcp returns {}.
        """
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/mcp"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    # Runtime-add blocks on the upstream connect; callers use it on the send path,
    # so a hanging upstream must never stall a send (OpenCode finishes on its own).
    PUSH_MCP_TIMEOUT_SEC = 8

    def push_mcp(self, directory: str, name: str, config: dict) -> dict:
        """Runtime-add one MCP server for `directory` (POST /mcp, OpenCode ≥1.19).

        OpenCode connects with `config` immediately and REPLACES that server's
        client (the old one is closed). This is the only way a changed entry —
        e.g. refreshed request headers — takes effect in a live session: config
        is cached per directory, so editing opencode.json alone does nothing.
        Never call it mid-turn: tools are resolved at step start and would hit
        "Not connected" on the closed client (see
        e2e/manual/mcp-credential-probe). Returns the server's status entry
        {"status": "connected"|"failed"|"needs_auth", "error"?: str}.
        """
        url = self._url("/mcp")
        allowed, reason = push_target_allowed(url)
        if not allowed:
            raise OpenCodeError(f'refused to push MCP config: {reason}')
        resp = requests.post(
            url,
            params={"directory": directory},
            json={"name": name, "config": config},
            timeout=min(self.timeout, self.PUSH_MCP_TIMEOUT_SEC),
            allow_redirects=False,
        )
        resp.raise_for_status()
        return (resp.json() or {}).get(name) or {}

    def list_lsp(self, directory: str = "") -> list:
        """LSP servers OpenCode started for this workspace (file-type detected).
        Empty until a session in the directory has touched matching files —
        servers start lazily. Edit/write tool results get LSP diagnostics
        attached server-side automatically while a server is running."""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/lsp"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def list_formatters(self, directory: str = "") -> list:
        """Formatter catalog for `directory`: each entry {name, extensions[],
        enabled} — enabled reflects config (all OFF unless the user enabled
        them via opencode.json's `formatter` key)."""
        params = {"directory": directory} if directory else None
        resp = requests.get(self._url("/formatter"), params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def subscribe_events(self, directory: str = "", read_timeout=None,
                         stop_event=None, on_response=None) -> Iterator[dict]:
        """Yield parsed SSE events as {"event": <type>, "data": <full object>}.

        OpenCode sends `data:`-only frames (no SSE `event:` line); the event name
        lives in the JSON `type` field, e.g.
            data: {"type":"message.part.updated","properties":{...}}

        Scope by ?directory=<dir> (the session's workspace). Because prompts run
        with that directory, OpenCode routes the turn's message/session events to
        the per-directory event stream; the un-scoped /event yields only global
        heartbeats. Each session has a unique workspace dir, so this stream
        carries only that session's events; callers still filter by sessionID.

        `stop_event` / `on_response` are optional cancellation hooks used by the
        shared event hub: the hub keeps the response reference and closes it
        when the last consumer leaves; line-loop checks stop_event for prompt
        exit when heartbeats keep the socket alive.
        """
        if stop_event is not None and stop_event.is_set():
            return
        params = {"directory": directory} if directory else None
        # 连接超时有界：scalar timeout 会让 OpenCode 重启/拒连时的建连线程一直
        # 挂到 read_timeout（Hub 默认 1800s），重连叠加会堆积线程。读超时保持
        # 调用方指定的长窗口（后台 listener 的静默工具调用）。
        timeout = read_timeout
        if read_timeout is not None:
            try:
                rt = float(read_timeout)
            except (TypeError, ValueError):
                pass
            else:
                timeout = (min(10.0, rt), rt)
        with requests.get(
            self._url("/event"),
            params=params,
            stream=True,
            timeout=timeout,
            headers={"Accept": "text/event-stream"},
        ) as resp:
            resp.raise_for_status()
            if stop_event is not None and stop_event.is_set():
                return
            if on_response is not None:
                on_response(resp)
            data_buf: list[str] = []
            for raw in resp.iter_lines():
                if stop_event is not None and stop_event.is_set():
                    return
                if raw is None:
                    continue
                line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                line = line.rstrip("\r\n")
                if line == "":
                    if data_buf:
                        joined = "".join(data_buf)
                        try:
                            obj = json.loads(joined)
                        except json.JSONDecodeError:
                            obj = {"_raw": joined}
                        event = obj.get("type", "") if isinstance(obj, dict) else ""
                        yield {"event": event, "data": obj}
                    data_buf = []
                elif line.startswith("data:"):
                    data_buf.append(line[len("data:"):].strip())
                # event:/id:/retry: lines are not emitted by OpenCode; ignored
