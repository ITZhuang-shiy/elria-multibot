import json
import os
import pathlib
import threading
import urllib.error
import urllib.request


class McpError(RuntimeError):
    pass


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
    """Thread-safe localhost HTTP client for MythosScript's MCP Hub (multi-endpoint aware)."""

    def __init__(self, fallback_mc_root=None):
        self.fallback_mc_root = fallback_mc_root
        self._id_lock = threading.Lock()
        self._req_id = 0
        self._pid_endpoint = {}  # pid -> (url, token_file)
        # Bypass any system HTTP proxy for 127.0.0.1 calls
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _next_id(self):
        with self._id_lock:
            self._req_id += 1
            return self._req_id

    def _post(self, url, token_file, payload, timeout=30):
        token = pathlib.Path(token_file).read_text(encoding="utf-8-sig").strip()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + token,
            },
            method="POST",
        )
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

        endpoints = discover_endpoints(self.fallback_mc_root)
        if pid is not None and int(pid) in self._pid_endpoint:
            preferred = self._pid_endpoint[int(pid)]
            endpoints = [preferred] + [e for e in endpoints if e != preferred]

        if not endpoints:
            if tool_name == "mythos_clients":
                return {"players": [], "clients": [], "role": "offline", "connected": False}
            raise McpError("未发现运行中的 MythosScript 客户端（请先启动至少一个游戏客户端）")

        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": args},
        }
        last_err = None
        for url, token_file in endpoints:
            try:
                t = 5 if tool_name == "mythos_clients" else timeout
                resp = self._post(url, token_file, payload, timeout=t)
                return self._extract_result(resp)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last_err = e
                continue
        if tool_name == "mythos_clients":
            return {"players": [], "clients": [], "role": "offline", "connected": False}
        raise McpError(f"无法连接到 MythosScript MCP 服务: {last_err}")

    def list_clients(self):
        endpoints = discover_endpoints(self.fallback_mc_root)
        merged = {}
        for url, token_file in endpoints:
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": "mythos_clients", "arguments": {}},
            }
            try:
                resp = self._post(url, token_file, payload, timeout=4)
                data = self._extract_result(resp)
                for c in (data.get("clients") or []) if isinstance(data, dict) else []:
                    pid = c.get("pid")
                    if pid is not None:
                        merged[int(pid)] = c
                        self._pid_endpoint[int(pid)] = (url, token_file)
            except Exception:
                continue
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
