# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""MCP JSON-RPC 2.0 dispatcher, stdio/Streamable HTTP servers, self-test, and CLI entrypoint."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import urllib.parse
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tools.mcp_server.hub_dav import (
    _ensure_host_env,
    _tool_agent_logs,
    _tool_dav_list,
    _tool_dav_read,
    _tool_dde_finding,
    _tool_decision_log,
    _tool_get_messages,
    _tool_hub_status,
    _tool_list_agents,
    _tool_list_conversations,
    _tool_list_projects,
    _tool_request_work_order,
    _tool_send_message,
    _tool_start_agent,
)
from tools.mcp_server.inbound_relay import poll_inbound_oase_messages
from tools.mcp_server.mission_actions import _tool_oase_mission_action
from tools.mcp_server.mission_snapshot import (
    _load_mission_control_html,
    _tool_oase_mission_snapshot,
    _tool_open_oase_mission_control,
    get_resource_definitions,
)
from tools.mcp_server.project_bootstrap import (
    _tool_bootstrap_campaign,
    _tool_create_project,
)
from tools.mcp_server.session_store import (
    MISSION_CONTROL_MIME_TYPE,
    MISSION_CONTROL_RESOURCE_URI,
    PROTOCOL_VERSION,
    SERVER_NAME,
    SERVER_VERSION,
    OaseInitiationInputRequiredError,
    _home_dir,
    _resolve_session_project_id,
    reset_session_bindings,
)
from tools.mcp_server.tool_schemas import TOOLS, get_tool_definitions

TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "hub_status": _tool_hub_status,
    "list_projects": _tool_list_projects,
    "list_agents": _tool_list_agents,
    "agent_logs": _tool_agent_logs,
    "list_conversations": _tool_list_conversations,
    "get_messages": _tool_get_messages,
    "dav_list": _tool_dav_list,
    "dav_read": _tool_dav_read,
    "decision_log": _tool_decision_log,
    "dde_finding": _tool_dde_finding,
    "send_message": _tool_send_message,
    "request_work_order": _tool_request_work_order,
    "start_agent": _tool_start_agent,
    "create_project": _tool_create_project,
    "bootstrap_campaign": _tool_bootstrap_campaign,
    "open_oase_mission_control": _tool_open_oase_mission_control,
    "oase_mission_snapshot": _tool_oase_mission_snapshot,
    "oase_mission_action": _tool_oase_mission_action,
}


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatches an MCP tool call and returns an MCP content/isError(/structuredContent) dict."""
    clean_args = dict(arguments or {})
    clean_args.pop("_workspace_cwd", None)

    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"Unknown tool '{name}'. Available tools: "
                        f"{', '.join(sorted(TOOL_HANDLERS))}"
                    ),
                }
            ],
            "isError": True,
        }
    try:
        raw_out = handler(clean_args)
        if isinstance(raw_out, dict) and "content" in raw_out:
            raw_content = raw_out["content"]
            if isinstance(raw_content, str):
                content_blocks = [{"type": "text", "text": raw_content}]
            elif isinstance(raw_content, list):
                content_blocks = raw_content
            else:
                content_blocks = [{"type": "text", "text": json.dumps(raw_content)}]
            result_obj: dict[str, Any] = {
                "content": content_blocks,
                "isError": bool(raw_out.get("isError", False)),
            }
            if (
                "structuredContent" in raw_out
                and raw_out["structuredContent"] is not None
            ):
                result_obj["structuredContent"] = raw_out["structuredContent"]
            if "_meta" in raw_out and raw_out["_meta"] is not None:
                result_obj["_meta"] = raw_out["_meta"]
            return result_obj
        return {
            "content": [{"type": "text", "text": str(raw_out)}],
            "isError": False,
        }
    except OaseInitiationInputRequiredError as exc:
        return {
            "content": [
                {"type": "text", "text": json.dumps(exc.to_payload(), indent=2)}
            ],
            "isError": True,
        }
    except Exception as exc:
        return {
            "content": [{"type": "text", "text": f"ERROR: {exc}"}],
            "isError": True,
        }


def process_mcp_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Processes a single JSON-RPC 2.0 request or notification."""
    method = req.get("method", "")
    msg_id = req.get("id")
    if msg_id is None:
        return None
    raw_params = req.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {
                "code": -32602,
                "message": "Invalid params: expected JSON object",
            },
        }

    if method == "initialize":
        client_proto = params.get("protocolVersion", PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"resources": get_resource_definitions()},
        }
    if method == "resources/read":
        uri = str(params.get("uri") or "").strip()
        if uri != MISSION_CONTROL_RESOURCE_URI:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": f"Unknown resource URI: {uri!r}"},
            }
        try:
            html_doc = _load_mission_control_html()
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32603,
                    "message": f"Failed to load resource {uri!r}: {exc}",
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "contents": [
                    {
                        "uri": MISSION_CONTROL_RESOURCE_URI,
                        "mimeType": MISSION_CONTROL_MIME_TYPE,
                        "text": html_doc,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        }
    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": get_tool_definitions()},
        }
    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32602,
                    "message": "Invalid params: 'name' must be a non-empty string",
                },
            }
        raw_args = params.get("arguments")
        if raw_args is None:
            tool_args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            tool_args = dict(raw_args)
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32602,
                    "message": "Invalid params: 'arguments' must be a JSON object",
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": handle_tool_call(tool_name, tool_args),
        }
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_server(
    in_stream: Any | None = None,
    out_stream: Any | None = None,
    *,
    max_workers: int = 8,
) -> None:
    """Main loop serving JSON-RPC 2.0 over stdin/stdout with concurrent tool-call dispatch."""
    _ensure_host_env(require_hub_url=False)
    reader = sys.stdin if in_stream is None else in_stream
    writer = sys.stdout if out_stream is None else out_stream
    stdout_lock = threading.Lock()

    def _emit(payload: dict[str, Any]) -> None:
        line_out = json.dumps(payload) + "\n"
        with stdout_lock:
            writer.write(line_out)
            writer.flush()

    def _run_and_emit(req_obj: dict[str, Any]) -> None:
        try:
            resp = process_mcp_request(req_obj)
        except Exception as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": req_obj.get("id"),
                "error": {"code": -32603, "message": f"Internal error: {exc}"},
            }
        if resp is not None:
            _emit(resp)

    in_flight: list[Future[None]] = []
    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        for raw_line in reader:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue
            if not isinstance(req, dict):
                _emit(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid Request: expected JSON object",
                        },
                    }
                )
                continue
            # Fast handshake/discovery methods run inline; tool calls dispatch concurrently on the worker pool
            if (
                req.get("method")
                in (
                    "initialize",
                    "ping",
                    "tools/list",
                    "resources/list",
                    "resources/read",
                )
                or req.get("id") is None
            ):
                _run_and_emit(req)
            else:
                in_flight = [f for f in in_flight if not f.done()]
                in_flight.append(pool.submit(_run_and_emit, req))
        for fut in in_flight:
            fut.result()


def _default_http_token_file() -> str:
    explicit = os.environ.get("SCION_MCP_HTTP_TOKEN_FILE", "").strip()
    if explicit:
        return os.path.expanduser(explicit)
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.join(
        _home_dir(), ".config"
    )
    return os.path.join(cfg_home, "oase", "scion_mcp_http.token")


MAX_MCP_HTTP_BODY_BYTES = 4 * 1024 * 1024
MAX_MCP_BATCH_ITEMS = 64
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_host(host: str) -> bool:
    clean = (host or "").strip().lower().strip("[]")
    return clean in _LOOPBACK_HOSTS


