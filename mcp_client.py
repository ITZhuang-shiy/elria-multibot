import http.client
import json
import os
import pathlib
import threading
import time
import urllib.error
import urllib.request


class McpError(RuntimeError):
    pass


# Read-only / idempotent tools safe to retry on ANY transient socket error (including reset/timeout)
_IDEMPOTENT_TOOLS = {
    "mythos_clients",
    "mythos_status",
    "mythos_snapshot",
    "mythos_chat",
    "mythos_wait",
}


def _is_conn_refused(exc):
    """True when TCP connection never reached the server (100% safe to retry even for write calls)."""
    if isinstance(exc, ConnectionRefusedError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ConnectionRefusedError):
        return True
    winerr = getattr(exc, "winerror", None) or getattr(reason, "winerror", None)
    errno_val = getattr(exc, "errno", None) or getattr(reason, "errno", None)
    if winerr == 10061 or errno_val in (10061, 111):
        return True
    msg = str(exc)
    return "10061" in msg or "积极拒绝" in msg or "Connection refused" in msg


def _is_unknown_pid_err(exc):
    """True when a newly-elected MCP HUB hasn't finished re-registering a surviving worker's PID yet."""
    msg = str(exc)
    return "Unknown client pid" in msg or "unknown client pid" in msg.lower()


def discovery_file_path():
    configured = os.environ.get("MYTHOSSCRIPT_MCP_DISCOVERY_FILE")
    if configured:
        return pathlib.Path(configured)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return pathlib.Path(local_app_data) / "MythosScript" / "mcp-endpoints.json"
    return pathlib.Path.home() / ".mythosscript" / "mcp-endpoints.json"


def discover_endpoints(fallback_mc_root=None):
    fallback_token = None
    if fallback_mc_root:
        cand = pathlib.Path(fallback_mc_root) / "config" / "我的世界脚本" / "mcp.token"
        if cand.is_file():
            fallback_token = cand

    registry = discovery_file_path()
    candidates = []
    try:
        root = json.loads(registry.read_text(encoding="utf-8-sig"))
        entries = root.get("entries", [])
    except (OSError, ValueError):
        entries = []

    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ep = entry.get("endpoint")
            tf_str = entry.get("tokenFile")
            if not isinstance(ep, str) or not ep:
                continue
            tf_path = pathlib.Path(tf_str) if isinstance(tf_str, str) and tf_str else None
            # Handle Windows GBK/UTF-8 mojibake in mcp-endpoints.json tokenFile
            if tf_path is None or not tf_path.is_file():
                tf_path = fallback_token
            if tf_path is None or not tf_path.is_file():
                continue
            role_rank = 0 if str(entry.get("role", "")).upper() == "HUB" else 1
            updated = int(entry.get("updatedAt", 0) or 0)
            candidates.append((role_rank, -updated, ep, tf_path))

    candidates.sort()
    result = []
    seen_ep = set()
    for _, __, ep, tf in candidates:
        if ep not in seen_ep:
            seen_ep.add(ep)
            result.append((ep, tf))

    if fallback_token and "http://127.0.0.1:8765/mcp" not in seen_ep:
        result.append(("http://127.0.0.1:8765/mcp", fallback_token))
    return result


