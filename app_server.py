import argparse
import http.server
import json
import os
import pathlib
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

APP_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

from bot_engine import BotEngine
from config_store import ConfigStore
from mc_launcher import MinecraftLauncher, ensure_mythos_mod
from mcp_client import MythosMcpClient
from updater import AutoUpdater, RESTART_EXIT_CODE


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ControllerApp:
    def __init__(self):
        self.config_store = ConfigStore()
        self.engine = None
        self.launcher = MinecraftLauncher(
            self.config_store,
            log_fn=lambda acc, msg: self.engine.log(acc, msg) if self.engine else None,
        )
        env = self.launcher.resolve_environment()
        self.mcp = MythosMcpClient(fallback_mc_root=env.get("mc_root") or None)
        self.launcher.on_port_launched = self.mcp.register_port
        # Pre-register shard ports for all configured accounts so hot-restarts reconnect to every running HUB shard!
        for _acc in (self.config_store.get().get("accounts") or []):
            self.mcp.register_port(self.launcher.get_shard_port(_acc.get("username") or ""))
        self.engine = BotEngine(self.config_store, self.mcp, self.launcher)
        self.updater = AutoUpdater(
            self.config_store,
            log_fn=lambda acc, msg, level="INFO": self.engine.log(acc, msg, level=level),
        )
        self.engine.start_background_loop()
        v = self.updater.get_status().get("current_version", "1.0.0")
        self.engine.log("系统", f"艾尔莉雅多开助手 v{v} 已启动，正在监听 MythosScript MCP 服务...")

        # Auto-install bundled MythosScript mod if missing and .minecraft was detected
        cfg = self.config_store.get()
        if env.get("mc_root_ok") and not env.get("mod_installed") and cfg["client"].get("auto_install_mod", True):
            try:
                ensure_mythos_mod(env["mc_root"], log_fn=lambda a, m: self.engine.log(a, m))
            except Exception as e:
                self.engine.log("系统", f"自动安装 MythosScript 模组失败: {e}", level="WARN")

        # Background startup update check (non-blocking)
        if (cfg.get("update") or {}).get("auto_check_on_start", True):
            threading.Timer(3.0, self._bg_check_update).start()

    def _bg_check_update(self):
        try:
            self.updater.check()
        except Exception:
            pass

    def refresh_mcp_fallback(self):
        env = self.launcher.resolve_environment(force_refresh=True)
        if env.get("mc_root"):
            self.mcp.fallback_mc_root = env["mc_root"]
        return env


