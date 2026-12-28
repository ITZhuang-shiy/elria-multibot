import collections
import concurrent.futures
import re
import threading
import time

from mcp_client import McpError

COLOR_RE = re.compile(r"§.")
SOUL_CAP_RE = re.compile(r"容量[:：]\s*(\d+)\s*/\s*(\d+)")
LORE_QTY_RE = re.compile(r"数量[:：]\s*(\d+)")

LWJGL_KEYS = {
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "-": 12, "_": 12, "=": 13, "+": 13,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    ",": 51, ".": 52, "/": 53, " ": 57,
}


def strip_color(s):
    return COLOR_RE.sub("", str(s or "")).strip()


def extract_lore_lines(nbt_str):
    if not nbt_str:
        return []
    m = re.search(r"Lore:\[(.*?)\]", str(nbt_str))
    if not m:
        return []
    raw = m.group(1)
    parts = re.findall(r'"((?:\\.|[^"\\])*)"', raw)
    return [strip_color(p.replace('\\"', '"')) for p in parts]


def _matches_keywords(clean_name, lore_text, item_keywords, lore_keywords, selected_names=None):
    if selected_names:
        if clean_name in selected_names:
            return True
        return False
    if item_keywords:
        if not any(kw.lower() in clean_name.lower() for kw in item_keywords if kw):
            return False
    if lore_keywords:
        if not any(kw.lower() in lore_text.lower() for kw in lore_keywords if kw):
            return False
    return True


def _is_protected(clean_name, registry, protect_keywords):
    low_name = clean_name.lower()
    low_reg = str(registry or "").lower()
    if low_reg == "minecraft:nether_star" and "灵魂" in clean_name:
        return True
    if low_reg == "minecraft:clock" and ("自助菜单" in clean_name or "自主菜单" in clean_name):
        return True
    if low_reg == "minecraft:compass" and ("自主菜单" in clean_name or "自助菜单" in clean_name):
        return True
    for kw in protect_keywords or []:
        if kw and kw.lower() in low_name:
            return True
    return False


class AccountRuntime:
    def __init__(self, username):
        self.username = username
        self.lock = threading.RLock()
        self.action_lock = threading.Lock()
        self.state = "OFFLINE"  # OFFLINE|STARTING|DISCONNECTED|AUTH|LOBBY|HUB|MINING|BUSY
        self.state_detail = "未运行"
        self.pid = None
        self.managed = False
        self.in_world = False
        self.server = ""
        self.pos = None
        self.dimension = None
        self.soul_used = None
        self.soul_max = None
        self.in_mine = False
        self.last_pos = None
        self.disconnected_since = 0.0
        self.last_login_conn = None
        self.last_login_ts = 0.0
        self.last_lobby_ts = 0.0
        self.last_mine_ts = 0.0
        self.last_reconnect_ts = 0.0
        self.last_craft_ts = 0.0
        self.last_mail_ts = 0.0
        self.last_scan = []
        self.last_scan_ts = 0.0
        self.last_full_poll_ts = 0.0
        self.want_running = False
        self.last_error = ""

    def to_dict(self):
        with self.lock:
            return {
                "username": self.username,
                "state": self.state,
                "state_detail": self.state_detail,
                "pid": self.pid,
                "managed": self.managed,
                "in_world": self.in_world,
                "server": self.server,
                "pos": [round(x, 1) for x in self.pos] if self.pos else None,
                "dimension": self.dimension,
                "soul_used": self.soul_used,
                "soul_max": self.soul_max,
                "in_mine": self.in_mine,
                "want_running": self.want_running,
                "last_craft_ts": self.last_craft_ts,
                "last_mail_ts": self.last_mail_ts,
                "last_scan_ts": self.last_scan_ts,
                "last_scan_count": len(self.last_scan),
                "last_error": self.last_error,
            }