class MythosMcpClient:
    """Thread-safe localhost HTTP client for MythosScript's MCP Hub (throttled + auto-retry resilient)."""

    def __init__(self, fallback_mc_root=None, max_rpc_concurrency=6, max_wait_concurrency=4):
        self.fallback_mc_root = fallback_mc_root
        self._id_lock = threading.Lock()
        self._req_id = 0
        self._ep_lock = threading.Lock()
        self._pid_endpoint = {}  # pid -> (url, token_file)
        self._token_lock = threading.Lock()
        self._token_cache = {}  # str(path) -> (mtime_ns, token_str)
        # Cap total in-flight TCP connections to Java HUB HttpServer so 30 accounts never trigger WinError 10061!
        # Separate wait semaphore guarantees long-blocking mythos_wait never starves fast snapshot/status calls.
        self._rpc_sem = threading.Semaphore(max(2, int(max_rpc_concurrency)))
        self._wait_sem = threading.Semaphore(max(2, int(max_wait_concurrency)))
        # Bypass any system HTTP proxy for 127.0.0.1 calls
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _next_id(self):
        with self._id_lock:
            self._req_id += 1
            return self._req_id

    def _read_token(self, token_file):
        p = pathlib.Path(token_file)
        key = str(p)
        try:
            mtime = p.stat().st_mtime_ns
        except OSError:
            mtime = 0
        with self._token_lock:
            cached = self._token_cache.get(key)
            if cached and cached[0] == mtime:
                return cached[1]
        token = p.read_text(encoding="utf-8-sig").strip()
        with self._token_lock:
            self._token_cache[key] = (mtime, token)
        return token

    def _post(self, url, token_file, payload, timeout=30, is_wait=False):
        token = self._read_token(token_file)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + token,
                "Connection": "close",
            },
            method="POST",
        )
        sem = self._wait_sem if is_wait else self._rpc_sem
        with sem:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return {}
                if raw.startswith("data:") or "\ndata:" in raw:
                    for line in reversed(raw.splitlines()):
                        line = line.strip()
                        if line.startswith("data:"):
                            return json.loads(line[5:].strip())
                return json.loads(raw)

    @staticmethod
    def _extract_result(resp):
        if not isinstance(resp, dict):
            raise McpError(f"Invalid MCP response: {resp!r}")
        if "error" in resp and resp["error"]:
            err = resp["error"]
            raise McpError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
        result = resp.get("result")
        if not isinstance(result, dict):
            return result
        sc = result.get("structuredContent")
        parsed = sc if isinstance(sc, dict) else None
        if parsed is None:
            for item in result.get("content", []):
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    try:
                        parsed = json.loads(item["text"])
                        break
                    except ValueError:
                        parsed = {"text": item["text"]}
                        break
        if result.get("isError"):
            msg = parsed.get("message") or parsed.get("error") or str(parsed) if isinstance(parsed, dict) else str(result)
            raise McpError(msg)
        return parsed if parsed is not None else result

    def call(self, tool_name, arguments=None, player=None, pid=None, session=None, timeout=30):
        args = dict(arguments or {})
        if pid is not None:
            args["pid"] = int(pid)
        elif player:
            args["player"] = str(player)
        if session:
            args["session"] = str(session)

        is_idempotent = (tool_name in _IDEMPOTENT_TOOLS) or (
            tool_name == "mythos_gui" and str(args.get("operation") or "").lower() == "inspect"
        )
        is_wait = tool_name == "mythos_wait"
        # Retry transient HUB backlog spikes / GC pauses / HUB re-elections / worker re-registration seamlessly
        backoffs = (0.35,) if tool_name == "mythos_clients" else (0.6, 1.2, 2.2, 3.5)
        max_attempts = 1 + len(backoffs)

        last_err = None
        for attempt in range(max_attempts):
            endpoints = discover_endpoints(self.fallback_mc_root)
            if pid is not None:
                with self._ep_lock:
                    preferred = self._pid_endpoint.get(int(pid))
                if preferred:
                    endpoints = [preferred] + [e for e in endpoints if e != preferred]

            if not endpoints:
                if tool_name == "mythos_clients":
                    return {"players": [], "clients": [], "role": "offline", "connected": False}
                if attempt < max_attempts - 1:
                    time.sleep(backoffs[attempt])
                    continue
                raise McpError("未发现运行中的 MythosScript 客户端（请先启动至少一个游戏客户端）")

            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            }

            retryable_fail = False
            unknown_pid_err = None
            for url, token_file in endpoints:
                try:
                    t = 5 if tool_name == "mythos_clients" else timeout
                    resp = self._post(url, token_file, payload, timeout=t, is_wait=is_wait)
                    res = self._extract_result(resp)
                    if pid is not None:
                        with self._ep_lock:
                            self._pid_endpoint[int(pid)] = (url, token_file)
                    return res
                except McpError as e:
                    # Right after HUB failover (WinError 10061 -> new HUB elected), surviving workers take 2~5s
                    # to reconnect and register their PIDs; retry cleanly instead of immediately failing!
                    if pid is not None and _is_unknown_pid_err(e):
                        unknown_pid_err = e
                        last_err = e
                        with self._ep_lock:
                            self._pid_endpoint.pop(int(pid), None)
                        retryable_fail = True
                        continue
                    raise
                except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:
                    last_err = e
                    # Evict cached endpoint so HUB failover/port change is picked up on retry
                    if pid is not None:
                        with self._ep_lock:
                            self._pid_endpoint.pop(int(pid), None)
                    if is_idempotent or _is_conn_refused(e):
                        retryable_fail = True
                    continue

            if retryable_fail and attempt < max_attempts - 1:
                time.sleep(backoffs[attempt])
                continue
            if unknown_pid_err is not None:
                raise unknown_pid_err
            break

        if tool_name == "mythos_clients":
            return {"players": [], "clients": [], "role": "offline", "connected": False}
        raise McpError(f"无法连接到 MythosScript MCP 服务: {last_err}")

    def list_clients(self):
        endpoints = discover_endpoints(self.fallback_mc_root)
        if not endpoints:
            return []
        merged = {}
        for attempt in range(2):
            for url, token_file in endpoints:
                payload = {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {"name": "mythos_clients", "arguments": {}},
                }
                try:
                    resp = self._post(url, token_file, payload, timeout=4, is_wait=False)
                    data = self._extract_result(resp)
                    for c in (data.get("clients") or []) if isinstance(data, dict) else []:
                        pid = c.get("pid")
                        if pid is not None:
                            merged[int(pid)] = c
                            with self._ep_lock:
                                self._pid_endpoint[int(pid)] = (url, token_file)
                except Exception:
                    continue
            if merged or attempt > 0:
                break
            time.sleep(0.35)
            endpoints = discover_endpoints(self.fallback_mc_root)
        return list(merged.values())

    def status(self, player=None, pid=None):
        return self.call("mythos_status", {}, player=player, pid=pid)

    def snapshot(self, groups, include_nbt=False, player=None, pid=None):
        return self.call(
            "mythos_snapshot",
            {"groups": list(groups), "includeNbt": bool(include_nbt)},
            player=player,
            pid=pid,
        )

    def chat(self, limit=30, after_id=None, connection_id=None, stream="received", query=None, player=None, pid=None):
        args = {"limit": limit, "stream": stream}
        if after_id is not None:
            args["afterId"] = int(after_id)
        if connection_id:
            args["connectionId"] = str(connection_id)
        if query:
            args["query"] = str(query)
        return self.call("mythos_chat", args, player=player, pid=pid)

    def gui(self, operation, player=None, pid=None, **kwargs):
        args = {"operation": operation}
        args.update({k: v for k, v in kwargs.items() if v is not None})
        return self.call("mythos_gui", args, player=player, pid=pid)

    def dragoncore(self, operation, player=None, pid=None, **kwargs):
        args = {"operation": operation}
        args.update({k: v for k, v in kwargs.items() if v is not None})
        return self.call("mythos_dragoncore", args, player=player, pid=pid)

    def run_actions(self, actions, loops=1, replace=True, wait_ms=20000, player=None, pid=None):
        res = self.call(
            "mythos_run",
            {"actions": actions, "loops": loops, "replace": replace},
            player=player,
            pid=pid,
        )
        sid = res.get("executionSessionId")
        if sid and wait_ms > 0:
            return self.call(
                "mythos_wait",
                {"sessionId": sid, "waitMs": min(int(wait_ms), 25000)},
                player=player,
                pid=pid,
                timeout=max(30, int(wait_ms / 1000) + 10),
            )
        return res

    def client_op(self, operation, player=None, pid=None):
        return self.call("mythos_client", {"operation": operation}, player=player, pid=pid)