def make_handler(app: ControllerApp, server_ref):
    web_dir = APP_DIR / "web"

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, data, status=200):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                html_path = web_dir / "index.html"
                content = html_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/api/state":
                try:
                    st = app.engine.get_snapshot_state()
                    st["env"] = app.launcher.resolve_environment()
                    st["update"] = app.updater.get_status()
                    self._send_json(st)
                except Exception as e:
                    self._send_json({"error": str(e)}, 500)
                return

            if path == "/api/env":
                self._send_json({"ok": True, "env": app.refresh_mcp_fallback()})
                return

            if path == "/api/update/status":
                self._send_json({"ok": True, "update": app.updater.get_status()})
                return

            if path == "/api/logs":
                after_id = int((qs.get("after_id") or ["0"])[0])
                account = (qs.get("account") or ["ALL"])[0]
                self._send_json({"logs": app.engine.get_logs(after_id=after_id, account=account)})
                return

            if path == "/api/scan_cache":
                uname = (qs.get("username") or [""])[0]
                if not uname:
                    self._send_json({"items": []})
                    return
                rt = app.engine.get_runtime(uname)
                with rt.lock:
                    self._send_json({"username": uname, "items": list(rt.last_scan), "ts": rt.last_scan_ts})
                return

            self.send_error(404)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except Exception as e:
                self._send_json({"ok": False, "error": f"无效 JSON: {e}"}, 400)
                return

            try:
                if path == "/api/config":
                    updated = app.config_store.update(body)
                    env = app.refresh_mcp_fallback()
                    app.engine.log("系统", "已保存配置")
                    self._send_json({"ok": True, "config": updated, "env": env})
                    return

                if path == "/api/env/install_mod":
                    res = app.launcher.install_bundled_mod()
                    self._send_json({**res, "env": app.refresh_mcp_fallback()})
                    return

                if path == "/api/env/install_java8":
                    st = app.launcher.start_install_portable_java8()
                    self._send_json({"ok": True, "java_install": st, "env": app.launcher.resolve_environment()})
                    return

                if path == "/api/update/check":
                    res = app.updater.check()
                    out = {k: v for k, v in res.items() if k != "_manifest"}
                    self._send_json(out)
                    return

                if path == "/api/update/apply":
                    res = app.updater.apply()
                    restarting = bool(res.get("restart_required"))
                    self._send_json({**res, "restarting": restarting})
                    if restarting:
                        def _do_restart():
                            time.sleep(0.8)
                            app.engine.stop_background_loop()
                            os._exit(RESTART_EXIT_CODE)

                        threading.Thread(target=_do_restart, daemon=True).start()
                    return

                if path == "/api/accounts/upsert":
                    entry = app.config_store.upsert_account(body)
                    app.engine.log("系统", f"已保存账号: {entry['username']}")
                    self._send_json({"ok": True, "account": entry})
                    return

                if path == "/api/accounts/batch_add":
                    lines = str(body.get("lines") or "").splitlines()
                    default_pwd = str(body.get("default_password") or "")
                    auto_mine = bool(body.get("auto_mine", True))
                    added = []
                    for line in lines:
                        s = line.strip()
                        if not s or s.startswith("#"):
                            continue
                        parts = s.split()
                        uname = parts[0].strip()
                        pwd = parts[1].strip() if len(parts) >= 2 else default_pwd
                        if uname:
                            added.append(
                                app.config_store.upsert_account(
                                    {
                                        "username": uname,
                                        "password": pwd,
                                        "enabled": True,
                                        "auto_mine": auto_mine,
                                        "note": "批量添加",
                                    }
                                )
                            )
                    app.engine.log("系统", f"批量添加 {len(added)} 个账号")
                    self._send_json({"ok": True, "added": added})
                    return

                if path == "/api/accounts/delete":
                    uname = str(body.get("username") or "").strip()
                    deleted = app.config_store.delete_account(uname)
                    app.engine.log("系统", f"已删除账号: {uname}")
                    self._send_json({"ok": deleted})
                    return

                if path == "/api/action/start":
                    uname = str(body.get("username") or "").strip()
                    res = app.engine.start_account(uname)
                    self._send_json({"ok": True, **res})
                    return

                if path == "/api/action/stop":
                    uname = str(body.get("username") or "").strip()
                    threading.Thread(target=app.engine.stop_account, args=(uname,), daemon=True).start()
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/start_enabled":
                    names = app.engine.start_enabled_accounts()
                    self._send_json({"ok": True, "accounts": names})
                    return

                if path == "/api/action/cancel_queue":
                    cancelled = app.engine.cancel_launch_queue()
                    self._send_json({"ok": True, "cancelled": cancelled})
                    return

                if path == "/api/action/cancel_reconnect_queue":
                    cleared = app.engine.clear_reconnect_queue()
                    self._send_json({"ok": True, "cleared": cleared})
                    return

                if path == "/api/action/cancel_action_queue":
                    cleared = app.engine.cancel_action_queue()
                    self._send_json({"ok": True, "cleared": cleared})
                    return

                if path == "/api/action/rolling_restart_all":
                    st = app.engine.get_snapshot_state()
                    targets = body.get("usernames") or [
                        a["username"] for a in st["accounts"] if (a.get("runtime") or {}).get("pid")
                    ]
                    queued = app.engine.enqueue_rolling_restart(targets)
                    self._send_json({"ok": True, "targets": queued})
                    return

                if path == "/api/action/cancel_rolling_restart":
                    cleared = app.engine.cancel_rolling_restart()
                    self._send_json({"ok": True, "cleared": cleared})
                    return

                if path == "/api/action/stop_all":
                    app.engine.cancel_action_queue()
                    app.engine.cancel_rolling_restart()
                    threading.Thread(target=app.engine.stop_all_accounts, daemon=True).start()
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/warp_mine":
                    uname = str(body.get("username") or "").strip()
                    app.engine.enqueue_action(uname, "传送矿区", lambda u: app.engine.warp_to_mine(u), priority=True)
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/warp_mine_all":
                    targets = self._online_main_targets(body.get("usernames"))
                    queued = app.engine.enqueue_batch_actions(targets, "传送矿区", lambda _u: (lambda x: app.engine.warp_to_mine(x)))
                    self._send_json({"ok": True, "targets": queued})
                    return

                if path == "/api/action/craft":
                    uname = str(body.get("username") or "").strip()
                    override = body.get("craft_cfg")
                    app.engine.enqueue_action(
                        uname,
                        "合成",
                        lambda u, ov=override: app.engine.craft_items(u, override_cfg=ov),
                        priority=True,
                    )
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/craft_all":
                    targets = self._online_main_targets(body.get("usernames"))
                    override = body.get("craft_cfg")
                    queued = app.engine.enqueue_batch_actions(
                        targets,
                        "合成",
                        lambda _u, ov=override: (lambda x, _ov=ov: app.engine.craft_items(x, override_cfg=_ov)),
                    )
                    self._send_json({"ok": True, "targets": queued})
                    return

                if path == "/api/action/scan":
                    uname = str(body.get("username") or "").strip()
                    res = app.engine.scan_items(uname)
                    self._send_json(res)
                    return

                if path == "/api/action/mail":
                    uname = str(body.get("username") or "").strip()
                    override = body.get("mail_cfg")
                    selected = body.get("selected_names")
                    app.engine.enqueue_action(
                        uname,
                        "邮寄",
                        lambda u, ov=override, sel=selected: app.engine.mail_items(u, override_cfg=ov, selected_names=sel),
                        priority=True,
                    )
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/mail_all":
                    cfg = app.config_store.get()
                    rcpt = str((body.get("mail_cfg") or {}).get("recipient") or cfg["mail"].get("recipient") or "").strip()
                    targets = [
                        u for u in self._online_main_targets(body.get("usernames")) if u.lower() != rcpt.lower()
                    ]
                    override = body.get("mail_cfg")
                    queued = app.engine.enqueue_batch_actions(
                        targets,
                        "邮寄",
                        lambda _u, ov=override: (lambda x, _ov=ov: app.engine.mail_items(x, override_cfg=_ov)),
                    )
                    self._send_json({"ok": True, "targets": queued})
                    return

                if path == "/api/action/lobby_to_main":
                    uname = str(body.get("username") or "").strip()
                    self._run_async_account(uname, "进主服", lambda u: app.engine.lobby_to_main(u))
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/claim_rewards":
                    uname = str(body.get("username") or "").strip()
                    override = body.get("reward_cfg")
                    app.engine.enqueue_action(
                        uname,
                        "领在线奖励",
                        lambda u, ov=override: app.engine.claim_daily_rewards(u, override_cfg=ov),
                        priority=True,
                    )
                    self._send_json({"ok": True})
                    return

                if path == "/api/action/claim_rewards_all":
                    targets = self._online_main_targets(body.get("usernames"))
                    override = body.get("reward_cfg")
                    queued = app.engine.enqueue_batch_actions(
                        targets,
                        "领在线奖励",
                        lambda _u, ov=override: (lambda x, _ov=ov: app.engine.claim_daily_rewards(x, override_cfg=_ov)),
                    )
                    self._send_json({"ok": True, "targets": queued})
                    return

                self._send_json({"ok": False, "error": "未知接口"}, 404)
            except Exception as e:
                app.engine.log("系统", f"操作失败 ({path}): {e}", level="ERROR")
                self._send_json({"ok": False, "error": str(e)}, 400)

        def _online_main_targets(self, explicit_list=None):
            if explicit_list:
                return list(explicit_list)
            st = app.engine.get_snapshot_state()
            out = []
            for a in st["accounts"]:
                rt = a["runtime"]
                if rt["in_world"] and rt["state"] in ("HUB", "MINING"):
                    out.append(a["username"])
            return out

        def _run_async_account(self, uname, label, fn):
            def _job():
                try:
                    fn(uname)
                except Exception as e:
                    app.engine.log(uname, f"{label}失败: {e}", level="ERROR")

            threading.Thread(target=_job, name=f"Act-{uname}-{label}", daemon=True).start()

    return Handler


def find_free_port(preferred=18765):
    for port in [preferred] + list(range(preferred + 1, preferred + 30)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("没有可用的本地端口")


def open_desktop_window(url):
    edge_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for exe in edge_paths:
        if os.path.isfile(exe):
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1360,860"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception:
                pass
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return False


def main():
    import traceback
    try:
        parser = argparse.ArgumentParser(description="艾尔莉雅多开助手")
        parser.add_argument("--port", type=int, default=18765)
        parser.add_argument("--no-browser", action="store_true")
        args = parser.parse_args()

        port = find_free_port(args.port)
        app = ControllerApp()
        server_ref = {}
        server = ReusableThreadingHTTPServer(("127.0.0.1", port), make_handler(app, server_ref))
        server_ref["server"] = server
        url = f"http://127.0.0.1:{port}/"
        print(f"[Elria MultiBot] Running at: {url}", flush=True)

        if not args.no_browser:
            threading.Timer(0.6, lambda: open_desktop_window(url)).start()

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.engine.stop_background_loop()
            server.server_close()
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            log_dir = APP_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "startup_error.log").write_text(err, encoding="utf-8")
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