class BotEngine:
    def __init__(self, config_store, mcp_client, launcher):
        self.config_store = config_store
        self.mcp = mcp_client
        self.launcher = launcher
        self._rt_lock = threading.RLock()
        self._runtimes = {}  # username_lower -> AccountRuntime
        self._log_lock = threading.Lock()
        self._logs = collections.deque(maxlen=600)
        self._log_seq = 0
        self._stop_evt = threading.Event()
        self._monitor_thread = None
        self._poll_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="McpPoll")
        self._mcp_online = False
        self._discovered_clients = []
        self._queue_lock = threading.Lock()
        self._queue_cancel = threading.Event()
        self._queue_state = {
            "active": False,
            "mode": "queue_mine",
            "total": 0,
            "index": 0,
            "completed": 0,
            "current": "",
            "pending": [],
            "started_at": 0.0,
            "timeout_sec": 120,
            "message": "",
        }

    def log(self, account, message, level="INFO"):
        ts = time.strftime("%H:%M:%S")
        with self._log_lock:
            self._log_seq += 1
            entry = {
                "id": self._log_seq,
                "time": ts,
                "account": account or "系统",
                "level": level,
                "message": str(message),
            }
            self._logs.append(entry)

    def get_logs(self, after_id=0, account=None, limit=200):
        with self._log_lock:
            items = [e for e in self._logs if e["id"] > after_id]
        if account and account != "ALL":
            items = [e for e in items if e["account"].lower() == account.lower() or e["account"] == "系统"]
        return items[-limit:]

    def get_runtime(self, username):
        key = str(username).strip().lower()
        with self._rt_lock:
            rt = self._runtimes.get(key)
            if rt is None:
                rt = AccountRuntime(str(username).strip())
                self._runtimes[key] = rt
            return rt

    def start_background_loop(self):
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._stop_evt.clear()
        self._monitor_thread = threading.Thread(target=self._monitor_loop, name="BotEngineMonitor", daemon=True)
        self._monitor_thread.start()

    def stop_background_loop(self):
        self._stop_evt.set()

    def get_snapshot_state(self):
        cfg = self.config_store.get()
        accounts_out = []
        known_lower = set()
        for acc in cfg.get("accounts", []):
            uname = acc["username"]
            known_lower.add(uname.lower())
            rt = self.get_runtime(uname)
            row = dict(acc)
            row["runtime"] = rt.to_dict()
            accounts_out.append(row)

        # Also surface any external online client not yet in config
        external = []
        for c in list(self._discovered_clients):
            p = str(c.get("player") or "")
            if p and p.lower() not in known_lower:
                external.append(c)

        return {
            "mcp_online": self._mcp_online,
            "client_count": len(self._discovered_clients),
            "accounts": accounts_out,
            "external_clients": external,
            "queue": self.get_queue_status(),
            "config": cfg,
        }

    def get_queue_status(self):
        with self._queue_lock:
            st = dict(self._queue_state)
            st["pending"] = list(self._queue_state.get("pending") or [])
        if st["active"] and st.get("started_at"):
            st["elapsed_sec"] = max(0, int(time.time() - st["started_at"]))
        else:
            st["elapsed_sec"] = 0
        return st

    def cancel_launch_queue(self):
        with self._queue_lock:
            was_active = bool(self._queue_state.get("active"))
        self._queue_cancel.set()
        if was_active:
            self.log("系统", "已取消剩余账号的排队启动（已在线账号不受影响）")
        return was_active

    # ------------------------------------------------------------------
    # Account Start / Stop
    # ------------------------------------------------------------------
    def start_account(self, username):
        acc = self.config_store.get_account(username)
        if not acc:
            raise ValueError(f"账号不存在: {username}")
        rt = self.get_runtime(acc["username"])
        with rt.lock:
            rt.want_running = True
            rt.last_error = ""
        # Check if already online in MCP
        client = self._find_client(acc["username"])
        if client:
            with rt.lock:
                rt.pid = client.get("pid")
            self.log(acc["username"], f"检测到客户端已在线 (PID={client.get('pid')})，接管自动化流程")
            return {"pid": client.get("pid"), "already_running": True}
        pid = self.launcher.launch(acc["username"], auto_connect=True)
        with rt.lock:
            rt.pid = pid
            rt.managed = True
            rt.state = "STARTING"
            rt.state_detail = "客户端启动中..."
        return {"pid": pid, "already_running": False}

    def stop_account(self, username):
        rt = self.get_runtime(username)
        with rt.lock:
            rt.want_running = False
            ext_pid = rt.pid
        self.launcher.stop(username, mcp_client=self.mcp, external_pid=ext_pid)
        with rt.lock:
            rt.pid = None
            rt.managed = False
            rt.in_world = False
            rt.in_mine = False
            rt.state = "OFFLINE"
            rt.state_detail = "已停止"

    def start_enabled_accounts(self):
        cfg = self.config_store.get()
        enabled_accs = [a for a in cfg.get("accounts", []) if a.get("enabled")]
        enabled = [a["username"] for a in enabled_accs]
        if not enabled:
            self.log("系统", "没有已勾选启用的账号", level="WARN")
            return []

        with self._queue_lock:
            if self._queue_state.get("active"):
                raise RuntimeError("当前已有排队上号任务正在执行，请等待完成或先点击「停止排队」")

        c_cfg = cfg.get("client") or {}
        mode = str(c_cfg.get("launch_mode") or "queue_mine").strip()
        interval = max(1, int(c_cfg.get("launch_interval_sec", 4) or 4))
        max_starting = max(1, int(c_cfg.get("max_concurrent_starting", 3) or 3))
        timeout_sec = max(30, int(c_cfg.get("queue_timeout_sec", 120) or 120))

        self._queue_cancel.clear()
        with self._queue_lock:
            self._queue_state = {
                "active": True,
                "mode": mode,
                "total": len(enabled),
                "index": 0,
                "completed": 0,
                "current": "",
                "pending": list(enabled),
                "started_at": time.time(),
                "timeout_sec": timeout_sec,
                "message": f"准备启动 {len(enabled)} 个账号...",
            }

        def _count_starting():
            n = 0
            for u in enabled:
                rt = self.get_runtime(u)
                with rt.lock:
                    if rt.state == "STARTING":
                        n += 1
            return n

        def _is_account_ready(uname, want_mine):
            rt = self.get_runtime(uname)
            with rt.lock:
                if want_mine:
                    return rt.state == "MINING"
                return rt.state in ("HUB", "MINING")

        def _worker():
            completed = 0
            try:
                if mode == "queue_mine":
                    self.log("系统", f"开始排队上号：共 {len(enabled)} 个账号（等待每个号到达矿区后再启动下一个，单号超时 {timeout_sec}s）")
                    for idx, acc in enumerate(enabled_accs):
                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        uname = acc["username"]
                        want_mine = acc.get("auto_mine", True)
                        target_label = "到达矿区" if want_mine else "进入主服"
                        remaining = [a["username"] for a in enabled_accs[idx + 1:]]

                        # If already at target, skip straight to next!
                        if _is_account_ready(uname, want_mine):
                            completed += 1
                            self.log(uname, f"已在目标位置（{target_label}），排队直接跳过并继续下一个")
                            with self._queue_lock:
                                self._queue_state.update({
                                    "index": idx + 1,
                                    "completed": completed,
                                    "current": uname,
                                    "pending": remaining,
                                    "message": f"{uname} 已在矿区，继续下一个",
                                })
                            continue

                        with self._queue_lock:
                            self._queue_state.update({
                                "index": idx + 1,
                                "completed": completed,
                                "current": uname,
                                "pending": remaining,
                                "started_at": time.time(),
                                "timeout_sec": timeout_sec,
                                "message": f"正在启动 {uname} 并等待{target_label}...",
                            })

                        self.log("系统", f"[排队 {idx + 1}/{len(enabled)}] 启动 {uname}，等待其{target_label}后再上一下个号...")
                        try:
                            self.start_account(uname)
                        except Exception as e:
                            self.log(uname, f"启动失败，跳过继续下一个: {e}", level="ERROR")
                            continue

                        # Wait until this account reaches MINING (or HUB if auto_mine=False), stopped, or timed out
                        deadline = time.time() + timeout_sec
                        arrived = False
                        while time.time() < deadline:
                            if self._stop_evt.is_set() or self._queue_cancel.is_set():
                                break
                            rt = self.get_runtime(uname)
                            with rt.lock:
                                still_wanted = rt.want_running
                                cur_state = rt.state
                                cur_detail = rt.state_detail
                            if not still_wanted:
                                self.log(uname, "已被手动停止，跳过并继续下一个排队账号", level="WARN")
                                break
                            if _is_account_ready(uname, want_mine):
                                arrived = True
                                completed += 1
                                self.log("系统", f"[排队 {idx + 1}/{len(enabled)}] {uname} 已{target_label}！准备启动下一个号...")
                                with self._queue_lock:
                                    self._queue_state["completed"] = completed
                                    self._queue_state["message"] = f"{uname} 已{target_label}"
                                break
                            with self._queue_lock:
                                self._queue_state["message"] = f"等待 {uname} {target_label}（当前：{cur_detail or cur_state}）"
                            time.sleep(1.0)

                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        if not arrived:
                            rt = self.get_runtime(uname)
                            with rt.lock:
                                still_wanted = rt.want_running
                            if still_wanted:
                                self.log(uname, f"排队等待{target_label}超时 ({timeout_sec}s)，自动继续下一个号", level="WARN")

                        if idx < len(enabled_accs) - 1 and not self._queue_cancel.is_set():
                            time.sleep(min(interval, 3))

                    if not self._queue_cancel.is_set() and not self._stop_evt.is_set():
                        self.log("系统", f"排队上号全部完成！到位 {completed}/{len(enabled)} 个账号")
                else:
                    self.log("系统", f"开始分波启动 {len(enabled)} 个已选账号（并发启动上限 {max_starting}，间隔 {interval}s）")
                    for idx, uname in enumerate(enabled):
                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        remaining = enabled[idx + 1:]
                        with self._queue_lock:
                            self._queue_state.update({
                                "index": idx + 1,
                                "completed": idx,
                                "current": uname,
                                "pending": remaining,
                                "started_at": time.time(),
                                "message": f"正在分波启动 {uname}...",
                            })
                        wait_deadline = time.time() + 45.0
                        while _count_starting() >= max_starting and time.time() < wait_deadline and not self._stop_evt.is_set() and not self._queue_cancel.is_set():
                            time.sleep(1.0)
                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        try:
                            res = self.start_account(uname)
                            completed += 1
                            if not res.get("already_running") and idx < len(enabled) - 1:
                                time.sleep(interval)
                        except Exception as e:
                            self.log(uname, f"启动失败: {e}", level="ERROR")
            finally:
                with self._queue_lock:
                    self._queue_state["active"] = False
                    self._queue_state["current"] = ""
                    self._queue_state["pending"] = []
                    self._queue_state["message"] = ""

        threading.Thread(target=_worker, name="BatchLauncher", daemon=True).start()
        return enabled

    def stop_all_accounts(self):
        self._queue_cancel.set()
        cfg = self.config_store.get()
        for acc in cfg.get("accounts", []):
            rt = self.get_runtime(acc["username"])
            with rt.lock:
                rt.want_running = False
        self.launcher.stop_all(mcp_client=self.mcp)
        for acc in cfg.get("accounts", []):
            rt = self.get_runtime(acc["username"])
            if not self._find_client(acc["username"]):
                with rt.lock:
                    rt.pid = None
                    rt.managed = False
                    rt.in_world = False
                    rt.in_mine = False
                    rt.state = "OFFLINE"
                    rt.state_detail = "已停止"
        self.log("系统", "已停止所有受管客户端")

    # ------------------------------------------------------------------
    # Client discovery & target resolution
    # ------------------------------------------------------------------
    def _find_client(self, username):
        low = str(username).lower()
        for c in list(self._discovered_clients):
            if str(c.get("player") or "").lower() == low:
                return c
        # Also match managed process PID even while on Title/Disconnected screen (when player may still be set or empty)
        mp = self.launcher.get_process(username)
        if mp:
            for c in list(self._discovered_clients):
                if c.get("pid") == mp.pid:
                    return c
        return None

    def _resolve_target(self, username):
        c = self._find_client(username)
        if not c:
            # Refresh once immediately
            try:
                clients = self.mcp.list_clients()
                self._discovered_clients = clients
                c = self._find_client(username)
            except Exception:
                c = None
        if not c:
            raise McpError(f"账号 {username} 当前未在线或未连接到 MCP")
        return c.get("pid"), c.get("player") or username

    # ------------------------------------------------------------------
    # Background Monitor & Auto State Machine
    # ------------------------------------------------------------------
    def _monitor_loop(self):
        while not self._stop_evt.is_set():
            try:
                self._tick_once()
            except Exception as e:
                self.log("系统", f"监控循环异常: {e}", level="WARN")
            self._stop_evt.wait(2.5)

    def _tick_once(self):
        clients = self.mcp.list_clients()
        self._discovered_clients = clients
        self._mcp_online = len(clients) > 0

        cfg = self.config_store.get()
        now = time.time()
        to_eval = []

        for acc in cfg.get("accounts", []):
            uname = acc["username"]
            rt = self.get_runtime(uname)
            client = self._find_client(uname)
            mp = self.launcher.get_process(uname)

            if not client:
                with rt.lock:
                    if mp and mp.alive:
                        rt.pid = mp.pid
                        rt.managed = True
                        rt.state = "STARTING"
                        rt.state_detail = "客户端加载中，等待 MCP 注册..."
                    else:
                        rt.pid = None
                        rt.managed = False
                        rt.in_world = False
                        rt.in_mine = False
                        rt.state = "OFFLINE"
                        rt.state_detail = "未运行"
                        # If user wanted it running and auto_reconnect is enabled, relaunch!
                        if rt.want_running and cfg["client"].get("auto_reconnect"):
                            rc_int = max(5, int(cfg["client"].get("reconnect_interval_sec", 15) or 15))
                            if now - rt.last_reconnect_ts >= rc_int:
                                rt.last_reconnect_ts = now
                                self.log(uname, "检测到进程已退出，自动重新拉起客户端...", level="WARN")
                                threading.Thread(
                                    target=self._safe_relaunch, args=(uname,), daemon=True
                                ).start()
                continue

            pid = client.get("pid")
            in_world = bool(client.get("inWorld"))
            server = str(client.get("server") or "")
            with rt.lock:
                rt.pid = pid
                rt.managed = bool(mp and mp.alive)
                rt.in_world = in_world
                rt.server = server
                # Smart AFK polling backoff: stably MINING accounts only need full snapshot every 10s (saves 75% MCP load at 30 accounts!)
                if in_world and rt.state == "MINING" and (now - rt.last_full_poll_ts < 10.0):
                    continue

            to_eval.append((acc, rt, pid, in_world))

        def _eval_one(item):
            acc, rt, pid, in_world = item
            if not rt.action_lock.acquire(blocking=False):
                return
            try:
                self._evaluate_online_account(acc, rt, pid, in_world, cfg)
                with rt.lock:
                    rt.last_full_poll_ts = time.time()
            except Exception as e:
                with rt.lock:
                    rt.last_error = str(e)
            finally:
                rt.action_lock.release()

        if len(to_eval) == 1:
            _eval_one(to_eval[0])
        elif len(to_eval) > 1:
            futs = [self._poll_pool.submit(_eval_one, item) for item in to_eval]
            for f in futs:
                try:
                    f.result(timeout=12.0)
                except Exception:
                    pass

    def _safe_relaunch(self, username):
        try:
            self.launcher.launch(username, auto_connect=True)
        except Exception as e:
            self.log(username, f"自动重启客户端失败: {e}", level="ERROR")

    def _evaluate_online_account(self, acc, rt, pid, in_world, cfg):
        uname = acc["username"]
        now = time.time()

        # 1) Disconnected / MainMenu -> Transfer-Safe Auto Reconnect
        if not in_world:
            gui = {}
            try:
                gui = self.mcp.gui("inspect", pid=pid) or {}
            except Exception:
                pass
            sc = str(gui.get("screenClass") or "")
            is_connecting = ("GuiConnecting" in sc) or ("DownloadTerrain" in sc) or ("GuiScreenWorking" in sc) or (sc == "")
            if is_connecting:
                with rt.lock:
                    rt.disconnected_since = 0.0
                    rt.state = "STARTING"
                    rt.state_detail = "正在连接 / 切换子服..."
                return

            with rt.lock:
                rt.in_mine = False
                rt.state = "DISCONNECTED"
                if rt.disconnected_since == 0.0:
                    rt.disconnected_since = now
                disc_texts = [
                    strip_color(e.get("text") or "")
                    for e in (gui.get("elements") or [])
                    if e.get("controlType") not in ("button", "title") and e.get("text")
                ]
                rt.state_detail = f"已断开 ({sc.split('.')[-1]})"

            if (rt.want_running or acc.get("enabled")) and cfg["client"].get("auto_reconnect"):
                # Wait at least 6s on a real Disconnected/MainMenu screen before reconnecting
                if now - rt.disconnected_since < 6.0:
                    return
                rc_int = max(8, int(cfg["client"].get("reconnect_interval_sec", 15) or 15))
                if now - rt.last_reconnect_ts >= rc_int:
                    rt.last_reconnect_ts = now
                    addr = f"{cfg['server']['host']}:{cfg['server']['port']}"
                    extra = (" 原因: " + " ".join(disc_texts)[:80]) if disc_texts else ""
                    self.log(uname, f"检测到断开 ({sc.split('.')[-1]}){extra}，自动重连 {addr}...")
                    try:
                        self.mcp.gui("connect", pid=pid, address=addr)
                    except Exception as e:
                        self.log(uname, f"自动重连请求失败: {e}", level="WARN")
            return

        with rt.lock:
            rt.disconnected_since = 0.0

        # 2) Inspect live player + inventory + chat
        snap = self.mcp.snapshot(["player", "inventory", "gui"], include_nbt=True, pid=pid)
        chat_data = self.mcp.chat(limit=25, stream="received", pid=pid)
        messages = chat_data.get("messages") or []
        conn_id = chat_data.get("connectionId") or ""

        player_info = snap.get("player") or {}
        pos = player_info.get("pos")
        dim = player_info.get("dimension")
        inv = snap.get("inventory") or []

        has_soul_star = False
        has_main_clock = False
        has_lobby_compass = False
        soul_used = rt.soul_used
        soul_max = rt.soul_max

        for slot_obj in inv:
            item = slot_obj.get("item") or {}
            if item.get("empty"):
                continue
            reg = str(item.get("registry") or "")
            cname = strip_color(item.get("name") or "")
            nbt = str(item.get("nbt") or "")
            if reg == "minecraft:nether_star" and "灵魂空间" in cname:
                has_soul_star = True
                m = SOUL_CAP_RE.search(strip_color(nbt))
                if m:
                    soul_used, soul_max = int(m.group(1)), int(m.group(2))
            elif reg == "minecraft:clock" and "自助菜单" in cname:
                has_main_clock = True
            elif reg == "minecraft:compass" and ("自主菜单" in cname or "自助菜单" in cname):
                has_lobby_compass = True

        with rt.lock:
            rt.pos = pos
            rt.dimension = dim
            rt.soul_used = soul_used
            rt.soul_max = soul_max

        recent_text = "\n".join(strip_color(m.get("text", "")) for m in messages[-15:])

        # 3) Main server vs Lobby vs Auth
        in_main_server = has_soul_star or has_main_clock
        in_lobby_server = (not in_main_server) and (
            has_lobby_compass or ("安全验证通过" in recent_text) or ("验证大厅" in recent_text)
        )

        # --- AUTH SERVER ---
        if not in_main_server and not in_lobby_server:
            with rt.lock:
                rt.in_mine = False
                rt.state = "AUTH"
                rt.state_detail = "验证服登录中"
            if not (rt.want_running or acc.get("enabled")):
                return

            gui = snap.get("gui") or {}
            sc = str(gui.get("screenClass") or "")
            els = gui.get("elements") or []
            has_login_gui = ("CustomMods" in sc) or any(
                ("点击登录" in str(e.get("text") or "")) or ("点击注册" in str(e.get("text") or "")) or ("请输入密码" in str(e.get("text") or ""))
                for e in els
            )

            if has_login_gui:
                if now - rt.last_login_ts < 12.0:
                    with rt.lock:
                        rt.state_detail = "已提交登录，等待验证切服..."
                    return
                pwd = acc.get("password") or ""
                if not pwd:
                    with rt.lock:
                        rt.state_detail = "等待登录（未配置密码）"
                    return
                if not els:
                    try:
                        g_ins = self.mcp.gui("inspect", pid=pid) or {}
                        els = g_ins.get("elements") or []
                    except Exception:
                        pass
                btn = next(
                    (
                        e
                        for e in els
                        if e.get("controlType") == "button"
                        and ("登录" in str(e.get("text") or "") or "注册" in str(e.get("text") or ""))
                    ),
                    None,
                )
                if btn:
                    self.log(uname, f"检测到登录界面 ({sc.split('.')[-1]})：点击「{btn.get('text')}」脱离界面并立即聊天栏发送 /l 登录...")
                    try:
                        # 1) Directly click 登录 button to dismiss the login UI instantly
                        self.mcp.gui("click", pid=pid, target=btn["path"], button="LEFT")
                        time.sleep(0.15)
                        # 2) Close pause menu if unfocused, then immediately send /l <password>
                        try:
                            g_mid = self.mcp.gui("inspect", pid=pid) or {}
                            if "GuiIngameMenu" in str(g_mid.get("screenClass") or ""):
                                self.mcp.gui("close", pid=pid)
                        except Exception:
                            pass
                        cmd = f"/l {pwd}"
                        self.mcp.run_actions(
                            [{"type": "command", "params": {"command": cmd}}],
                            wait_ms=4000,
                            pid=pid,
                        )
                        with rt.lock:
                            rt.last_login_conn = conn_id
                            rt.last_login_ts = now
                            rt.state_detail = "已发送 /l 登录，等待验证切服..."
                    except Exception as e:
                        self.log(uname, f"快速登录操作失败: {e}", level="WARN")
                    return
                # Fallback if login GUI is open without an inspectable button (e.g. during zero-render): close & send /l
                self.log(uname, f"检测到登录界面 ({sc.split('.')[-1]}) 未读到按钮，尝试直接关闭界面并发送 /l 登录...")
                try:
                    self.mcp.gui("close", pid=pid)
                    time.sleep(0.15)
                    self.mcp.run_actions([{"type": "command", "params": {"command": f"/l {pwd}"}}], wait_ms=4000, pid=pid)
                    with rt.lock:
                        rt.last_login_conn = conn_id
                        rt.last_login_ts = now
                        rt.state_detail = "已发送 /l 登录，等待验证切服..."
                except Exception as e:
                    self.log(uname, f"备用登录发送失败: {e}", level="WARN")
                return

            already_logged = "已成功登录" in recent_text or "正在进入服务器" in recent_text
            if already_logged or (now - rt.last_login_ts < 15.0):
                with rt.lock:
                    rt.state_detail = "验证服已提交登录，等待自动切服..."
                return
            # Fallback to /l command ONLY if no CustomMods login GUI is open and >15s elapsed
            need_reg = "/reg" in recent_text.lower() or "注册" in recent_text
            need_login = ("/l" in recent_text.lower()) or ("登录系统" in recent_text) or ("密码" in recent_text)
            if (need_reg or need_login) and (rt.last_login_conn != conn_id or now - rt.last_login_ts >= 15.0):
                pwd = acc.get("password") or ""
                if pwd:
                    cmd = f"/reg {pwd} {pwd}" if need_reg and not ("/l " in recent_text.lower()) else f"/l {pwd}"
                    self.log(uname, "验证服未弹出登录框，尝试命令行登录...")
                    try:
                        self.mcp.run_actions([{"type": "command", "params": {"command": cmd}}], wait_ms=3000, pid=pid)
                        with rt.lock:
                            rt.last_login_conn = conn_id
                            rt.last_login_ts = now
                    except Exception as e:
                        self.log(uname, f"发送登录指令失败: {e}", level="WARN")
            return

        # --- LOBBY SERVER ---
        if in_lobby_server:
            with rt.lock:
                rt.in_mine = False
                rt.state = "LOBBY"
                rt.state_detail = "登录大厅，准备通过传送菜单进主服"
            if not (rt.want_running or acc.get("enabled")):
                return
            # Wait until lobby security check passed or compass exists, cooldown 10s
            if has_lobby_compass and (now - rt.last_lobby_ts >= 10.0):
                rt.last_lobby_ts = now
                threading.Thread(target=self._run_lobby_to_main, args=(uname,), daemon=True).start()
            return

        # --- MAIN SERVER ---
        # Hub spawn (魔塔镇) is at Y~31..35 near (-12, 31, 44);
        # Mining Area is at Y=65 (multi-line 矿区空闲线路 [8.5, 65, 8.5]) or Y~151 ([49.5, 151, 57.4]).
        at_hub_spawn = False
        if pos and len(pos) >= 3:
            if pos[1] < 48.0 and abs(pos[0]) < 150.0 and abs(pos[2]) < 150.0:
                at_hub_spawn = True

        if at_hub_spawn:
            with rt.lock:
                rt.in_mine = False
                rt.state = "HUB"
                rt.state_detail = "主城大厅"
            if (rt.want_running or acc.get("enabled")) and acc.get("auto_mine", True) and (now - rt.last_mine_ts >= 12.0):
                rt.last_mine_ts = now
                threading.Thread(target=self._run_auto_mine, args=(uname,), daemon=True).start()
            return

        # Otherwise we are in Mining Area (or away from Hub spawn)
        with rt.lock:
            rt.in_mine = True
            rt.state = "MINING"
            cap_str = f" | 灵魂空间 {soul_used}/{soul_max}" if soul_used is not None else ""
            rt.state_detail = f"矿区挂机中{cap_str}"

        # Scheduled Craft / Mail checks (only when enabled or want_running)
        if not (rt.want_running or acc.get("enabled")):
            return

        craft_cfg = cfg.get("craft") or {}
        c_mode = craft_cfg.get("mode", "manual")
        if c_mode == "interval":
            c_sec = max(60, int(craft_cfg.get("interval_minutes", 15) or 15) * 60)
            if rt.last_craft_ts == 0:
                rt.last_craft_ts = now
            elif now - rt.last_craft_ts >= c_sec:
                rt.last_craft_ts = now
                threading.Thread(target=self._run_bg_craft, args=(uname,), daemon=True).start()
                return
        elif c_mode == "threshold" and soul_used is not None:
            th = max(1, int(craft_cfg.get("threshold_slots", 25) or 25))
            if soul_used >= th and now - rt.last_craft_ts >= 60:
                rt.last_craft_ts = now
                threading.Thread(target=self._run_bg_craft, args=(uname,), daemon=True).start()
                return

        mail_cfg = cfg.get("mail") or {}
        m_mode = mail_cfg.get("auto_mode", "manual")
        if m_mode == "interval":
            m_sec = max(120, int(mail_cfg.get("interval_minutes", 30) or 30) * 60)
            if rt.last_mail_ts == 0:
                rt.last_mail_ts = now
            elif now - rt.last_mail_ts >= m_sec:
                rt.last_mail_ts = now
                threading.Thread(target=self._run_bg_mail, args=(uname,), daemon=True).start()
        elif m_mode == "threshold" and soul_used is not None:
            th = max(1, int(mail_cfg.get("threshold_slots", 35) or 35))
            if soul_used >= th and now - rt.last_mail_ts >= 120:
                rt.last_mail_ts = now
                threading.Thread(target=self._run_bg_mail, args=(uname,), daemon=True).start()

    def _run_lobby_to_main(self, username):
        try:
            self.lobby_to_main(username)
        except Exception as e:
            self.log(username, f"大厅传送主服失败: {e}", level="WARN")

    def _run_auto_mine(self, username):
        try:
            self.warp_to_mine(username)
        except Exception as e:
            self.log(username, f"自动传送矿区失败: {e}", level="WARN")

    def _run_bg_craft(self, username):
        try:
            self.craft_items(username)
        except Exception as e:
            self.log(username, f"自动合成失败: {e}", level="WARN")

    def _run_bg_mail(self, username):
        try:
            self.mail_items(username)
        except Exception as e:
            self.log(username, f"自动邮寄失败: {e}", level="WARN")

    # ------------------------------------------------------------------
    # Action 1: Lobby -> Main Server (Compass -> Leaves)
    # ------------------------------------------------------------------
    def lobby_to_main(self, username):
        rt = self.get_runtime(username)
        with rt.action_lock:
            pid, _ = self._resolve_target(username)
            with rt.lock:
                rt.state = "BUSY"
                rt.state_detail = "正在打开传送菜单进入主服..."
            self.log(username, "登录大厅：右键打开「自主菜单」...")
            self.mcp.run_actions(
                [
                    {"type": "close_container_window", "params": {}},
                    {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                    {
                        "type": "use_hotbar_item",
                        "params": {
                            "itemName": "自主菜单",
                            "matchMode": "CONTAINS",
                            "useMode": "RIGHT_CLICK",
                            "changeLocalSlot": False,
                            "count": "1",
                        },
                    },
                    {"type": "wait_until_gui_title", "params": {"title": "传送菜单", "timeoutTicks": 100, "timeoutSkipCount": 0}},
                    {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
                ],
                wait_ms=10000,
                pid=pid,
            )
            snap = self.mcp.snapshot(["gui"], include_nbt=False, pid=pid)
            gui = snap.get("gui") or {}
            title = strip_color(gui.get("title") or "")
            if "传送菜单" not in title:
                raise RuntimeError(f"未打开传送菜单，当前界面: {title or '无'}")
            leaf_slot = 13
            for s in gui.get("slots") or []:
                sid = int(s.get("slotId", -1))
                if 0 <= sid < 27:
                    item = s.get("item") or {}
                    reg = str(item.get("registry") or "")
                    if not item.get("empty") and ("leaves" in reg or "树叶" in strip_color(item.get("name") or "")):
                        leaf_slot = sid
                        break
            self.log(username, f"检测到「传送菜单」，点击树叶槽位 #{leaf_slot} 传送至主服...")
            self.mcp.run_actions(
                [
                    {
                        "type": "window_click",
                        "params": {
                            "locatorMode": "DIRECT_SLOT",
                            "slot": str(leaf_slot),
                            "windowId": "-1",
                            "button": "0",
                            "clickType": "PICKUP",
                        },
                    },
                    {"type": "delay", "params": {"ticks": "30", "normalizeDelayTo20Tps": True}},
                ],
                wait_ms=8000,
                pid=pid,
            )
            return {"ok": True, "slot": leaf_slot}

    # ------------------------------------------------------------------
    # Action 2: Main Server -> Warp to Mine (/menu -> 艾尔莉雅矿区 -> 矿区)
    # ------------------------------------------------------------------
    def warp_to_mine(self, username):
        rt = self.get_runtime(username)
        with rt.action_lock:
            pid, _ = self._resolve_target(username)
            with rt.lock:
                rt.state = "BUSY"
                rt.state_detail = "正在传送至矿区..."

            for attempt in range(1, 4):
                before_snap = self.mcp.snapshot(["player"], pid=pid)
                before_pos = (before_snap.get("player") or {}).get("pos")
                chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
                after_id = chat_before.get("nextAfterId")
                conn_id = chat_before.get("connectionId")

                self.log(username, f"执行传送矿区（第 {attempt}/3 次）：/menu → 艾尔莉雅矿区 → 矿区")
                self.mcp.run_actions(
                    [
                        {"type": "close_container_window", "params": {}},
                        {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                        {"type": "command", "params": {"command": "/menu"}},
                        {"type": "wait_until_gui_title", "params": {"title": "自助菜单", "timeoutTicks": 120, "timeoutSkipCount": 0}},
                        {"type": "delay", "params": {"ticks": "8", "normalizeDelayTo20Tps": True}},
                        {
                            "type": "window_click",
                            "params": {
                                "locatorMode": "ITEM_TEXT",
                                "locatorText": "艾尔莉雅矿区",
                                "locatorMatchMode": "CONTAINS",
                                "windowId": "-1",
                                "button": "0",
                                "clickType": "PICKUP",
                            },
                        },
                        {"type": "wait_until_gui_title", "params": {"title": "矿区", "timeoutTicks": 120, "timeoutSkipCount": 0}},
                        {"type": "delay", "params": {"ticks": "8", "normalizeDelayTo20Tps": True}},
                        {
                            "type": "window_click",
                            "params": {
                                "locatorMode": "DIRECT_SLOT",
                                "slot": "4",
                                "windowId": "-1",
                                "button": "0",
                                "clickType": "PICKUP",
                            },
                        },
                    ],
                    wait_ms=15000,
                    pid=pid,
                )

                # Confirm teleport within ~8s (multi-line 矿区空闲线路 may transfer sub-server)
                arrived = False
                apos = None
                for _ in range(20):
                    time.sleep(0.4)
                    try:
                        after_snap = self.mcp.snapshot(["player", "gui"], pid=pid)
                    except Exception:
                        continue
                    p = after_snap.get("player") or {}
                    apos = p.get("pos")
                    # Confirm teleport: Mining Area is at Y >= 50 (65 on multi-line / 151 on classic) or moved > 12 blocks
                    if apos and (apos[1] >= 50.0):
                        arrived = True
                        break
                    if before_pos and apos:
                        dist = sum((apos[i] - before_pos[i]) ** 2 for i in range(3)) ** 0.5
                        if dist > 12.0:
                            arrived = True
                            break

                if arrived:
                    with rt.lock:
                        rt.in_mine = True
                        rt.last_mine_ts = time.time()
                        rt.state = "MINING"
                        rt.state_detail = "已到达矿区挂机"
                    self.log(username, f"已成功传送至矿区！当前坐标: {[round(x, 1) for x in apos]}")
                    return {"ok": True, "pos": apos}

                # Check chat for cooldown / error
                c_after = self.mcp.chat(limit=10, after_id=after_id, connection_id=conn_id, stream="received", pid=pid)
                msgs = " | ".join(strip_color(m.get("text", "")) for m in (c_after.get("messages") or []))
                if "冷却" in msgs or "稍后" in msgs:
                    self.log(username, f"矿区传送冷却中，等待 3 秒重试... ({msgs[:80]})", level="WARN")
                    time.sleep(3.0)
                else:
                    self.log(username, "未检测到坐标变化，准备重试传送矿区...", level="WARN")
                    time.sleep(1.5)

            raise RuntimeError("连续 3 次传送矿区未确认到点")

    # ------------------------------------------------------------------
    # Action 3: Custom Craft (/hc -> Ender Chest / Emerald Block)
    # ------------------------------------------------------------------
    def craft_items(self, username, override_cfg=None):
        rt = self.get_runtime(username)
        with rt.action_lock:
            return self._craft_items_locked(username, rt, override_cfg=override_cfg)

    def _craft_items_locked(self, username, rt, override_cfg=None):
        pid, _ = self._resolve_target(username)
        cfg = self.config_store.get()
        c_cfg = dict(cfg.get("craft") or {})
        if override_cfg:
            c_cfg.update(override_cfg)

        craft_soul = bool(c_cfg.get("craft_soul_space", True))
        craft_inv = bool(c_cfg.get("craft_inventory", False))
        clicks = max(1, min(20, int(c_cfg.get("click_times", 3) or 1)))
        interval_ticks = max(4, int(round((int(c_cfg.get("click_interval_ms", 600) or 600)) / 50.0)))

        if not craft_soul and not craft_inv:
            raise ValueError("请至少勾选「灵魂空间合成」或「背包一键合成」之一")

        with rt.lock:
            rt.state = "BUSY"
            rt.state_detail = "正在执行 /hc 合成..."

        chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
        after_id = chat_before.get("nextAfterId")
        conn_id = chat_before.get("connectionId")

        actions = [
            {"type": "close_container_window", "params": {}},
            {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
            {"type": "command", "params": {"command": "/hc"}},
            {"type": "wait_until_gui_title", "params": {"title": "原初之石合成", "timeoutTicks": 120, "timeoutSkipCount": 0}},
            {"type": "delay", "params": {"ticks": "8", "normalizeDelayTo20Tps": True}},
        ]
        for _ in range(clicks):
            if craft_soul:
                actions.append(
                    {
                        "type": "window_click",
                        "params": {
                            "locatorMode": "DIRECT_SLOT",
                            "slot": "21",
                            "windowId": "-1",
                            "button": "0",
                            "clickType": "PICKUP",
                        },
                    }
                )
                actions.append({"type": "delay", "params": {"ticks": str(interval_ticks), "normalizeDelayTo20Tps": True}})
            if craft_inv:
                actions.append(
                    {
                        "type": "window_click",
                        "params": {
                            "locatorMode": "DIRECT_SLOT",
                            "slot": "23",
                            "windowId": "-1",
                            "button": "0",
                            "clickType": "PICKUP",
                        },
                    }
                )
                actions.append({"type": "delay", "params": {"ticks": str(interval_ticks), "normalizeDelayTo20Tps": True}})
        actions.append({"type": "close_container_window", "params": {}})

        self.log(
            username,
            f"开始合成：灵魂空间={craft_soul}, 背包一键={craft_inv}, 轮数={clicks}",
        )
        self.mcp.run_actions(actions, wait_ms=22000, pid=pid)
        time.sleep(0.5)
        c_after = self.mcp.chat(limit=15, after_id=after_id, connection_id=conn_id, stream="received", pid=pid)
        replies = [strip_color(m.get("text", "")) for m in (c_after.get("messages") or []) if "合成" in str(m.get("text", "")) or "原初" in str(m.get("text", "")) or "宝石" in str(m.get("text", ""))]
        with rt.lock:
            rt.last_craft_ts = time.time()
            rt.state = "MINING" if rt.in_mine else "HUB"
            rt.state_detail = "合成完成"
        summary = " ; ".join(replies[-3:]) if replies else "已点击合成按钮"
        self.log(username, f"合成完成：{summary}")
        return {"ok": True, "replies": replies}

    # ------------------------------------------------------------------
    # Helper: Open Soul Space & Iterate Pages
    # ------------------------------------------------------------------
    def _open_soul_space(self, pid):
        self.mcp.run_actions(
            [
                {"type": "close_container_window", "params": {}},
                {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                {
                    "type": "use_hotbar_item",
                    "params": {
                        "itemName": "灵魂空间",
                        "matchMode": "CONTAINS",
                        "useMode": "RIGHT_CLICK",
                        "changeLocalSlot": False,
                        "count": "1",
                    },
                },
                {"type": "delay", "params": {"ticks": "14", "normalizeDelayTo20Tps": True}},
            ],
            wait_ms=8000,
            pid=pid,
        )
        for _ in range(8):
            snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
            gui = snap.get("gui") or {}
            if gui.get("open") and gui.get("windowId", 0) != 0 and len(gui.get("slots") or []) >= 81:
                return gui
            time.sleep(0.3)
        raise RuntimeError("打开「灵魂空间」失败（未检测到灵魂空间容器窗口）")

    def _parse_soul_page_items(self, gui, page_num, mail_cfg):
        items = []
        item_kws = mail_cfg.get("item_keywords") or []
        lore_kws = mail_cfg.get("lore_keywords") or []
        protect_kws = mail_cfg.get("protect_keywords") or []
        for s in gui.get("slots") or []:
            sid = int(s.get("slotId", -1))
            if sid < 0 or sid >= 45:
                continue
            item = s.get("item") or {}
            if item.get("empty"):
                continue
            cname = strip_color(item.get("name") or "")
            if "解锁需求不足" in cname:
                continue
            reg = str(item.get("registry") or "")
            nbt = str(item.get("nbt") or "")
            lore_lines = extract_lore_lines(nbt)
            lore_text = " | ".join(lore_lines)
            qty = int(item.get("count", 1) or 1)
            qm = LORE_QTY_RE.search(lore_text)
            if qm:
                qty = max(qty, int(qm.group(1)))
            prot = _is_protected(cname, reg, protect_kws)
            matched = (not prot) and _matches_keywords(cname, lore_text, item_kws, lore_kws)
            items.append(
                {
                    "source": "灵魂空间",
                    "page": page_num,
                    "slot": sid,
                    "name": cname,
                    "registry": reg,
                    "count": qty,
                    "lore": lore_text,
                    "protected": prot,
                    "matched": matched,
                }
            )
        return items

    # ------------------------------------------------------------------
    # Action 4: Scan Soul Space + Inventory
    # ------------------------------------------------------------------
    def scan_items(self, username):
        rt = self.get_runtime(username)
        with rt.action_lock:
            pid, _ = self._resolve_target(username)
            cfg = self.config_store.get()
            mail_cfg = cfg.get("mail") or {}
            item_kws = mail_cfg.get("item_keywords") or []
            lore_kws = mail_cfg.get("lore_keywords") or []
            protect_kws = mail_cfg.get("protect_keywords") or []

            with rt.lock:
                rt.state = "BUSY"
                rt.state_detail = "正在检索灵魂空间与背包..."

            results = []
            # 1) Scan player inventory first
            inv_snap = self.mcp.snapshot(["inventory"], include_nbt=True, pid=pid)
            for s in inv_snap.get("inventory") or []:
                slot_idx = int(s.get("slot", -1))
                if slot_idx < 0 or slot_idx > 35:
                    continue
                item = s.get("item") or {}
                if item.get("empty"):
                    continue
                cname = strip_color(item.get("name") or "")
                reg = str(item.get("registry") or "")
                lore_lines = extract_lore_lines(item.get("nbt") or "")
                lore_text = " | ".join(lore_lines)
                prot = _is_protected(cname, reg, protect_kws)
                matched = (not prot) and _matches_keywords(cname, lore_text, item_kws, lore_kws)
                results.append(
                    {
                        "source": "背包",
                        "page": 1,
                        "slot": slot_idx,
                        "name": cname,
                        "registry": reg,
                        "count": int(item.get("count", 1) or 1),
                        "lore": lore_text,
                        "protected": prot,
                        "matched": matched,
                    }
                )

            # 2) Scan Soul Space pages
            try:
                gui = self._open_soul_space(pid)
                seen_fp = set()
                for page in range(1, 10):
                    fp = gui.get("fingerprint") or ""
                    if fp and fp in seen_fp:
                        break
                    seen_fp.add(fp)
                    page_items = self._parse_soul_page_items(gui, page, mail_cfg)
                    results.extend(page_items)
                    # Only turn page if current page is full (45 unlocked slots filled)
                    if len(page_items) < 45:
                        break
                    self.mcp.run_actions(
                        [
                            {
                                "type": "window_click",
                                "params": {
                                    "locatorMode": "DIRECT_SLOT",
                                    "slot": "80",
                                    "windowId": "-1",
                                    "button": "0",
                                    "clickType": "PICKUP",
                                },
                            },
                            {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
                        ],
                        wait_ms=5000,
                        pid=pid,
                    )
                    gui = (self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)).get("gui") or {}
            finally:
                try:
                    self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=3000, pid=pid)
                except Exception:
                    pass

            with rt.lock:
                rt.last_scan = results
                rt.last_scan_ts = time.time()
                rt.state = "MINING" if rt.in_mine else "HUB"
                rt.state_detail = f"检索完成：{len(results)} 项物品"

            self.log(username, f"检索完成：灵魂空间+背包共发现 {len(results)} 项物品（命中待寄 {sum(1 for r in results if r['matched'])} 项）")
            return {"ok": True, "items": results}

    # ------------------------------------------------------------------
    # Action 5: Retrieve from Soul Space + Mail to Recipient
    # ------------------------------------------------------------------
    def _open_mail_compose(self, pid, username):
        self.mcp.run_actions(
            [
                {"type": "close_container_window", "params": {}},
                {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                {"type": "command", "params": {"command": "/menu"}},
                {"type": "wait_until_gui_title", "params": {"title": "自助菜单", "timeoutTicks": 120, "timeoutSkipCount": 0}},
                {"type": "delay", "params": {"ticks": "8", "normalizeDelayTo20Tps": True}},
                {
                    "type": "window_click",
                    "params": {
                        "locatorMode": "ITEM_TEXT",
                        "locatorText": "邮箱",
                        "locatorMatchMode": "CONTAINS",
                        "windowId": "-1",
                        "button": "0",
                        "clickType": "PICKUP",
                    },
                },
                {"type": "delay", "params": {"ticks": "18", "normalizeDelayTo20Tps": True}},
            ],
            wait_ms=12000,
            pid=pid,
        )

        # Release any stale DragonCore observation, then inspect Mail Inbox
        try:
            self.mcp.dragoncore("release", pid=pid)
        except Exception:
            pass

        inbox = None
        new_mail_btn = None
        for _ in range(8):
            inbox = self.mcp.dragoncore("inspect", pid=pid)
            for c in inbox.get("components") or []:
                if c.get("name") == "new_mail_texture":
                    new_mail_btn = c
                    break
            if new_mail_btn and inbox.get("token"):
                break
            time.sleep(0.35)

        if not new_mail_btn or not inbox.get("token"):
            try:
                self.mcp.dragoncore("release", pid=pid)
            except Exception:
                pass
            raise RuntimeError("未能识别 DragonCore 邮箱主界面（「我要寄件」按钮未出现）")

        cx = int(round(float(new_mail_btn["XPos"]) + float(new_mail_btn["Width"]) / 2.0))
        cy = int(round(float(new_mail_btn["YPos"]) + float(new_mail_btn["Height"]) / 2.0))
        tok = inbox["token"]
        try:
            r1 = self.mcp.dragoncore("pointer", pid=pid, expectedToken=tok, x=cx, y=cy, phase="move", button=0)
            tok = r1.get("token") or tok
            r2 = self.mcp.dragoncore("pointer", pid=pid, expectedToken=tok, x=cx, y=cy, phase="press", button=0)
            tok2 = r2.get("token")
            if tok2:
                try:
                    self.mcp.dragoncore("pointer", pid=pid, expectedToken=tok2, x=cx, y=cy, phase="release", button=0)
                except Exception:
                    pass
        finally:
            try:
                self.mcp.dragoncore("release", pid=pid)
            except Exception:
                pass

        # Wait for 90-slot Mail Compose backing container
        for _ in range(12):
            time.sleep(0.35)
            snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
            gui = snap.get("gui") or {}
            slots = gui.get("slots") or []
            if gui.get("open") and len(slots) >= 90:
                slot18 = next((s for s in slots if s.get("slotId") == 18), None)
                slot51 = next((s for s in slots if s.get("slotId") == 51), None)
                n18 = strip_color((slot18.get("item") or {}).get("name") or "") if slot18 else ""
                n51 = strip_color((slot51.get("item") or {}).get("name") or "") if slot51 else ""
                if "收件人" in n18 and "确认发送" in n51:
                    return gui
        raise RuntimeError("点击「我要寄件」后未进入写邮件界面")

    def _set_mail_chat_field(self, pid, slot_id, value, expect_prompt_kw, verify_field_kw):
        chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
        after_id = chat_before.get("nextAfterId")
        conn_id = chat_before.get("connectionId")

        self.mcp.run_actions(
            [
                {
                    "type": "window_click",
                    "params": {
                        "locatorMode": "DIRECT_SLOT",
                        "slot": str(slot_id),
                        "windowId": "-1",
                        "button": "0",
                        "clickType": "PICKUP",
                    },
                }
            ],
            wait_ms=5000,
            pid=pid,
        )

        # Wait for server chat prompt
        prompted = False
        for _ in range(12):
            time.sleep(0.3)
            c_now = self.mcp.chat(limit=15, after_id=after_id, connection_id=conn_id, stream="received", pid=pid)
            for m in c_now.get("messages") or []:
                if expect_prompt_kw in strip_color(m.get("text") or ""):
                    prompted = True
                    break
            if prompted:
                break
        if not prompted:
            raise RuntimeError(f"点击槽位 {slot_id} 后未收到聊天栏输入提示 ({expect_prompt_kw})")

        # Send plain chat text
        self.mcp.run_actions([{"type": "command", "params": {"command": str(value)}}], wait_ms=5000, pid=pid)

        # Wait for Mail Compose container to reopen and verify slot updated
        for _ in range(12):
            time.sleep(0.35)
            snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
            gui = snap.get("gui") or {}
            slots = gui.get("slots") or []
            if gui.get("open") and len(slots) >= 90:
                target_slot = next((s for s in slots if s.get("slotId") == slot_id), None)
                name = strip_color((target_slot.get("item") or {}).get("name") or "") if target_slot else ""
                if verify_field_kw in name and str(value).lower() in name.lower():
                    return gui
        raise RuntimeError(f"设置{verify_field_kw}为「{value}」后未校验成功")

    def _set_mail_body(self, pid, body_text="ok"):
        """Click Slot 20 (编辑正文) -> right-click 编辑邮件正文 book -> type text -> click 完成 -> wait Compose reopen."""
        text_to_type = "".join(ch for ch in str(body_text or "ok") if 32 <= ord(ch) <= 126).strip() or "ok"
        self.mcp.run_actions(
            [
                {
                    "type": "window_click",
                    "params": {
                        "locatorMode": "DIRECT_SLOT",
                        "slot": "20",
                        "windowId": "-1",
                        "button": "0",
                        "clickType": "PICKUP",
                    },
                },
                {"type": "delay", "params": {"ticks": "14", "normalizeDelayTo20Tps": True}},
            ],
            wait_ms=6000,
            pid=pid,
        )

        # Wait for 编辑邮件正文 writable_book to appear in inventory
        book_in_hotbar = True
        found_book = False
        for _ in range(10):
            inv_snap = self.mcp.snapshot(["inventory"], include_nbt=False, pid=pid)
            for s in inv_snap.get("inventory") or []:
                item = s.get("item") or {}
                if not item.get("empty") and item.get("registry") == "minecraft:writable_book" and "编辑邮件正文" in strip_color(item.get("name") or ""):
                    found_book = True
                    book_in_hotbar = 0 <= int(s.get("slot", 99)) <= 8
                    break
            if found_book:
                break
            time.sleep(0.3)
        if not found_book:
            raise RuntimeError("点击「编辑正文」后背包中未收到「编辑邮件正文」书本")

        # Close pause menu if window was unfocused, then right-click the book
        try:
            self.mcp.gui("close", pid=pid)
        except Exception:
            pass
        time.sleep(0.15)
        if book_in_hotbar:
            use_act = {
                "type": "use_hotbar_item",
                "params": {
                    "itemName": "编辑邮件正文",
                    "matchMode": "CONTAINS",
                    "useMode": "RIGHT_CLICK",
                    "changeLocalSlot": True,
                    "count": "1",
                },
            }
        else:
            use_act = {
                "type": "silentuse",
                "params": {"item": "编辑邮件正文", "tempslot": "8", "switchDelayTicks": "2", "useDelayTicks": "2", "switchBackDelayTicks": "2"},
            }
        self.mcp.run_actions(
            [use_act, {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}}],
            wait_ms=8000,
            pid=pid,
        )

        # Wait for GuiScreenBook
        book_gui = None
        for _ in range(10):
            g = self.mcp.gui("inspect", pid=pid)
            if "GuiScreenBook" in str(g.get("screenClass") or ""):
                book_gui = g
                break
            time.sleep(0.3)
        if not book_gui:
            raise RuntimeError("右键「编辑邮件正文」后未打开书本编辑界面")

        for ch in text_to_type:
            kc = LWJGL_KEYS.get(ch.lower(), 0)
            self.mcp.gui("key", pid=pid, key=ch, character=ch, keyCode=kc)
            time.sleep(0.04)

        done_btn = next(
            (
                e
                for e in (book_gui.get("elements") or [])
                if e.get("controlType") == "button" and ("完成" in str(e.get("text") or "") or "Done" in str(e.get("text") or ""))
            ),
            None,
        )
        if not done_btn:
            raise RuntimeError("书本编辑界面中未找到「完成」按钮")
        self.mcp.gui("click", pid=pid, target=done_btn["path"], button="LEFT")

        # Wait for 90-slot Mail Compose container to automatically reopen
        for _ in range(14):
            time.sleep(0.35)
            snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
            gui = snap.get("gui") or {}
            slots = gui.get("slots") or []
            if gui.get("open") and len(slots) >= 90:
                return gui
        raise RuntimeError("点击书本「完成」后未自动返回写邮件界面")

    def _pull_matching_from_soul_space(self, pid, username, mail_cfg, selected_names=None):
        item_kws = mail_cfg.get("item_keywords") or []
        lore_kws = mail_cfg.get("lore_keywords") or []
        protect_kws = mail_cfg.get("protect_keywords") or []

        # Count empty inventory slots (0..35)
        inv_snap = self.mcp.snapshot(["inventory"], pid=pid)
        empty_slots = sum(
            1 for s in (inv_snap.get("inventory") or []) if 0 <= int(s.get("slot", -1)) <= 35 and (s.get("item") or {}).get("empty")
        )
        if empty_slots <= 1:
            return 0, True  # inventory full

        pulled = 0
        more_left = False
        gui = self._open_soul_space(pid)
        try:
            seen_fp = set()
            for page in range(1, 10):
                fp = gui.get("fingerprint") or ""
                if fp and fp in seen_fp:
                    break
                seen_fp.add(fp)

                # Keep pulling matching items on current page while inventory has free slots
                for _round in range(45):
                    snap = self.mcp.snapshot(["gui", "inventory"], include_nbt=True, pid=pid)
                    gui = snap.get("gui") or {}
                    inv = snap.get("inventory") or []
                    empty_slots = sum(
                        1 for s in inv if 0 <= int(s.get("slot", -1)) <= 35 and (s.get("item") or {}).get("empty")
                    )
                    if empty_slots <= 1:
                        more_left = True
                        break
                    # Find first matching slot in 0..44
                    target_sid = None
                    for s in gui.get("slots") or []:
                        sid = int(s.get("slotId", -1))
                        if sid < 0 or sid >= 45:
                            continue
                        item = s.get("item") or {}
                        if item.get("empty"):
                            continue
                        cname = strip_color(item.get("name") or "")
                        if "解锁需求不足" in cname:
                            continue
                        reg = str(item.get("registry") or "")
                        lore_text = " | ".join(extract_lore_lines(item.get("nbt") or ""))
                        if _is_protected(cname, reg, protect_kws):
                            continue
                        if _matches_keywords(cname, lore_text, item_kws, lore_kws, selected_names=selected_names):
                            target_sid = sid
                            break
                    if target_sid is None:
                        break
                    # SHIFT+LEFT (QUICK_MOVE) extracts all of that stack from Soul Space to inventory
                    self.mcp.run_actions(
                        [
                            {
                                "type": "window_click",
                                "params": {
                                    "locatorMode": "DIRECT_SLOT",
                                    "slot": str(target_sid),
                                    "windowId": "-1",
                                    "button": "0",
                                    "clickType": "QUICK_MOVE",
                                },
                            },
                            {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                        ],
                        wait_ms=5000,
                        pid=pid,
                    )
                    pulled += 1

                if more_left:
                    break
                # Check if page still has 45 items (might have more pages)
                non_empty_count = sum(
                    1
                    for s in (gui.get("slots") or [])
                    if 0 <= int(s.get("slotId", -1)) < 45
                    and not (s.get("item") or {}).get("empty")
                    and "解锁需求不足" not in strip_color((s.get("item") or {}).get("name") or "")
                )
                if non_empty_count < 45:
                    break
                self.mcp.run_actions(
                    [
                        {
                            "type": "window_click",
                            "params": {
                                "locatorMode": "DIRECT_SLOT",
                                "slot": "80",
                                "windowId": "-1",
                                "button": "0",
                                "clickType": "PICKUP",
                            },
                        },
                        {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
                    ],
                    wait_ms=5000,
                    pid=pid,
                )
                gui = (self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)).get("gui") or {}
        finally:
            try:
                self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=3000, pid=pid)
            except Exception:
                pass

        if pulled > 0:
            self.log(username, f"已从灵魂空间取出 {pulled} 格待寄物品到背包")
        return pulled, more_left

    def mail_items(self, username, override_cfg=None, selected_names=None):
        rt = self.get_runtime(username)
        with rt.action_lock:
            pid, _ = self._resolve_target(username)
            cfg = self.config_store.get()
            acc = self.config_store.get_account(username) or {}
            mail_cfg = dict(cfg.get("mail") or {})
            if override_cfg:
                mail_cfg.update(override_cfg)

            recipient = (
                str(mail_cfg.get("recipient") or "").strip()
                if override_cfg and override_cfg.get("recipient")
                else (str(acc.get("recipient_override") or "").strip() or str(mail_cfg.get("recipient") or "").strip())
            )
            if not recipient:
                raise ValueError("未设置收件人！请先在右侧「邮寄与检索」中输入收件人账号名")
            if recipient.lower() == username.lower():
                raise ValueError(f"收件人不能与发件账号相同 ({username})")

            subject = str(mail_cfg.get("subject") or "矿区挂机物品").strip() or "矿区挂机物品"
            body_text = str(mail_cfg.get("body") or "ok").strip() or "ok"
            item_kws = mail_cfg.get("item_keywords") or []
            lore_kws = mail_cfg.get("lore_keywords") or []
            protect_kws = mail_cfg.get("protect_keywords") or []
            scan_soul = bool(mail_cfg.get("scan_soul_space", True))
            scan_inv = bool(mail_cfg.get("scan_inventory", True))
            max_batches = max(1, min(15, int(mail_cfg.get("max_batches", 5) or 5)))
            sel_set = set(selected_names) if selected_names else None

            # Optional pre-craft
            if mail_cfg.get("craft_before_mail"):
                self._craft_items_locked(username, rt)

            with rt.lock:
                rt.state = "BUSY"
                rt.state_detail = f"正在检索并寄件给 {recipient}..."

            sent_batches = 0
            total_stacks_sent = 0

            for batch in range(1, max_batches + 1):
                more_in_soul = False
                if scan_soul:
                    _, more_in_soul = self._pull_matching_from_soul_space(
                        pid, username, mail_cfg, selected_names=sel_set
                    )

                # Check if player inventory now has matching items
                inv_snap = self.mcp.snapshot(["inventory"], include_nbt=True, pid=pid)
                matching_inv = []
                for s in inv_snap.get("inventory") or []:
                    slot_idx = int(s.get("slot", -1))
                    if slot_idx < 0 or slot_idx > 35:
                        continue
                    item = s.get("item") or {}
                    if item.get("empty"):
                        continue
                    cname = strip_color(item.get("name") or "")
                    reg = str(item.get("registry") or "")
                    lore_text = " | ".join(extract_lore_lines(item.get("nbt") or ""))
                    if _is_protected(cname, reg, protect_kws):
                        continue
                    if not scan_inv and not scan_soul:
                        continue
                    if _matches_keywords(cname, lore_text, item_kws, lore_kws, selected_names=sel_set):
                        matching_inv.append((slot_idx, cname, int(item.get("count", 1) or 1)))

                if not matching_inv:
                    if sent_batches == 0:
                        self.log(username, "灵魂空间与背包中未找到符合条件的待寄物品，无需寄件")
                    break

                self.log(username, f"第 {batch} 封邮件：发现 {len(matching_inv)} 组待寄物品，打开邮箱寄给 {recipient}...")
                gui = self._open_mail_compose(pid, username)
                try:
                    # 1) Set Body first via Slot 20 -> GuiScreenBook -> 完成 (reopens Compose cleanly)
                    gui = self._set_mail_body(pid, body_text)
                    # 2) Set Recipient via Slot 18
                    gui = self._set_mail_chat_field(pid, 18, recipient, "收件人", "收件人")
                    # 3) Set Subject via Slot 19 (required by server!)
                    gui = self._set_mail_chat_field(pid, 19, subject, "标题", "标题")

                    # 3) Move up to 18 matching stacks from container slots 54..89 to attachment slots 0..17
                    attached_count = 0
                    for _step in range(18):
                        snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
                        gui = snap.get("gui") or {}
                        slots = gui.get("slots") or []
                        empty_attach = [
                            int(s["slotId"]) for s in slots if 0 <= int(s.get("slotId", -1)) < 18 and (s.get("item") or {}).get("empty")
                        ]
                        if not empty_attach:
                            break
                        src_slot = None
                        for s in slots:
                            sid = int(s.get("slotId", -1))
                            if sid < 54 or sid > 89:
                                continue
                            item = s.get("item") or {}
                            if item.get("empty"):
                                continue
                            cname = strip_color(item.get("name") or "")
                            reg = str(item.get("registry") or "")
                            lore_text = " | ".join(extract_lore_lines(item.get("nbt") or ""))
                            if _is_protected(cname, reg, protect_kws):
                                continue
                            if _matches_keywords(cname, lore_text, item_kws, lore_kws, selected_names=sel_set):
                                src_slot = sid
                                break
                        if src_slot is None:
                            break

                        dst_slot = empty_attach[0]
                        # Explicit PICKUP -> PICKUP guarantees exact landing in attachment slots 0..17
                        self.mcp.run_actions(
                            [
                                {
                                    "type": "window_click",
                                    "params": {
                                        "locatorMode": "DIRECT_SLOT",
                                        "slot": str(src_slot),
                                        "windowId": "-1",
                                        "button": "0",
                                        "clickType": "PICKUP",
                                    },
                                },
                                {"type": "delay", "params": {"ticks": "4", "normalizeDelayTo20Tps": True}},
                                {
                                    "type": "window_click",
                                    "params": {
                                        "locatorMode": "DIRECT_SLOT",
                                        "slot": str(dst_slot),
                                        "windowId": "-1",
                                        "button": "0",
                                        "clickType": "PICKUP",
                                    },
                                },
                                {"type": "delay", "params": {"ticks": "4", "normalizeDelayTo20Tps": True}},
                            ],
                            wait_ms=5000,
                            pid=pid,
                        )
                        attached_count += 1

                    # 4) Verify recipient & attachments before pressing Confirm Send (Slot 51)
                    verify_snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
                    v_slots = (verify_snap.get("gui") or {}).get("slots") or []
                    v_slot18 = next((s for s in v_slots if s.get("slotId") == 18), None)
                    v_rcpt = strip_color((v_slot18.get("item") or {}).get("name") or "") if v_slot18 else ""
                    real_attached = sum(
                        1 for s in v_slots if 0 <= int(s.get("slotId", -1)) < 18 and not (s.get("item") or {}).get("empty")
                    )
                    if recipient.lower() not in v_rcpt.lower():
                        raise RuntimeError(f"发送前二次校验失败：收件人槽位为「{v_rcpt}」，期望「{recipient}」")
                    if real_attached <= 0:
                        raise RuntimeError("发送前校验失败：邮件附件栏为空")

                    chat_before_send = self.mcp.chat(limit=1, stream="received", pid=pid)
                    s_after = chat_before_send.get("nextAfterId")
                    s_conn = chat_before_send.get("connectionId")

                    self.mcp.run_actions(
                        [
                            {
                                "type": "window_click",
                                "params": {
                                    "locatorMode": "DIRECT_SLOT",
                                    "slot": "51",
                                    "windowId": "-1",
                                    "button": "0",
                                    "clickType": "PICKUP",
                                },
                            },
                            {"type": "delay", "params": {"ticks": "20", "normalizeDelayTo20Tps": True}},
                        ],
                        wait_ms=8000,
                        pid=pid,
                    )
                    c_res = self.mcp.chat(limit=15, after_id=s_after, connection_id=s_conn, stream="received", pid=pid)
                    reply_list = [
                        strip_color(m.get("text", ""))
                        for m in (c_res.get("messages") or [])
                        if any(k in str(m.get("text", "")) for k in ("邮件", "寄", "发送", "成功", "失败", "不足", "收件", "请完整填写"))
                    ]
                    reply_txt = " | ".join(reply_list)
                    if any(err_k in reply_txt for err_k in ("请完整填写", "失败", "不足", "不存在", "无法")):
                        raise RuntimeError(f"服务端拒绝发送邮件: {reply_txt}")
                    sent_batches += 1
                    total_stacks_sent += real_attached
                    self.log(
                        username,
                        f"第 {batch} 封邮件已寄出给 {recipient}（附件 {real_attached} 组）{(' -> ' + reply_txt) if reply_txt else ''}",
                    )
                except Exception:
                    # Safety: refund attachments via Slot 53 before closing on any error
                    try:
                        self.mcp.run_actions(
                            [
                                {
                                    "type": "window_click",
                                    "params": {
                                        "locatorMode": "DIRECT_SLOT",
                                        "slot": "53",
                                        "windowId": "-1",
                                        "button": "0",
                                        "clickType": "PICKUP",
                                    },
                                },
                                {"type": "delay", "params": {"ticks": "8", "normalizeDelayTo20Tps": True}},
                                {"type": "close_container_window", "params": {}},
                            ],
                            wait_ms=5000,
                            pid=pid,
                        )
                    except Exception:
                        pass
                    raise
                finally:
                    try:
                        self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=3000, pid=pid)
                    except Exception:
                        pass

                # Stop if no remaining items in inventory and nothing left in Soul Space
                if len(matching_inv) <= 18 and not more_in_soul:
                    break

            with rt.lock:
                rt.last_mail_ts = time.time()
                rt.state = "MINING" if rt.in_mine else "HUB"
                rt.state_detail = f"已寄出 {sent_batches} 封 ({total_stacks_sent} 组)" if sent_batches else "无待寄物品"

            return {
                "ok": True,
                "recipient": recipient,
                "batches": sent_batches,
                "stacks_sent": total_stacks_sent,
            }