def ensure_http_bearer_token(token_file: str | None = None) -> tuple[str, str]:
    """Loads or atomically generates a `0600` bearer token for Streamable HTTP mode."""
    tpath = os.path.abspath(
        os.path.expanduser(token_file or _default_http_token_file())
    )
    if os.path.islink(tpath):
        raise PermissionError(
            f"HTTP_TOKEN_SYMLINK_FORBIDDEN: {tpath} must not be a symlink."
        )
    if os.path.isfile(tpath):
        st_mode = os.lstat(tpath).st_mode & 0o777
        if st_mode & 0o077:
            raise PermissionError(
                f"HTTP_TOKEN_INSECURE_PERMISSIONS: {tpath} has mode {oct(st_mode)} (must be 0o600)."
            )
        existing_tok = Path(tpath).read_text(encoding="utf-8").strip()
        if len(existing_tok) >= 32:
            return existing_tok, tpath
    new_tok = secrets.token_urlsafe(32)
    parent = os.path.dirname(tpath)
    if parent:
        existed = os.path.exists(parent)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if not existed:
            os.chmod(parent, 0o700)
    tmp_path = os.path.join(
        parent, f".{os.path.basename(tpath)}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_tok + "\n")
        os.replace(tmp_path, tpath)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return new_tok, tpath


def create_mcp_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    token_file: str | None = None,
    allow_remote: bool = False,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Creates a multi-threaded Streamable HTTP MCP server gated by a `0600` bearer token."""
    remote_opt_in = (
        allow_remote or os.environ.get("OASE_MCP_ALLOW_REMOTE_HTTP", "").strip() == "1"
    )
    if not _is_loopback_host(host) and not remote_opt_in:
        raise ValueError(
            f"MCP_HTTP_REMOTE_HOST_REFUSED: refusing plaintext HTTP bind on non-loopback host {host!r}. "
            "Bind to 127.0.0.1/localhost/::1 or explicitly pass --allow-remote-plaintext-http "
            "(or OASE_MCP_ALLOW_REMOTE_HTTP=1)."
        )
    _ensure_host_env(require_hub_url=False)
    bearer_token, resolved_token_file = ensure_http_bearer_token(token_file)
    expected_auth = f"Bearer {bearer_token}"

    class _McpStreamableHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(
            self,
            status_code: int,
            payload: Any,
            extra_headers: dict[str, str] | None = None,
            *,
            close: bool | None = None,
        ) -> None:
            should_close = (status_code >= 400) if close is None else close
            raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if should_close:
                self.close_connection = True
                self.send_header("Connection", "close")
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _check_origin(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            try:
                parsed_origin = urllib.parse.urlsplit(origin)
                origin_host = parsed_origin.hostname or ""
            except ValueError:
                parsed_origin = None
                origin_host = ""
            if (
                parsed_origin is None
                or parsed_origin.scheme not in ("http", "https")
                or not _is_loopback_host(origin_host)
            ):
                self._send_json(
                    403,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32003,
                            "message": f"Forbidden Origin header: {origin!r}",
                        },
                    },
                    close=True,
                )
                return False
            return True

        def _check_auth(self) -> bool:
            got = (self.headers.get("Authorization") or "").strip()
            if not got or not hmac.compare_digest(got, expected_auth):
                self._send_json(
                    401,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32001,
                            "message": "Unauthorized: missing or invalid Bearer token",
                        },
                    },
                    extra_headers={"WWW-Authenticate": "Bearer"},
                    close=True,
                )
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_origin() or not self._check_auth():
                return
            if self.path.rstrip("/") == "/healthz":
                self._send_json(
                    200,
                    {"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION},
                )
                return
            self._send_json(
                405,
                {"error": "Use POST /mcp for Streamable HTTP JSON-RPC 2.0 requests"},
                close=True,
            )

        def do_POST(self) -> None:
            if not self._check_origin() or not self._check_auth():
                return
            clean_path = self.path.split("?", 1)[0].rstrip("/")
            if clean_path not in ("", "/mcp"):
                self._send_json(404, {"error": f"Not found: {self.path}"}, close=True)
                return
            if self.headers.get("Transfer-Encoding"):
                self._send_json(
                    501,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Transfer-Encoding is not supported; send Content-Length",
                        },
                    },
                    close=True,
                )
                return
            clen_headers = self.headers.get_all("Content-Length") or []
            if len(clen_headers) > 1 and len({h.strip() for h in clen_headers}) > 1:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Conflicting Content-Length headers",
                        },
                    },
                    close=True,
                )
                return
            raw_clen = clen_headers[0].strip() if clen_headers else "0"
            try:
                clen = int(raw_clen)
            except ValueError:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": f"Invalid Content-Length: {raw_clen!r}",
                        },
                    },
                    close=True,
                )
                return
            if clen < 0:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": f"Invalid Content-Length: {raw_clen!r}",
                        },
                    },
                    close=True,
                )
                return
            if clen > MAX_MCP_HTTP_BODY_BYTES:
                self._send_json(
                    413,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Payload too large"},
                    },
                    close=True,
                )
                return
            raw_body = self.rfile.read(clen) if clen > 0 else b""
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except ValueError as exc:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                    close=True,
                )
                return

            def _safe_process(item: Any) -> dict[str, Any] | None:
                if not isinstance(item, dict):
                    return {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid Request: expected JSON object",
                        },
                    }
                try:
                    return process_mcp_request(item)
                except Exception as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": item.get("id"),
                        "error": {
                            "code": -32603,
                            "message": f"Internal error: {exc}",
                        },
                    }

            if isinstance(parsed, list):
                if not parsed:
                    self._send_json(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Empty batch"},
                        },
                        close=True,
                    )
                    return
                if len(parsed) > MAX_MCP_BATCH_ITEMS:
                    self._send_json(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": f"Batch exceeds maximum size ({MAX_MCP_BATCH_ITEMS})",
                            },
                        },
                        close=True,
                    )
                    return
                with ThreadPoolExecutor(max_workers=min(8, len(parsed))) as batch_pool:
                    futs = [batch_pool.submit(_safe_process, item) for item in parsed]
                    batch_out = [r for r in (f.result() for f in futs) if r is not None]
                if not batch_out:
                    self._send_json(202, None)
                else:
                    self._send_json(200, batch_out)
                return

            if not isinstance(parsed, dict):
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    },
                    close=True,
                )
                return

            resp = _safe_process(parsed)
            if resp is None:
                self._send_json(202, None)
            else:
                self._send_json(200, resp)

    server_cls: type[ThreadingHTTPServer] = ThreadingHTTPServer
    clean_bind_host = host.strip().strip("[]")
    if ":" in clean_bind_host:

        class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
            address_family = socket.AF_INET6

        server_cls = _IPv6ThreadingHTTPServer
    httpd = server_cls((clean_bind_host, int(port)), _McpStreamableHttpHandler)
    httpd.daemon_threads = True
    return httpd, bearer_token, resolved_token_file


def run_http_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    token_file: str | None = None,
    allow_remote: bool = False,
) -> int:
    httpd, _token, resolved_token_file = create_mcp_http_server(
        host, port, token_file=token_file, allow_remote=allow_remote
    )
    bound_host, bound_port = httpd.server_address[:2]
    print(
        f"[scion_mcp_server] Streamable HTTP listening on http://{bound_host}:{bound_port}/mcp "
        f"(0600 bearer token file: {resolved_token_file})",
        file=sys.stderr,
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def run_self_test() -> int:
    """Runs deterministic protocol & fail-closed validation self-tests in an isolated state directory."""
    import tempfile

    prev_state_dir = os.environ.get("SCION_SESSION_STATE_DIR")
    prev_hub_url = os.environ.get("SCION_HUB_URL")
    with tempfile.TemporaryDirectory(prefix="scion_mcp_selftest_") as tmp_state_dir:
        os.environ["SCION_SESSION_STATE_DIR"] = tmp_state_dir
        if not (prev_hub_url or "").strip():
            os.environ["SCION_HUB_URL"] = "https://selftest-hub.example.org"
        try:
            return _run_self_test_body()
        finally:
            reset_session_bindings()
            if prev_state_dir is None:
                os.environ.pop("SCION_SESSION_STATE_DIR", None)
            else:
                os.environ["SCION_SESSION_STATE_DIR"] = prev_state_dir
            if prev_hub_url is None:
                os.environ.pop("SCION_HUB_URL", None)
            else:
                os.environ["SCION_HUB_URL"] = prev_hub_url


def _run_self_test_body() -> int:
    reset_session_bindings()
    init_resp = process_mcp_request(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "scion"
    assert init_resp["result"]["capabilities"]["resources"] == {
        "subscribe": False,
        "listChanged": False,
    }

    res_list_resp = process_mcp_request(
        {"jsonrpc": "2.0", "id": 11, "method": "resources/list", "params": {}}
    )
    assert res_list_resp is not None
    assert (
        res_list_resp["result"]["resources"][0]["uri"] == MISSION_CONTROL_RESOURCE_URI
    )

    res_read_resp = process_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "resources/read",
            "params": {"uri": MISSION_CONTROL_RESOURCE_URI},
        }
    )
    assert res_read_resp is not None
    assert (
        res_read_resp["result"]["contents"][0]["mimeType"] == MISSION_CONTROL_MIME_TYPE
    )
    assert "oase-mission-control" in res_read_resp["result"]["contents"][0]["text"]

    list_resp = process_mcp_request(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert len(tools) == len(TOOLS) == 18
    assert [t["name"] for t in tools] == [t["name"] for t in TOOLS]

    unknown_resp = process_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "nonexistent_tool", "arguments": {}},
        }
    )
    assert unknown_resp is not None
    assert unknown_resp["result"]["isError"] is True

    oversize_resp = handle_tool_call(
        "send_message",
        {
            "recipient": "controller",
            "message": "x" * 10241,
            "project_id": "00000000-0000-4000-8000-000000000099",
        },
    )
    assert oversize_resp["isError"] is True
    assert "10,240-byte safety limit" in oversize_resp["content"][0]["text"]

    # Verify fail-closed when project_id is omitted on an unbound chat session
    unbound_resp = handle_tool_call(
        "list_agents",
        {"session_id": "selftest-unbound"},
    )
    assert unbound_resp["isError"] is True
    assert "`project_id` is required" in unbound_resp["content"][0]["text"]

    # Verify multi-session isolation: two concurrent chat sessions bind to two different projects
    p1 = "00000000-0000-4000-8000-000000000001"
    p2 = "00000000-0000-4000-8000-000000000002"
    assert (
        _resolve_session_project_id(
            {
                "session_id": "selftest-chat-a",
                "project_id": p1,
                "project_name": "selftest-proj-a",
            },
            program_slug="selftest-prog-a",
        )
        == p1
    )
    assert (
        _resolve_session_project_id(
            {
                "session_id": "selftest-chat-b",
                "project_id": p2,
                "project_name": "selftest-proj-b",
            },
            program_slug="selftest-prog-b",
        )
        == p2
    )
    # Omitting project_id in each bound session resolves to that session's project
    assert _resolve_session_project_id({"session_id": "selftest-chat-a"}) == p1
    assert _resolve_session_project_id({"session_id": "selftest-chat-b"}) == p2
    # Cross-project access within a bound session fails closed with SESSION_PROJECT_LOCKED
    cross_resp = handle_tool_call(
        "list_agents",
        {"session_id": "selftest-chat-a", "project_id": p2},
    )
    assert cross_resp["isError"] is True
    assert "SESSION_PROJECT_LOCKED" in cross_resp["content"][0]["text"]

    # Verify missing required initiation objects surface an A2UI card
    missing_bootstrap = handle_tool_call(
        "bootstrap_campaign",
        {"session_id": "selftest-missing"},
    )
    assert missing_bootstrap["isError"] is True
    missing_payload = json.loads(missing_bootstrap["content"][0]["text"])
    assert missing_payload["status"] == "A2UI_INPUT_REQUIRED"
    assert missing_payload["a2ui_card"]["card_type"] == "dde_campaign_bootstrap"

    dry_bootstrap = handle_tool_call(
        "bootstrap_campaign",
        {
            "session_id": "selftest-dry",
            "project_name": "selftest-project",
            "create_project": True,
            "program_slug": "selftest-program",
            "program_directive": "Evaluate synthetic test objective for protocol self-test",
            "sponsor_gate_policy": "manual",
            "target": "TEST_GENE_A",
            "indication": "test_indication",
            "modality": "small_molecule",
            "dry_run": True,
        },
    )
    assert dry_bootstrap["isError"] is False
    dry_payload = json.loads(dry_bootstrap["content"][0]["text"])
    assert dry_payload["status"] == "DRY_RUN_READY"
    assert "a2ui_card" in dry_payload
    assert dry_payload["a2ui_card"]["card_type"] == "dde_campaign_bootstrap"

    reset_session_bindings()
    print(
        f"scion_mcp_server self-test: OK ({len(TOOLS)} tools + multi-session project lock verified)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Host-side MCP stdio and HTTP server for OASE (Open Agentic Science Engine) Scion Hub."
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Run JSON-RPC 2.0 MCP server over stdin/stdout (default).",
    )
    parser.add_argument(
        "--self-test",
        "--test",
        dest="self_test",
        action="store_true",
        help="Run deterministic protocol and validation self-test.",
    )
    parser.add_argument(
        "--cli",
        metavar="TOOL_NAME",
        default=None,
        help="Invoke a single Scion/DDE tool directly and print output.",
    )
    parser.add_argument(
        "--args",
        default="{}",
        help="JSON object of tool arguments when using --cli.",
    )
    parser.add_argument(
        "--poll-inbound",
        action="store_true",
        help="Poll Scion Hub for new agent-initiated messages on bound OASE sessions and relay verbatim wakeups.",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Run multi-threaded Streamable HTTP MCP server (`POST /mcp`) with `0600` bearer token auth.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address when running with --http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="TCP port when running with --http (default: 8765).",
    )
    parser.add_argument(
        "--token-file",
        default=None,
        help="Path to `0600` bearer token file for --http (default: ~/.config/oase/scion_mcp_http.token).",
    )
    parser.add_argument(
        "--allow-remote-plaintext-http",
        action="store_true",
        help="Explicitly allow --http to bind a non-loopback address over plaintext HTTP.",
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Optional session_id filter when running --poll-inbound.",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    if args.poll_inbound:
        relayed = poll_inbound_oase_messages(session_id=args.session_id)
        sys.stdout.write(json.dumps({"events": relayed}, indent=2) + "\n")
        return 0

    if args.cli:
        try:
            parsed_args = json.loads(args.args)
            if not isinstance(parsed_args, dict):
                raise ValueError("--args must decode to a JSON object")
        except ValueError as exc:
            sys.stderr.write(f"ERROR: invalid --args JSON: {exc}\n")
            return 2
        res = handle_tool_call(args.cli, parsed_args)
        text = res["content"][0]["text"]
        if res.get("isError"):
            sys.stderr.write(text + "\n")
            return 2
        sys.stdout.write(text + "\n")
        return 0

    if args.http:
        return run_http_server(
            args.host,
            args.port,
            token_file=args.token_file,
            allow_remote=args.allow_remote_plaintext_http,
        )

    run_stdio_server()
    return 0
