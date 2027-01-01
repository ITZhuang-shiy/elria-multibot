import collections
import concurrent.futures
import json
import pathlib
import re
import socket
import threading
import time

from mcp_client import McpError

APP_DIR = pathlib.Path(__file__).resolve().parent
ONLINE_STATS_PATH = APP_DIR / "online_stats.json"

COLOR_RE = re.compile(r"§.")
SOUL_CAP_RE = re.compile(r"容量[:：]\s*(\d+)\s*/\s*(\d+)")
LORE_QTY_RE = re.compile(r"数量[:：]\s*(\d+)")
ONLINE_TODAY_RE = re.compile(r"今日在线[:：]\s*(\d+)\s*分钟")
PURITY_STARS_RE = re.compile(r"纯度[:：]\s*([✪★✦☆⭐]+)")
NUM_LEVEL_RE = re.compile(r"(\d+)\s*[星级]")
DAILY_REWARD_FALLBACK_SLOTS = [20, 22, 24, 29, 31, 33, 38, 40, 42]


def today_str():
    return time.strftime("%Y-%m-%d")


def compute_restart_interval_hours(active_count, restart_cfg=None):
    """Compute effective rolling-restart cycle (hours) from online/enabled account count.
    - fixed mode: uses fixed_hours directly.
    - adaptive mode: few accounts (<=5) use few_accounts_hours (default 12h),
      many accounts (>=20) accelerate to many_accounts_hours (default 4h),
      linearly interpolated in between.
    """
    rc = restart_cfg or {}
    mode = str(rc.get("mode") or "adaptive").strip().lower()
    if mode == "fixed":
        return round(max(0.5, float(rc.get("fixed_hours", 6.0) or 6.0)), 1)
    few_h = max(1.0, float(rc.get("few_accounts_hours", 12.0) or 12.0))
    many_h = max(0.5, min(few_h, float(rc.get("many_accounts_hours", 4.0) or 4.0)))
    n = max(1, int(active_count or 1))
    if n <= 5:
        return round(few_h, 1)
    if n >= 20:
        return round(many_h, 1)
    ratio = (n - 5) / 15.0
    return round(few_h - (few_h - many_h) * ratio, 1)


def parse_stone_level(clean_name, lore_lines):
    """Parse 原初之石 level (1..N) from purity stars (纯度:✪✪✪✪ -> 4) or numeric N星/N级."""
    joined = " ".join([clean_name or ""] + list(lore_lines or []))
    for line in lore_lines or []:
        m = PURITY_STARS_RE.search(line)
        if m:
            return len(m.group(1))
    # Fallback: count star symbols on any line containing 纯度
    for line in lore_lines or []:
        if "纯度" in line:
            cnt = sum(1 for ch in line if ch in "✪★✦☆⭐")
            if cnt > 0:
                return cnt
    m2 = NUM_LEVEL_RE.search(joined)
    if m2:
        return int(m2.group(1))
    return 0


def parse_stone_qty(lore_lines, fallback_count=1):
    for line in lore_lines or []:
        m = LORE_QTY_RE.search(line)
        if m:
            return int(m.group(1))
    return max(1, int(fallback_count or 1))


def plan_safe_craft_clicks(stones, min_active_level, max_level):
    """Simulate single-step 2->1 Soul Space synthesis starting strictly from current stones
    at levels >= min_active_level (ignoring any newly-mined < min_active_level ore).
    Returns how many consecutive `/hc` slot-21 clicks can be executed safely in ONE batch:
    - Returns 0 if no tier in [min_active_level, max_level - 1] has qty >= 2, or if any
      >= max_level tier currently has qty >= 2 (caller must protect those first).
    - Stops the batch right after any click that could push a >= max_level tier to qty >= 2,
      so the caller can pull newly-formed >= max_level stones before the next click.
    """
    floor_lv = max(1, int(min_active_level or 1))
    cap_lv = int(max_level or 0)
    if cap_lv <= 1 or floor_lv >= cap_lv:
        return 0

    sim = {}
    for s in stones or []:
        lv = int(s.get("level") or 0)
        qty = int(s.get("qty") or 0)
        if lv >= floor_lv and qty > 0:
            sim[lv] = sim.get(lv, 0) + qty

    if any(lv >= cap_lv and q >= 2 for lv, q in sim.items()):
        return 0

    clicks = 0
    while floor_lv < cap_lv:
        if not any(floor_lv <= lv < cap_lv and q >= 2 for lv, q in sim.items()):
            break
        nxt = {}
        for lv, q in sim.items():
            if lv < floor_lv or q <= 0:
                continue
            if q >= 2:
                pairs = q // 2
                rem = q % 2
                if rem:
                    nxt[lv] = nxt.get(lv, 0) + rem
                nxt[lv + 1] = nxt.get(lv + 1, 0) + pairs
            else:
                nxt[lv] = nxt.get(lv, 0) + q
        sim = nxt
        clicks += 1
        floor_lv += 1
        if any(lv >= cap_lv and q >= 2 for lv, q in sim.items()):
            break
    return clicks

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


def _matches_keywords(clean_name, lore_text, item_keywords, lore_keywords, selected_names=None, lore_lines=None, min_stone_level=0):
    if min_stone_level and int(min_stone_level) > 0:
        if "原初之石" not in (clean_name or ""):
            return False
        lines = lore_lines if lore_lines is not None else [x.strip() for x in str(lore_text or "").split("|")]
        return parse_stone_level(clean_name, lines) >= int(min_stone_level)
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
        self.has_soul_star = None  # None=未知/离线, True=有灵魂空间道具, False=在主服但背包/快捷栏缺失灵魂空间道具
        self.in_mine = False
        self.last_pos = None
        self.disconnected_since = 0.0
        self.connecting_since = 0.0
        self.reconnect_fail_count = 0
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
        self.login_passed = False
        self.want_running = False
        self.last_error = ""
        self.process_started_at = 0.0
        self.restarting = False
        # Daily online duration & online reward tracking
        self.online_date = today_str()
        self.online_seconds = 0.0
        self.online_last_tick_ts = 0.0
        self.reward_claimed_date = ""
        self.reward_server_synced_date = ""
        self.last_reward_try_ts = 0.0

    def ensure_today_locked(self):
        td = today_str()
        if self.online_date != td:
            self.online_date = td
            self.online_seconds = 0.0
            self.online_last_tick_ts = 0.0

    def to_dict(self):
        with self.lock:
            self.ensure_today_locked()
            td = today_str()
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
                "has_soul_star": self.has_soul_star,
                "in_mine": self.in_mine,
                "login_passed": self.login_passed,
                "want_running": self.want_running,
                "online_minutes": int(self.online_seconds // 60),
                "uptime_minutes": int((time.time() - self.process_started_at) // 60) if (self.pid and self.process_started_at > 0) else 0,
                "restarting": self.restarting,
                "reward_claimed_today": self.reward_claimed_date == td,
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
        self._poll_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="McpPoll")
        self._mcp_online = False
        self._discovered_clients = []
        self._queue_lock = threading.Lock()
        self._queue_cancel = threading.Event()
        self._queue_state = {
            "active": False,
            "mode": "queue_login",
            "total": 0,
            "index": 0,
            "completed": 0,
            "current": "",
            "pending": [],
            "started_at": 0.0,
            "timeout_sec": 90,
            "message": "",
        }
        self._stats_lock = threading.Lock()
        self._last_stats_save = 0.0
        self._sync_reward_lock = threading.Lock()
        self._saved_online_stats = self._load_online_stats()
        self._reconn_lock = threading.Lock()
        self._reconn_queue = collections.deque()  # ordered usernames awaiting batched reconnect
        self._reconn_active_batch = []
        self._reconn_message = ""
        self._reconn_thread = None
        self._last_srv_down_log = 0.0
        # Global Batched Heavy-Action Queue (caps concurrent craft/mail/reward/warp to prevent MCP WinError 10061 at 30 accounts!)
        self._act_lock = threading.Lock()
        self._act_cond = threading.Condition(self._act_lock)
        self._act_queue = collections.deque()  # [(username, label, fn), ...]
        self._act_running = {}  # username_lower -> {"username": str, "label": str, "started_at": float}
        self._act_total = 0
        self._act_completed = 0
        self._act_batch_label = ""
        self._act_thread = None
        # Rolling Auto-Restart Coordinator (1 account at a time, adaptive cycle by account count)
        self._restart_lock = threading.Lock()
        self._restart_manual_queue = collections.deque()
        self._restart_current = ""
        self._restart_message = ""
        self._restart_completed = 0
        self._restart_total = 0
        self._restart_cancel_evt = threading.Event()
        self._restart_thread = None

    def _load_online_stats(self):
        if ONLINE_STATS_PATH.is_file():
            try:
                raw = json.loads(ONLINE_STATS_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {}

    def _save_online_stats(self, force=False):
        now = time.time()
        if not force and (now - self._last_stats_save < 60.0):
            return
        with self._stats_lock:
            td = today_str()
            data = dict(self._saved_online_stats)
            with self._rt_lock:
                rts = list(self._runtimes.values())
            for rt in rts:
                with rt.lock:
                    rt.ensure_today_locked()
                    data[rt.username.lower()] = {
                        "date": rt.online_date,
                        "online_seconds": round(rt.online_seconds, 1),
                        "claimed_date": rt.reward_claimed_date,
                        "synced_date": rt.reward_server_synced_date,
                        "last_pid": rt.pid,
                    }
            self._saved_online_stats = data
            self._last_stats_save = now
            try:
                tmp = ONLINE_STATS_PATH.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(ONLINE_STATS_PATH)
            except Exception:
                pass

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
                saved = self._saved_online_stats.get(key)
                if isinstance(saved, dict):
                    td = today_str()
                    if saved.get("date") == td:
                        rt.online_date = td
                        rt.online_seconds = float(saved.get("online_seconds") or 0.0)
                    rt.reward_claimed_date = str(saved.get("claimed_date") or "")
                    rt.reward_server_synced_date = str(saved.get("synced_date") or "")
                    if saved.get("last_pid"):
                        rt.pid = int(saved["last_pid"])
                self._runtimes[key] = rt
            return rt

    def start_background_loop(self):
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._stop_evt.clear()
        self._monitor_thread = threading.Thread(target=self._monitor_loop, name="BotEngineMonitor", daemon=True)
        self._monitor_thread.start()
        self._reconn_thread = threading.Thread(target=self._reconnect_loop, name="ReconnectCoordinator", daemon=True)
        self._reconn_thread.start()
        self._act_thread = threading.Thread(target=self._action_queue_loop, name="ActionQueueCoordinator", daemon=True)
        self._act_thread.start()
        self._restart_thread = threading.Thread(target=self._rolling_restart_loop, name="RollingRestartCoordinator", daemon=True)
        self._restart_thread.start()

    def stop_background_loop(self):
        self._stop_evt.set()
        self._queue_cancel.set()
        self._restart_cancel_evt.set()
        with self._act_cond:
            self._act_queue.clear()
            self._act_cond.notify_all()
        self._save_online_stats(force=True)
        try:
            self._poll_pool.shutdown(wait=False)
        except Exception:
            pass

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

        missing_soul_star = [
            a["username"]
            for a in accounts_out
            if (a.get("runtime") or {}).get("in_world") and (a.get("runtime") or {}).get("has_soul_star") is False
        ]

        return {
            "mcp_online": self._mcp_online,
            "client_count": len(self._discovered_clients),
            "hub_count": self.mcp.active_hub_count(),
            "missing_soul_star": missing_soul_star,
            "accounts": accounts_out,
            "external_clients": external,
            "queue": self.get_queue_status(),
            "reconnect_queue": self.get_reconnect_queue_status(),
            "action_queue": self.get_action_queue_status(),
            "rolling_restart": self.get_restart_status(),
            "config": cfg,
        }

    def get_reconnect_queue_status(self):
        with self._reconn_lock:
            pending = list(self._reconn_queue)
            batch = list(self._reconn_active_batch)
            msg = self._reconn_message
        return {
            "active": bool(pending or batch),
            "current_batch": batch,
            "pending": pending,
            "total": len(batch) + len(pending),
            "message": msg,
        }

    def _enqueue_reconnect(self, username, reason=""):
        uname = str(username).strip()
        low = uname.lower()
        with self._reconn_lock:
            if any(u.lower() == low for u in self._reconn_active_batch):
                return False
            if any(u.lower() == low for u in self._reconn_queue):
                return False
            self._reconn_queue.append(uname)
            q_len = len(self._reconn_queue)
        if reason:
            self.log(uname, f"检测到掉线/异常（{reason}），已加入分批重连队列（当前队列第 {q_len} 位）", level="WARN")
        return True

    def _remove_from_reconnect_queue(self, username):
        low = str(username).strip().lower()
        with self._reconn_lock:
            self._reconn_queue = collections.deque(u for u in self._reconn_queue if u.lower() != low)

    def clear_reconnect_queue(self):
        with self._reconn_lock:
            cnt = len(self._reconn_queue)
            self._reconn_queue.clear()
            self._reconn_message = ""
        if cnt:
            self.log("系统", f"已清空分批重连等待队列（移除 {cnt} 个待重连账号）")
        return cnt

    # ------------------------------------------------------------------
    # Global Batched Action Queue (Caps concurrent craft/mail/reward/warp to prevent 30-account MCP 10061)
    # ------------------------------------------------------------------
    def _max_concurrent_actions(self):
        cfg = self.config_store.get()
        return max(1, min(6, int((cfg.get("client") or {}).get("max_concurrent_actions", 2) or 2)))

    def get_action_queue_status(self):
        max_conc = self._max_concurrent_actions()
        with self._act_lock:
            running = [v["username"] for v in self._act_running.values()]
            pending = [u for (u, _lbl, _fn) in self._act_queue]
            running_labels = list({v["label"] for v in self._act_running.values()})
            pending_labels = list({lbl for (_u, lbl, _fn) in self._act_queue})
            label = self._act_batch_label or (running_labels[0] if running_labels else (pending_labels[0] if pending_labels else "批量任务"))
            completed = self._act_completed
            total = max(self._act_total, completed + len(running) + len(pending))
            active = bool(running or pending)
        msg = ""
        if active:
            run_txt = ", ".join(running) if running else "调度中"
            msg = f"正在执行：{run_txt}（已完成 {completed}/{total}，排队剩余 {len(pending)} 个，并发上限 {max_conc}）"
        return {
            "active": active,
            "label": label,
            "running": running,
            "pending": pending,
            "completed": completed,
            "total": total,
            "max_concurrent": max_conc,
            "message": msg,
        }

    def enqueue_action(self, username, label, fn, priority=False):
        uname = str(username).strip()
        low = uname.lower()
        with self._act_cond:
            if not self._act_running and not self._act_queue:
                self._act_total = 0
                self._act_completed = 0
                self._act_batch_label = label
            # Avoid duplicate identical (username, label) in queue or currently running
            cur_run = self._act_running.get(low)
            if cur_run and cur_run.get("label") == label:
                return False
            if any(u.lower() == low and lbl == label for (u, lbl, _f) in self._act_queue):
                return False
            item = (uname, label, fn)
            if priority:
                self._act_queue.appendleft(item)
            else:
                self._act_queue.append(item)
            self._act_total += 1
            self._act_cond.notify_all()
        return True

    def enqueue_batch_actions(self, usernames, label, fn_factory):
        added = []
        with self._act_cond:
            if not self._act_running and not self._act_queue:
                self._act_total = 0
                self._act_completed = 0
                self._act_batch_label = label
            for uname in usernames:
                u = str(uname).strip()
                if not u:
                    continue
                low = u.lower()
                cur_run = self._act_running.get(low)
                if cur_run and cur_run.get("label") == label:
                    continue
                if any(qu.lower() == low and qlbl == label for (qu, qlbl, _qf) in self._act_queue):
                    continue
                self._act_queue.append((u, label, fn_factory(u)))
                self._act_total += 1
                added.append(u)
            if added:
                self._act_cond.notify_all()
        if added:
            max_conc = self._max_concurrent_actions()
            self.log(
                "系统",
                f"已将 {len(added)} 个账号加入「{label}」分批队列（每次最多并发 {max_conc} 个，防止 30 号同时操作压垮 MCP）",
            )
        return added

    def cancel_action_queue(self):
        with self._act_cond:
            cnt = len(self._act_queue)
            self._act_queue.clear()
            if not self._act_running:
                self._act_total = 0
                self._act_completed = 0
                self._act_batch_label = ""
            self._act_cond.notify_all()
        if cnt > 0:
            self.log("系统", f"已取消剩余 {cnt} 个排队中的批量任务（正在执行的任务将平滑收尾）")
        return cnt

    def _action_queue_loop(self):
        while not self._stop_evt.is_set():
            picked = None
            with self._act_cond:
                while not self._stop_evt.is_set():
                    max_conc = self._max_concurrent_actions()
                    if self._act_queue and len(self._act_running) < max_conc:
                        # Pick first queued item whose username is not currently executing another action
                        picked_idx = None
                        for idx, (u, lbl, fn) in enumerate(self._act_queue):
                            if u.lower() not in self._act_running:
                                picked_idx = idx
                                break
                        if picked_idx is not None:
                            items = list(self._act_queue)
                            picked = items.pop(picked_idx)
                            self._act_queue = collections.deque(items)
                            u, lbl, _fn = picked
                            self._act_running[u.lower()] = {
                                "username": u,
                                "label": lbl,
                                "started_at": time.time(),
                            }
                            break
                    self._act_cond.wait(timeout=0.6)

            if self._stop_evt.is_set() or not picked:
                break

            uname, label, fn = picked

            def _worker(_u=uname, _lbl=label, _fn=fn):
                try:
                    _fn(_u)
                except Exception as e:
                    self.log(_u, f"{_lbl}失败: {e}", level="ERROR")
                finally:
                    with self._act_cond:
                        self._act_running.pop(_u.lower(), None)
                        self._act_completed += 1
                        if not self._act_running and not self._act_queue:
                            self._act_total = 0
                            self._act_completed = 0
                            self._act_batch_label = ""
                        self._act_cond.notify_all()

            threading.Thread(target=_worker, name=f"ActQ-{uname}-{label}", daemon=True).start()
            # Brief stagger between launching workers so accounts don't hit /hc & Soul Space on the exact same tick
            self._stop_evt.wait(0.8)

    # ------------------------------------------------------------------
    # Adaptive Rolling Auto-Restart (1 account at a time to prevent long-AFK GC lag)
    # ------------------------------------------------------------------
    def _active_account_count(self):
        cfg = self.config_store.get()
        enabled_cnt = sum(1 for a in (cfg.get("accounts") or []) if a.get("enabled"))
        with self._rt_lock:
            online_cnt = sum(1 for rt in self._runtimes.values() if rt.pid or rt.want_running)
        return max(online_cnt, enabled_cnt, 1)

    def get_restart_status(self):
        cfg = self.config_store.get()
        r_cfg = cfg.get("auto_restart") or {}
        active_cnt = self._active_account_count()
        eff_hours = compute_restart_interval_hours(active_cnt, r_cfg)
        with self._restart_lock:
            cur = self._restart_current
            pending = list(self._restart_manual_queue)
            msg = self._restart_message
            done = self._restart_completed
            tot = self._restart_total
        return {
            "enabled": bool(r_cfg.get("enabled", True)),
            "mode": str(r_cfg.get("mode") or "adaptive"),
            "active_count": active_cnt,
            "effective_hours": eff_hours,
            "active": bool(cur or pending),
            "current": cur,
            "pending": pending,
            "completed": done,
            "total": tot,
            "message": msg,
        }

    def enqueue_rolling_restart(self, usernames):
        added = []
        with self._restart_lock:
            self._restart_cancel_evt.clear()
            if not self._restart_current and not self._restart_manual_queue:
                self._restart_completed = 0
                self._restart_total = 0
            for uname in usernames:
                u = str(uname).strip()
                if not u:
                    continue
                low = u.lower()
                if self._restart_current.lower() == low:
                    continue
                if any(x.lower() == low for x in self._restart_manual_queue):
                    continue
                self._restart_manual_queue.append(u)
                self._restart_total += 1
                added.append(u)
        if added:
            self.log("系统", f"已加入全员滚动重启队列：共 {len(added)} 个账号（逐个平滑重启，不影响其他号挂机）")
        return added

    def cancel_rolling_restart(self):
        with self._restart_lock:
            cnt = len(self._restart_manual_queue)
            self._restart_manual_queue.clear()
            self._restart_cancel_evt.set()
            if not self._restart_current:
                self._restart_message = ""
                self._restart_completed = 0
                self._restart_total = 0
        if cnt > 0:
            self.log("系统", f"已取消剩余 {cnt} 个滚动重启排队账号")
        return cnt

    def _rolling_restart_loop(self):
        while not self._stop_evt.is_set():
            cfg = self.config_store.get()
            r_cfg = cfg.get("auto_restart") or {}
            gap_sec = max(5, min(180, int(r_cfg.get("gap_seconds", 20) or 20)))

            # Never fight with launch queue or mass reconnect queue
            if self.get_queue_status().get("active") or self.get_reconnect_queue_status().get("active"):
                self._stop_evt.wait(2.0)
                continue

            # 1) Check manual rolling-restart queue first
            target_uname = None
            is_manual = False
            with self._restart_lock:
                if self._restart_manual_queue:
                    target_uname = self._restart_manual_queue.popleft()
                    is_manual = True

            # 2) Otherwise check if any online AFK account exceeded adaptive restart cycle
            if not target_uname and r_cfg.get("enabled", True):
                eff_sec = compute_restart_interval_hours(self._active_account_count(), r_cfg) * 3600.0
                now = time.time()
                oldest_uname = None
                oldest_uptime = 0.0
                for acc in cfg.get("accounts", []):
                    uname = acc["username"]
                    rt = self.get_runtime(uname)
                    with rt.lock:
                        if not (rt.want_running or acc.get("enabled")):
                            continue
                        if not rt.pid or rt.state not in ("MINING", "HUB"):
                            continue
                        if rt.process_started_at <= 0:
                            continue
                        up = now - rt.process_started_at
                        if up >= eff_sec and up > oldest_uptime:
                            oldest_uptime = up
                            oldest_uname = uname
                if oldest_uname:
                    target_uname = oldest_uname
                    with self._restart_lock:
                        self._restart_cancel_evt.clear()
                        self._restart_completed = 0
                        self._restart_total = 1

            if not target_uname:
                self._stop_evt.wait(5.0)
                continue

            # Wait until NO account is mid-craft/mid-mail/mid-reward (so restarting a HUB client never breaks another account!)
            waited_busy = 0.0
            while not self._stop_evt.is_set() and waited_busy < 120.0:
                with self._act_lock:
                    busy_cnt = len(self._act_running)
                if busy_cnt == 0:
                    break
                with self._restart_lock:
                    self._restart_current = target_uname
                    self._restart_message = f"等待当前 {busy_cnt} 个合成/邮寄任务结束后再重启 {target_uname}..."
                self._stop_evt.wait(2.0)
                waited_busy += 2.0

            if self._stop_evt.is_set():
                break

            rt = self.get_runtime(target_uname)
            acc = self.config_store.get_account(target_uname) or {}
            if not rt.action_lock.acquire(blocking=False):
                # Re-queue if manual, else retry next cycle
                if is_manual:
                    with self._restart_lock:
                        self._restart_manual_queue.append(target_uname)
                        self._restart_current = ""
                self._stop_evt.wait(3.0)
                continue

            try:
                with rt.lock:
                    up_h = (time.time() - rt.process_started_at) / 3600.0 if rt.process_started_at > 0 else 0.0
                    cur_pid = rt.pid
                    rt.restarting = True
                    rt.want_running = True
                    rt.state = "STARTING"
                    rt.state_detail = "定时滚动重启防卡顿中..."

                reason_txt = "手动滚动重启" if is_manual else f"已连续运行 {up_h:.1f} 小时，防久挂变卡自动滚动重启"
                self.log(target_uname, f"[滚动重启] {reason_txt}（单号轮流重启，不影响其他号挂机）...")
                with self._restart_lock:
                    self._restart_current = target_uname
                    rem = len(self._restart_manual_queue)
                    self._restart_message = f"正在关闭并重建 {target_uname} 进程..." + (f"（队列剩余 {rem} 个）" if rem else "")

                self._remove_from_reconnect_queue(target_uname)
                self.launcher.stop(target_uname, mcp_client=self.mcp, external_pid=cur_pid)
                self._stop_evt.wait(2.0)
                if self._stop_evt.is_set():
                    break

                new_pid = self.launcher.launch(target_uname, auto_connect=True)
                now_ts = time.time()
                with rt.lock:
                    rt.pid = new_pid
                    rt.managed = True
                    rt.process_started_at = now_ts
                    rt.login_passed = False
                    rt.in_world = False
                    rt.in_mine = False
                    rt.disconnected_since = 0.0
                    rt.connecting_since = now_ts
                    rt.reconnect_fail_count = 0
                    rt.last_login_ts = 0.0
                    rt.last_login_conn = None
                    rt.restarting = False
                    rt.state = "STARTING"
                    rt.state_detail = "滚动重启已拉起，等待重新进服..."
            except Exception as e:
                with rt.lock:
                    rt.restarting = False
                self.log(target_uname, f"[滚动重启] 重启失败: {e}", level="ERROR")
            finally:
                rt.action_lock.release()

            # Wait for restarted account to return to Mining Area (or HUB if auto_mine=False)
            want_mine = bool(acc.get("auto_mine", True))
            wait_limit = max(45, int((cfg.get("client") or {}).get("queue_timeout_sec", 90) or 90))
            t_wait = time.time()
            while not self._stop_evt.is_set() and (time.time() - t_wait) < wait_limit:
                st = rt.to_dict()
                if (want_mine and st.get("in_mine")) or ((not want_mine) and st.get("state") in ("HUB", "MINING")):
                    self.log(target_uname, f"[滚动重启] 已重新回到矿区恢复挂机（耗时 {int(time.time() - t_wait)}s）")
                    break
                with self._restart_lock:
                    rem = len(self._restart_manual_queue)
                    self._restart_message = (
                        f"已重启 {target_uname}，等待回到矿区 ({int(time.time() - t_wait)}s/{wait_limit}s)"
                        + (f" · 队列剩余 {rem} 个" if rem else "")
                    )
                self._stop_evt.wait(1.5)

            with self._restart_lock:
                self._restart_completed += 1
                has_more = len(self._restart_manual_queue) > 0
                self._restart_current = ""
                if has_more:
                    self._restart_message = f"{target_uname} 重启完成，缓冲 {gap_sec}s 后继续下一号（剩余 {len(self._restart_manual_queue)} 个）..."
                else:
                    self._restart_message = ""
                    self._restart_completed = 0
                    self._restart_total = 0

            # Always cool down gap_sec so newly-elected HUB + workers stabilize cleanly
            self._stop_evt.wait(gap_sec)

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
                if rt.process_started_at <= 0:
                    rt.process_started_at = time.time()
            self.log(acc["username"], f"检测到客户端已在线 (PID={client.get('pid')})，接管自动化流程")
            return {"pid": client.get("pid"), "already_running": True}
        pid = self.launcher.launch(acc["username"], auto_connect=True)
        with rt.lock:
            rt.pid = pid
            rt.managed = True
            rt.process_started_at = time.time()
            rt.login_passed = False
            rt.state = "STARTING"
            rt.state_detail = "客户端启动中..."
        return {"pid": pid, "already_running": False}

    def stop_account(self, username):
        self._remove_from_reconnect_queue(username)
        rt = self.get_runtime(username)
        with rt.lock:
            rt.want_running = False
            rt.restarting = False
            rt.process_started_at = 0.0
            rt.login_passed = False
            rt.disconnected_since = 0.0
            rt.connecting_since = 0.0
            rt.reconnect_fail_count = 0
            rt.online_last_tick_ts = 0.0
            ext_pid = rt.pid
        self.launcher.stop(username, mcp_client=self.mcp, external_pid=ext_pid)
        with rt.lock:
            rt.pid = None
            rt.managed = False
            rt.in_world = False
            rt.in_mine = False
            rt.has_soul_star = None
            rt.state = "OFFLINE"
            rt.state_detail = "已停止"
        self._save_online_stats(force=True)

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
        mode = str(c_cfg.get("launch_mode") or "queue_login").strip()
        interval = max(1, int(c_cfg.get("launch_interval_sec", 2) or 2))
        max_starting = max(1, int(c_cfg.get("max_concurrent_starting", 3) or 3))
        timeout_sec = max(30, int(c_cfg.get("queue_timeout_sec", 90) or 90))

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

        def _is_account_ready(uname, want_mine, wait_mode):
            rt = self.get_runtime(uname)
            with rt.lock:
                if wait_mode == "queue_login":
                    # Login complete = Auth server accepted (/l passed) OR already in Lobby / Hub / Mining!
                    return bool(rt.login_passed or rt.state in ("LOBBY", "HUB", "MINING"))
                if want_mine:
                    return rt.state == "MINING"
                return rt.state in ("HUB", "MINING")

        def _worker():
            completed = 0
            try:
                if mode in ("queue_login", "queue_mine"):
                    mode_desc = "当前号登录完成后立即启动下一个" if mode == "queue_login" else "等当前号到达矿区后再启动下一个"
                    self.log("系统", f"开始排队上号：共 {len(enabled)} 个账号（{mode_desc}，单号超时 {timeout_sec}s）")
                    for idx, acc in enumerate(enabled_accs):
                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        uname = acc["username"]
                        want_mine = acc.get("auto_mine", True)
                        target_label = "登录完成" if mode == "queue_login" else ("到达矿区" if want_mine else "进入主服")
                        remaining = [a["username"] for a in enabled_accs[idx + 1:]]

                        # If already past target, skip straight to next!
                        if _is_account_ready(uname, want_mine, mode):
                            completed += 1
                            self.log(uname, f"已{target_label}，排队直接跳过并继续下一个")
                            with self._queue_lock:
                                self._queue_state.update({
                                    "index": idx + 1,
                                    "completed": completed,
                                    "current": uname,
                                    "pending": remaining,
                                    "message": f"{uname} 已{target_label}，继续下一个",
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

                        self.log("系统", f"[排队 {idx + 1}/{len(enabled)}] 启动 {uname}，等待其{target_label}后立即启动下一个号...")
                        try:
                            self.start_account(uname)
                        except Exception as e:
                            self.log(uname, f"启动失败，跳过继续下一个: {e}", level="ERROR")
                            continue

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
                            if _is_account_ready(uname, want_mine, mode):
                                arrived = True
                                completed += 1
                                self.log("系统", f"[排队 {idx + 1}/{len(enabled)}] {uname} 已{target_label}！立即开始下一个号...")
                                with self._queue_lock:
                                    self._queue_state["completed"] = completed
                                    self._queue_state["message"] = f"{uname} 已{target_label}"
                                break
                            with self._queue_lock:
                                self._queue_state["message"] = f"等待 {uname} {target_label}（当前：{cur_detail or cur_state}）"
                            time.sleep(0.5)

                        if self._stop_evt.is_set() or self._queue_cancel.is_set():
                            break
                        if not arrived:
                            rt = self.get_runtime(uname)
                            with rt.lock:
                                still_wanted = rt.want_running
                            if still_wanted:
                                self.log(uname, f"排队等待{target_label}超时 ({timeout_sec}s)，自动继续下一个号", level="WARN")

                        if idx < len(enabled_accs) - 1 and not self._queue_cancel.is_set():
                            pause = min(interval, 2) if mode == "queue_login" else min(interval, 3)
                            time.sleep(pause)

                    if not self._queue_cancel.is_set() and not self._stop_evt.is_set():
                        self.log("系统", f"排队上号全部完成！已处理 {completed}/{len(enabled)} 个账号")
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
        self.clear_reconnect_queue()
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
        # Also match managed process PID even while on Title/Disconnected screen (when player becomes empty "")
        mp = self.launcher.get_process(username)
        if mp:
            for c in list(self._discovered_clients):
                if c.get("pid") == mp.pid:
                    return c
        # Also match cached rt.pid (crucial when app restarted via OTA and a client later disconnects with player=="")
        with self._rt_lock:
            rt = self._runtimes.get(low)
        cached_pid = rt.pid if rt else None
        if cached_pid:
            for c in list(self._discovered_clients):
                if c.get("pid") == cached_pid:
                    p = str(c.get("player") or "")
                    if not p or p.lower() == low:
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
                self._save_online_stats(force=False)
            except Exception as e:
                self.log("系统", f"监控循环异常: {e}", level="WARN")
            # Faster 1.0s cadence while any account is actively starting/logging/transferring or batch-reconnecting!
            fast = bool(self.get_queue_status().get("active") or self.get_reconnect_queue_status().get("active"))
            if not fast:
                with self._rt_lock:
                    for rt in self._runtimes.values():
                        if rt.state in ("STARTING", "AUTH", "LOBBY", "HUB"):
                            fast = True
                            break
            self._stop_evt.wait(1.0 if fast else 2.5)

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
                    if rt.restarting:
                        continue
                    if mp and mp.alive:
                        rt.pid = mp.pid
                        rt.managed = True
                        if rt.process_started_at <= 0:
                            rt.process_started_at = time.time()
                        rt.state = "STARTING"
                        rt.state_detail = "客户端加载中，等待 MCP 注册..."
                    else:
                        rt.pid = None
                        rt.managed = False
                        rt.process_started_at = 0.0
                        rt.in_world = False
                        rt.in_mine = False
                        rt.has_soul_star = None
                        rt.login_passed = False
                        rt.connecting_since = 0.0
                        rt.state = "OFFLINE"
                        rt.state_detail = "未运行"
                        # Route exited processes through the batched reconnect queue (never relaunch 30 at once!)
                        if rt.want_running and cfg["client"].get("auto_reconnect"):
                            rc_int = max(5, int(cfg["client"].get("reconnect_interval_sec", 15) or 15))
                            if now - rt.last_reconnect_ts >= rc_int:
                                rt.state_detail = "等待分批重启..."
                                self._enqueue_reconnect(uname, reason="进程已退出")
                continue

            pid = client.get("pid")
            in_world = bool(client.get("inWorld"))
            server = str(client.get("server") or "")
            with rt.lock:
                if rt.pid != pid or rt.process_started_at <= 0:
                    rt.process_started_at = now
                rt.pid = pid
                rt.managed = bool(mp and mp.alive)
                rt.in_world = in_world
                rt.server = server
                # Ultra-lightweight AFK polling: stably MINING accounts only poll every 20s (cuts 30-acc HUB load by >85%!)
                if in_world and rt.state == "MINING" and (now - rt.last_full_poll_ts < 20.0):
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

    def _probe_server_reachable(self, host, port):
        try:
            with socket.create_connection((str(host).strip(), int(port)), timeout=3.0):
                return True
        except OSError:
            return False

    def _reconnect_loop(self):
        """Global batched reconnect coordinator: prevents all 30 accounts from hammering the server at once."""
        while not self._stop_evt.is_set():
            # Wait while manual startup queue is running so they don't compete
            if self.get_queue_status().get("active"):
                self._stop_evt.wait(1.0)
                continue

            cfg = self.config_store.get()
            c_cfg = cfg.get("client") or {}
            if not c_cfg.get("auto_reconnect", True):
                with self._reconn_lock:
                    self._reconn_queue.clear()
                    self._reconn_active_batch = []
                    self._reconn_message = ""
                self._stop_evt.wait(2.0)
                continue

            batch_size = max(1, min(10, int(c_cfg.get("reconnect_batch_size", 2) or 2)))
            batch_delay = max(2, int(c_cfg.get("reconnect_batch_delay_sec", 8) or 8))
            wait_timeout = max(20, int(c_cfg.get("reconnect_wait_timeout_sec", 45) or 45))

            with self._reconn_lock:
                if not self._reconn_queue:
                    self._reconn_active_batch = []
                    self._reconn_message = ""
                    has_work = False
                else:
                    has_work = True
            if not has_work:
                self._stop_evt.wait(1.0)
                continue

            # Check server TCP reachability BEFORE sending any batch (avoids spamming 30 dead GuiConnecting during server reboot!)
            host = str((cfg.get("server") or {}).get("host") or "17mc.xyz").strip()
            port = int((cfg.get("server") or {}).get("port") or 25565)
            if not self._probe_server_reachable(host, port):
                with self._reconn_lock:
                    q_len = len(self._reconn_queue)
                    self._reconn_message = f"服务器 {host}:{port} 暂不可达，等待恢复后再分批重连（队列 {q_len} 个）..."
                now = time.time()
                if now - self._last_srv_down_log >= 30.0:
                    self._last_srv_down_log = now
                    self.log("系统", f"服务器 {host}:{port} 暂不可达，已暂停重连并等待服务器恢复（队列 {q_len} 个账号）", level="WARN")
                self._stop_evt.wait(8.0)
                continue

            # Pop next batch of accounts to reconnect
            batch = []
            with self._reconn_lock:
                while self._reconn_queue and len(batch) < batch_size:
                    cand = self._reconn_queue.popleft()
                    acc = self.config_store.get_account(cand)
                    if not acc:
                        continue
                    rt = self.get_runtime(cand)
                    with rt.lock:
                        # Skip if user stopped it or it already recovered!
                        if not (rt.want_running or acc.get("enabled")):
                            continue
                        if rt.in_world and rt.state in ("LOBBY", "HUB", "MINING"):
                            continue
                    batch.append(cand)
                self._reconn_active_batch = list(batch)
                rem = len(self._reconn_queue)
                self._reconn_message = f"正在分批重连 {', '.join(batch)}（每批 {batch_size} 个，剩余排队 {rem} 个）"

            if not batch:
                continue

            self.log("系统", f"[分批重连] 开始重连本批 {len(batch)} 个账号：{', '.join(batch)}（队列剩余 {rem} 个）")
            addr = f"{host}:{port}"

            for idx, uname in enumerate(batch):
                if self._stop_evt.is_set():
                    break
                self._trigger_single_reconnect(uname, addr)
                if idx < len(batch) - 1:
                    self._stop_evt.wait(1.5)

            # Wait for this batch to finish Auth login (or fail/timeout) before starting next batch!
            deadline = time.time() + wait_timeout
            batch_start = time.time()
            while time.time() < deadline and not self._stop_evt.is_set():
                all_done = True
                for uname in batch:
                    rt = self.get_runtime(uname)
                    with rt.lock:
                        still_want = rt.want_running
                        passed = rt.login_passed or rt.state in ("LOBBY", "HUB", "MINING")
                        re_kicked = (rt.state == "DISCONNECTED" and rt.disconnected_since > batch_start + 3.0)
                    if still_want and not passed and not re_kicked:
                        all_done = False
                        break
                if all_done:
                    break
                with self._reconn_lock:
                    rem = len(self._reconn_queue)
                    elapsed = int(time.time() - batch_start)
                    self._reconn_message = f"等待本批 [{', '.join(batch)}] 登录完成 ({elapsed}s/{wait_timeout}s)，剩余排队 {rem} 个"
                self._stop_evt.wait(1.0)

            with self._reconn_lock:
                self._reconn_active_batch = []
                has_more = len(self._reconn_queue) > 0
                if has_more:
                    self._reconn_message = f"本批完成，冷却 {batch_delay}s 后继续下一批（剩余 {len(self._reconn_queue)} 个）..."
                else:
                    self._reconn_message = ""

            if has_more and not self._stop_evt.is_set():
                self._stop_evt.wait(batch_delay)

    def _trigger_single_reconnect(self, username, addr):
        rt = self.get_runtime(username)
        now = time.time()
        client = self._find_client(username)
        with rt.lock:
            rt.last_reconnect_ts = now
            rt.login_passed = False
            rt.last_login_ts = 0.0
            rt.last_login_conn = None
            rt.disconnected_since = 0.0
            rt.connecting_since = now
            fail_cnt = rt.reconnect_fail_count

        # If client is alive in MCP and hasn't failed gui("connect") twice in a row -> fast in-client reconnect!
        if client and fail_cnt < 2:
            pid = client.get("pid")
            with rt.lock:
                rt.reconnect_fail_count += 1
                rt.state = "STARTING"
                rt.state_detail = f"分批重连中 (第 {rt.reconnect_fail_count} 次)..."
            try:
                # If stuck on GuiConnecting, cancel first so new GuiConnecting initializes cleanly
                try:
                    g = self.mcp.gui("inspect", pid=pid) or {}
                    sc = str(g.get("screenClass") or "")
                    if "GuiConnecting" in sc:
                        els = g.get("elements") or []
                        cancel_btn = next((e for e in els if e.get("controlType") == "button"), None)
                        if cancel_btn:
                            self.mcp.gui("click", pid=pid, target=cancel_btn["path"], button="LEFT")
                        else:
                            self.mcp.gui("close", pid=pid)
                        time.sleep(0.4)
                except Exception:
                    pass
                self.log(username, f"[分批重连] 调用客户端直连 {addr}（第 {fail_cnt + 1} 次）...")
                self.mcp.gui("connect", pid=pid, address=addr)
                return
            except Exception as e:
                self.log(username, f"[分批重连] 客户端内直连失败 ({e})，将改用重启客户端恢复...", level="WARN")

        # Fallback: process exited OR 2 consecutive in-client reconnects failed -> clean process restart!
        self.log(username, f"[分批重连] {'进程已退出' if not client else '连续直连未恢复'}，正在重启客户端进程以彻底重连...")
        try:
            ext_pid = client.get("pid") if client else rt.pid
            if client or self.launcher.is_managed_running(username):
                self.launcher.stop(username, mcp_client=self.mcp, external_pid=ext_pid)
                time.sleep(0.8)
            pid = self.launcher.launch(username, auto_connect=True)
            with rt.lock:
                rt.pid = pid
                rt.managed = True
                rt.process_started_at = time.time()
                rt.reconnect_fail_count = 0
                rt.connecting_since = time.time()
                rt.state = "STARTING"
                rt.state_detail = "已重启客户端，正在重连..."
        except Exception as e:
            self.log(username, f"[分批重连] 重启客户端失败: {e}", level="ERROR")

    def _evaluate_online_account(self, acc, rt, pid, in_world, cfg):
        uname = acc["username"]
        now = time.time()

        # 1) Disconnected / MainMenu / Stuck-Connecting -> Transfer-Safe Batched Auto Reconnect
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
                    if rt.connecting_since == 0.0:
                        rt.connecting_since = now
                    stuck_sec = now - rt.connecting_since
                    rt.disconnected_since = 0.0
                    rt.state = "STARTING"
                    rt.state_detail = f"正在连接 / 切换子服 ({int(stuck_sec)}s)..."
                # Detect hung GuiConnecting / DownloadTerrain (> 35s) so it NEVER stays stuck forever!
                if stuck_sec >= 35.0 and (rt.want_running or acc.get("enabled")) and cfg["client"].get("auto_reconnect"):
                    rc_int = max(10, int(cfg["client"].get("reconnect_interval_sec", 15) or 15))
                    if now - rt.last_reconnect_ts >= rc_int:
                        with rt.lock:
                            rt.state = "DISCONNECTED"
                            rt.state_detail = f"连接卡住 ({int(stuck_sec)}s)，排队重连中..."
                        self._enqueue_reconnect(uname, reason=f"连接界面卡住 {int(stuck_sec)}s")
                return

            with rt.lock:
                rt.connecting_since = 0.0
                rt.in_mine = False
                rt.login_passed = False
                rt.online_last_tick_ts = 0.0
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
                # Wait at least 6s on a real Disconnected/MainMenu screen so sub-server transfers are never interrupted
                if now - rt.disconnected_since < 6.0:
                    return
                rc_int = max(8, int(cfg["client"].get("reconnect_interval_sec", 15) or 15))
                if now - rt.last_reconnect_ts >= rc_int:
                    extra = (" " + " ".join(disc_texts)[:60]) if disc_texts else ""
                    with rt.lock:
                        rt.state_detail = "等待分批重连..."
                    self._enqueue_reconnect(uname, reason=f"{sc.split('.')[-1]}{extra}".strip())
            return

        with rt.lock:
            rt.disconnected_since = 0.0
            rt.connecting_since = 0.0

        # 2) Lightweight live player + inventory inspection (NO NBT/GUI/chat overhead for stably MINING accounts!)
        snap = self.mcp.snapshot(["player", "inventory"], include_nbt=False, pid=pid)

        player_info = snap.get("player") or {}
        pos = player_info.get("pos")
        dim = player_info.get("dimension")
        inv = snap.get("inventory") or []

        has_soul_star = False
        has_main_clock = False
        has_lobby_compass = False

        for slot_obj in inv:
            item = slot_obj.get("item") or {}
            if item.get("empty"):
                continue
            reg = str(item.get("registry") or "")
            cname = strip_color(item.get("name") or "")
            if reg == "minecraft:nether_star" and "灵魂空间" in cname:
                has_soul_star = True
            elif reg == "minecraft:clock" and "自助菜单" in cname:
                has_main_clock = True
            elif reg == "minecraft:compass" and ("自主菜单" in cname or "自助菜单" in cname):
                has_lobby_compass = True

        with rt.lock:
            rt.pos = pos
            rt.dimension = dim
            if has_soul_star or has_main_clock:
                rt.has_soul_star = bool(has_soul_star)
            else:
                rt.has_soul_star = None

        # 3) Main server vs Lobby vs Auth (only query chat & gui when NOT in Main Server!)
        in_main_server = has_soul_star or has_main_clock
        messages = []
        conn_id = ""
        recent_text = ""
        if not in_main_server:
            chat_data = self.mcp.chat(limit=25, stream="received", pid=pid)
            messages = chat_data.get("messages") or []
            conn_id = chat_data.get("connectionId") or ""
            recent_text = "\n".join(strip_color(m.get("text", "")) for m in messages[-15:])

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

            gui_snap = self.mcp.snapshot(["gui"], include_nbt=False, pid=pid)
            gui = gui_snap.get("gui") or {}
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
            if already_logged:
                with rt.lock:
                    rt.login_passed = True
                    rt.state_detail = "验证服已登录成功，正在切服..."
                return
            if now - rt.last_login_ts < 15.0:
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
            self._remove_from_reconnect_queue(uname)
            with rt.lock:
                rt.in_mine = False
                rt.login_passed = True
                rt.reconnect_fail_count = 0
                rt.state = "LOBBY"
                rt.state_detail = "登录大厅，准备通过传送菜单进主服"
            if not (rt.want_running or acc.get("enabled")):
                return
            # Wait until lobby security check passed or compass exists, cooldown 8s
            if has_lobby_compass and (now - rt.last_lobby_ts >= 8.0):
                rt.last_lobby_ts = now
                threading.Thread(target=self._run_lobby_to_main, args=(uname,), daemon=True).start()
            return

        # --- MAIN SERVER ---
        # Track daily online time while in Main Server (HUB or MINING)
        self._remove_from_reconnect_queue(uname)
        with rt.lock:
            rt.login_passed = True
            rt.reconnect_fail_count = 0
            rt.ensure_today_locked()
            if rt.online_last_tick_ts > 0:
                dt = now - rt.online_last_tick_ts
                if 0 < dt < 120:
                    rt.online_seconds += dt
            rt.online_last_tick_ts = now
            cur_online_min = int(rt.online_seconds // 60)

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
            if (rt.want_running or acc.get("enabled")) and acc.get("auto_mine", True) and (now - rt.last_mine_ts >= 10.0):
                rt.last_mine_ts = now
                threading.Thread(target=self._run_auto_mine, args=(uname,), daemon=True).start()
            return

        # Otherwise we are in Mining Area (or away from Hub spawn)
        rew_cfg = cfg.get("online_reward") or {}
        rew_target = max(1, int(rew_cfg.get("target_minutes", 920) or 920))
        with rt.lock:
            rt.in_mine = True
            rt.state = "MINING"
            td = today_str()
            rew_tag = "已领奖" if rt.reward_claimed_date == td else f"在线 {cur_online_min}/{rew_target}分"
            rt.state_detail = f"矿区挂机中 | {rew_tag}"

        # Scheduled Craft / Mail / Online Reward checks (only when enabled or want_running)
        if not (rt.want_running or acc.get("enabled")):
            return

        # 1) Auto Daily Online Reward (default 920 minutes, synced once/day from server slot 49)
        if rew_cfg.get("enabled", True):
            td = today_str()
            with rt.lock:
                need_sync = (rt.reward_server_synced_date != td) and (now - rt.last_mine_ts >= 15.0)
                claimed_today = (rt.reward_claimed_date == td)
                last_try = rt.last_reward_try_ts
            if need_sync and self._sync_reward_lock.acquire(blocking=False):
                threading.Thread(target=self._run_bg_sync_online_time, args=(uname,), daemon=True).start()
                return
            if (not claimed_today) and cur_online_min >= rew_target and (now - last_try >= 300.0):
                with rt.lock:
                    rt.last_reward_try_ts = now
                self.enqueue_action(uname, "领在线奖励", lambda u=uname: self.claim_daily_rewards(u))
                return

        craft_cfg = cfg.get("craft") or {}
        c_mode = craft_cfg.get("mode", "interval")
        if c_mode == "interval":
            c_sec = max(60, int(craft_cfg.get("interval_minutes", 30) or 30) * 60)
            if rt.last_craft_ts == 0:
                # Deterministic stagger across 30 accounts so scheduled craft spreads smoothly
                stagger_cap = min(180, max(1, c_sec // 4))
                stagger = (sum(ord(ch) for ch in uname.lower()) * 17) % stagger_cap
                rt.last_craft_ts = now - stagger
            elif now - rt.last_craft_ts >= c_sec:
                rt.last_craft_ts = now
                self.enqueue_action(uname, "定时合成", lambda u=uname: self.craft_items(u))
                return

    def _run_bg_sync_online_time(self, username):
        try:
            self.sync_online_minutes(username)
        except Exception:
            pass
        finally:
            try:
                self._sync_reward_lock.release()
            except RuntimeError:
                pass

    def _run_bg_claim_rewards(self, username):
        try:
            self.claim_daily_rewards(username)
        except Exception as e:
            self.log(username, f"自动领取每日在线奖励失败: {e}", level="WARN")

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
                    ],
                    wait_ms=15000,
                    pid=pid,
                )

                # Dynamically locate the mine warp button inside [矿区] submenu (handles 1-row slot 4, 3-row slot 13, 6-row, etc.)
                sub_snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
                sub_gui = sub_snap.get("gui") or {}
                sub_slots = sub_gui.get("slots") or []
                container_end = max(9, len(sub_slots) - 36) if len(sub_slots) > 36 else len(sub_slots)

                mine_btn_slot = None
                emerald_fallback = None
                for s in sub_slots:
                    sid = int(s.get("slotId", -1))
                    if sid < 0 or sid >= container_end:
                        continue
                    item = s.get("item") or {}
                    if item.get("empty"):
                        continue
                    cname = strip_color(item.get("name") or "")
                    reg = str(item.get("registry") or "")
                    lore_txt = " ".join(extract_lore_lines(item.get("nbt") or ""))
                    if "emerald" in reg and ("矿区" in cname or "原初之石" in lore_txt):
                        mine_btn_slot = sid
                        break
                    if ("矿区" in cname or "原初之石" in lore_txt) and mine_btn_slot is None:
                        mine_btn_slot = sid
                    if "emerald" in reg and emerald_fallback is None:
                        emerald_fallback = sid

                if mine_btn_slot is None:
                    mine_btn_slot = emerald_fallback if emerald_fallback is not None else (13 if container_end >= 27 else 4)

                self.mcp.run_actions(
                    [
                        {
                            "type": "window_click",
                            "params": {
                                "locatorMode": "DIRECT_SLOT",
                                "slot": str(mine_btn_slot),
                                "windowId": "-1",
                                "button": "0",
                                "clickType": "PICKUP",
                            },
                        },
                        {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
                    ],
                    wait_ms=8000,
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
                        rt.pos = apos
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
    # Action 3: Custom Craft (/hc -> Ender Chest / Emerald Block) with Max Level Cap
    # ------------------------------------------------------------------
    def _parse_soul_gui_stones(self, gui):
        """Parse all 原初之石 tiers (slots 0..44) and free backpack slots (81..116) from an open Soul Space GUI."""
        stones = []
        free_inv = 0
        for s in (gui or {}).get("slots") or []:
            sid = int(s.get("slotId", -1))
            item = s.get("item") or {}
            if 0 <= sid < 45:
                if item.get("empty"):
                    continue
                cname = strip_color(item.get("name") or "")
                if "原初之石" not in cname:
                    continue
                lore = extract_lore_lines(item.get("nbt") or "")
                lv = parse_stone_level(cname, lore)
                qty = parse_stone_qty(lore, item.get("count", 1))
                stones.append({"slotId": sid, "name": cname, "level": lv, "qty": qty})
            elif 81 <= sid < 117:
                if item.get("empty"):
                    free_inv += 1
        return stones, free_inv

    def _inspect_soul_stones(self, pid):
        """Open Soul Space page 1 and parse all 原初之石 tiers, quantities, and free backpack slots."""
        gui = self._open_soul_space(pid)
        stones, free_inv = self._parse_soul_gui_stones(gui)
        return gui, stones, free_inv

    def _ensure_soul_space_open(self, pid, gui=None):
        if gui and gui.get("open") and "灵魂空间" in strip_color(gui.get("title") or ""):
            return gui
        snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
        g = snap.get("gui") or {}
        if g.get("open") and "灵魂空间" in strip_color(g.get("title") or ""):
            return g
        return self._open_soul_space(pid)

    def _return_backpack_slots_to_soul(self, pid, slot_ids):
        """QUICK_MOVE fixed player backpack slots (81..116) back into an already-open Soul Space GUI."""
        sids = [int(x) for x in (slot_ids or []) if 81 <= int(x) < 117]
        if not sids:
            return 0
        acts = []
        for sid in sids:
            acts.append({
                "type": "window_click",
                "params": {
                    "locatorMode": "DIRECT_SLOT",
                    "slot": str(sid),
                    "windowId": "-1",
                    "button": "0",
                    "clickType": "QUICK_MOVE",
                },
            })
            acts.append({"type": "delay", "params": {"ticks": "4", "normalizeDelayTo20Tps": True}})
        self.mcp.run_actions(acts, wait_ms=max(6000, len(sids) * 1000 + 4000), pid=pid)
        return len(sids)

    def _cleanse_backpack_in_open_soul_space(self, pid, forbidden_fn, max_passes=3):
        """Return any forbidden items currently in backpack slots 81..116 back into open Soul Space."""
        returned_total = 0
        gui = None
        for _ in range(max_passes):
            gui = self._ensure_soul_space_open(pid)
            bad_sids = []
            for s in gui.get("slots") or []:
                sid = int(s.get("slotId", -1))
                if sid < 81 or sid >= 117:
                    continue
                item = s.get("item") or {}
                if item.get("empty"):
                    continue
                cname = strip_color(item.get("name") or "")
                reg = str(item.get("registry") or "")
                lore_lines = extract_lore_lines(item.get("nbt") or "")
                if forbidden_fn and forbidden_fn(sid, cname, reg, lore_lines, item):
                    bad_sids.append(sid)
            if not bad_sids:
                return gui, returned_total
            returned_total += self._return_backpack_slots_to_soul(pid, bad_sids)
            time.sleep(0.15)
        gui = self._ensure_soul_space_open(pid)
        return gui, returned_total

    def _pull_from_open_soul_space_verified(
        self,
        pid,
        username,
        match_fn,
        forbidden_fn=None,
        max_pulls=36,
        allow_paging=False,
        min_free_slots=2,
    ):
        """Extract matching items from an already-open Soul Space GUI one verified click at a time.
        Guards against real-time mining slot-shifts (时间排序 inserting newly-mined 1星 at slot 0):
        - Pre-cleanses any forbidden items already in backpack 81..116 back to Soul Space.
        - Before each click, takes a fresh snapshot of 0..44 and 81..116.
        - After each click, immediately inspects 81..116; if a slot-shift race pulled a forbidden
          or non-matching item into the backpack, immediately returns it to Soul Space and retries!
        - Runs a final cleanse sweep on 81..116 before returning.
        """
        gui, pre_ret = self._cleanse_backpack_in_open_soul_space(pid, forbidden_fn)
        if pre_ret > 0:
            self.log(username, f"取物前已将背包中 {pre_ret} 格非目标/低星原初之石存回灵魂空间")

        pulled = 0
        more_left = False
        seen_fp = set()
        max_pages = 10 if allow_paging else 1
        protect_kws = (self.config_store.get().get("mail") or {}).get("protect_keywords") or []

        def _inv_sig(slots):
            sig = {}
            for s in slots or []:
                sid = int(s.get("slotId", -1))
                if 81 <= sid < 117:
                    item = s.get("item") or {}
                    if item.get("empty"):
                        sig[sid] = None
                    else:
                        cname = strip_color(item.get("name") or "")
                        reg = str(item.get("registry") or "")
                        lore = extract_lore_lines(item.get("nbt") or "")
                        lv = parse_stone_level(cname, lore) if "原初之石" in cname else 0
                        cnt = int(item.get("count", 1) or 1)
                        sig[sid] = (cname, reg, cnt, lv)
            return sig

        for _page in range(1, max_pages + 1):
            gui = self._ensure_soul_space_open(pid)
            fp = gui.get("fingerprint") or ""
            if fp and fp in seen_fp:
                break
            seen_fp.add(fp)

            race_retries = 0
            while pulled < max_pulls and race_retries < 12:
                gui = self._ensure_soul_space_open(pid)
                slots = gui.get("slots") or []

                # Check empty backpack slots (81..116)
                empty_inv = sum(
                    1 for s in slots if 81 <= int(s.get("slotId", -1)) < 117 and (s.get("item") or {}).get("empty")
                )
                if empty_inv < min_free_slots:
                    more_left = True
                    break

                # Find first matching slot in 0..44
                target_sid = None
                for s in slots:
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
                    lore_lines = extract_lore_lines(item.get("nbt") or "")
                    if match_fn(sid, cname, reg, lore_lines, item):
                        target_sid = sid
                        break

                if target_sid is None:
                    break

                before_inv = _inv_sig(slots)

                # Execute ONE QUICK_MOVE click on target_sid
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

                # Immediate post-click verification: catch any slot-shift mis-pull!
                gui = self._ensure_soul_space_open(pid)
                after_slots = gui.get("slots") or []
                wrong_sids = []
                wrong_descs = []
                matched_delta = False
                for s in after_slots:
                    sid = int(s.get("slotId", -1))
                    if sid < 81 or sid >= 117:
                        continue
                    item = s.get("item") or {}
                    if item.get("empty"):
                        continue
                    cname = strip_color(item.get("name") or "")
                    reg = str(item.get("registry") or "")
                    if _is_protected(cname, reg, protect_kws):
                        continue
                    lore_lines = extract_lore_lines(item.get("nbt") or "")
                    lv = parse_stone_level(cname, lore_lines) if "原初之石" in cname else 0
                    cnt = int(item.get("count", 1) or 1)
                    prev_entry = before_inv.get(sid)

                    is_forb = bool(forbidden_fn and forbidden_fn(sid, cname, reg, lore_lines, item))
                    is_match = bool(match_fn(sid, cname, reg, lore_lines, item))
                    if prev_entry is None:
                        changed = True
                    else:
                        p_cname, p_reg, p_cnt, p_lv = prev_entry
                        changed = (cname != p_cname) or (reg != p_reg) or (cnt > p_cnt) or (lv != p_lv)

                    if is_forb or (changed and not is_match):
                        wrong_sids.append(sid)
                        wrong_descs.append(f"{cname}({lv}星)" if lv else cname)
                    elif changed and is_match:
                        matched_delta = True

                if wrong_sids:
                    race_retries += 1
                    self.log(
                        username,
                        f"检测到灵魂空间实时产矿槽位偏移（误取 {', '.join(wrong_descs[:3])}），已立即退回并重试 ({race_retries}/12)",
                    )
                    self._return_backpack_slots_to_soul(pid, wrong_sids)
                    self._cleanse_backpack_in_open_soul_space(pid, forbidden_fn)
                    continue

                if matched_delta:
                    pulled += 1
                else:
                    # Slot became empty or click didn't move anything (e.g. shifted to empty slot)
                    race_retries += 1
                    time.sleep(0.15)

            if more_left or not allow_paging or pulled >= max_pulls:
                break

            gui = self._ensure_soul_space_open(pid)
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

        gui, final_ret = self._cleanse_backpack_in_open_soul_space(pid, forbidden_fn)
        if final_ret > 0:
            self.log(username, f"取物后二次校验：已退回 {final_ret} 格误入背包的低星/非目标物品")
        return pulled, more_left, gui

    def _deposit_backpack_stones_to_soul(self, pid):
        """Return any 原初之石 currently in player backpack (slots 81..116) back into Soul Space (verified)."""
        gui = self._open_soul_space(pid)
        total_put = 0
        try:
            for _ in range(3):
                gui = self._ensure_soul_space_open(pid, gui)
                to_put = []
                for s in gui.get("slots") or []:
                    sid = int(s.get("slotId", -1))
                    if 81 <= sid < 117:
                        item = s.get("item") or {}
                        if not item.get("empty") and "原初之石" in strip_color(item.get("name") or ""):
                            to_put.append(sid)
                if not to_put:
                    break
                total_put += self._return_backpack_slots_to_soul(pid, to_put)
                gui = None
                time.sleep(0.15)
        finally:
            try:
                self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
            except Exception:
                pass
        return total_put

    def _run_hc_clicks(self, pid, slot_num, click_count, interval_ticks):
        chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
        after_id = chat_before.get("nextAfterId")
        conn_id = chat_before.get("connectionId")
        cnt = max(1, min(15, int(click_count or 1)))
        acts = [
            {"type": "close_container_window", "params": {}},
            {"type": "delay", "params": {"ticks": "5", "normalizeDelayTo20Tps": True}},
            {"type": "command", "params": {"command": "/hc"}},
            {"type": "wait_until_gui_title", "params": {"title": "原初之石合成", "timeoutTicks": 120, "timeoutSkipCount": 0}},
            {"type": "delay", "params": {"ticks": "7", "normalizeDelayTo20Tps": True}},
        ]
        for _ in range(cnt):
            acts.append({
                "type": "window_click",
                "params": {
                    "locatorMode": "DIRECT_SLOT",
                    "slot": str(slot_num),
                    "windowId": "-1",
                    "button": "0",
                    "clickType": "PICKUP",
                },
            })
            acts.append({"type": "delay", "params": {"ticks": str(interval_ticks), "normalizeDelayTo20Tps": True}})
        acts.append({"type": "close_container_window", "params": {}})
        self.mcp.run_actions(acts, wait_ms=max(15000, cnt * 2500 + 8000), pid=pid)
        time.sleep(0.3)
        c_after = self.mcp.chat(limit=15, after_id=after_id, connection_id=conn_id, stream="received", pid=pid)
        return [
            strip_color(m.get("text", ""))
            for m in (c_after.get("messages") or [])
            if "合成" in str(m.get("text", "")) or "原初" in str(m.get("text", "")) or "宝石" in str(m.get("text", ""))
        ]

    def craft_items(self, username, override_cfg=None):
        rt = self.get_runtime(username)
        with rt.action_lock:
            return self._craft_items_locked(username, rt, override_cfg=override_cfg)

    def _craft_items_locked(self, username, rt, override_cfg=None, from_mail=False):
        pid, _ = self._resolve_target(username)
        cfg = self.config_store.get()
        c_cfg = dict(cfg.get("craft") or {})
        if override_cfg:
            c_cfg.update(override_cfg)

        craft_soul = bool(c_cfg.get("craft_soul_space", True))
        craft_inv = bool(c_cfg.get("craft_inventory", False))
        clicks = max(1, min(20, int(c_cfg.get("click_times", 3) or 1)))
        interval_ticks = max(4, int(round((int(c_cfg.get("click_interval_ms", 600) or 600)) / 50.0)))
        max_level = max(0, int(c_cfg.get("max_level", 0) or 0))
        auto_mail_max = bool(c_cfg.get("auto_mail_max_level", True)) and (not from_mail)

        if not craft_soul and not craft_inv:
            raise ValueError("请至少勾选「灵魂空间合成」或「背包一键合成」之一")

        with rt.lock:
            rt.state = "BUSY"
            rt.state_detail = f"正在合成至 {max_level} 级..." if max_level > 0 else "正在执行 /hc 合成..."

        # Level-capped full synthesis: pushes ONLY the initial wave of < max_level stones up to max_level,
        # strictly ignoring newly-mined ore arriving during synthesis (via min_active_level wave-front + exact
        # click simulation), strictly protecting >= max_level stones with slot-shift verification, then
        # auto-mails ONLY >= max_level stones if appeared!
        if max_level > 0 and craft_soul:
            max_soul_sweeps = max(1, max_level - 1)
            max_loop_iters = max(max_level + 2, 10)
            self.log(
                username,
                f"开始合成至最高 {max_level} 级（最多 {max_soul_sweeps} 次全级点击，忽略合成期间新产矿，绝不超越 {max_level} 级）",
            )
            all_replies = []
            pulled_to_backpack = False
            rounds_done = 0
            soul_sweeps = 0
            min_active_level = None  # Advances monotonically by +safe_clicks; ignores newly-mined < min_active_level ore!

            def _is_high_stone(_sid, cname, _reg, lore_lines, _item):
                return "原初之石" in cname and parse_stone_level(cname, lore_lines) >= max_level

            def _is_low_stone(_sid, cname, _reg, lore_lines, _item):
                if "原初之石" not in cname:
                    return False
                lv = parse_stone_level(cname, lore_lines)
                return 0 < lv < max_level

            try:
                for rd in range(1, max_loop_iters + 1):
                    if soul_sweeps >= max_soul_sweeps:
                        break
                    if min_active_level is not None and min_active_level >= max_level:
                        break

                    gui, stones, free_inv = self._inspect_soul_stones(pid)
                    if min_active_level is None:
                        init_low = [s for s in stones if 0 < s["level"] < max_level and s["qty"] >= 2]
                        if not init_low:
                            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                            break
                        min_active_level = min(s["level"] for s in init_low)

                    # Only consider active wave-front stones (min_active_level <= level < max_level):
                    # any newly-mined 1星 (or newly-promoted < min_active_level) is completely ignored!
                    low_stones = [
                        s for s in stones if min_active_level <= s["level"] < max_level and s["qty"] >= 2
                    ]
                    if not low_stones:
                        self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                        break

                    high_stones = [s for s in stones if s["level"] >= max_level and s["qty"] >= 2]

                    if not high_stones:
                        safe_clicks = min(
                            plan_safe_craft_clicks(stones, min_active_level, max_level),
                            max_soul_sweeps - soul_sweeps,
                        )
                        if safe_clicks <= 0:
                            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                            break
                        self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                        reps = self._run_hc_clicks(pid, 21, safe_clicks, interval_ticks)
                        all_replies.extend(reps)
                        rounds_done += safe_clicks
                        soul_sweeps += safe_clicks
                        min_active_level += safe_clicks
                    else:
                        stacks_needed = sum((s["qty"] + 63) // 64 for s in high_stones)
                        if stacks_needed <= max(0, free_inv - 2):
                            # Protect ALL >= max_level stones one verified click at a time (guards against 时间排序 shifts!)
                            pulled_to_backpack = True
                            pulled_cnt, _more, gui = self._pull_from_open_soul_space_verified(
                                pid,
                                username,
                                match_fn=_is_high_stone,
                                forbidden_fn=_is_low_stone,
                                max_pulls=max(12, stacks_needed + 6),
                                allow_paging=False,
                                min_free_slots=2,
                            )

                            # Re-verify ZERO >= max_level (qty >= 2) stones remain in Soul Space before opening /hc!
                            post_stones, _ = self._parse_soul_gui_stones(gui)
                            still_high = [s for s in post_stones if s["level"] >= max_level and s["qty"] >= 2]
                            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                            if still_high:
                                self.log(
                                    username,
                                    f"灵魂空间仍有未取完的 ≥{max_level} 级原初之石，已中止本次全仓合成以防越级",
                                    level="WARN",
                                )
                                break

                            safe_clicks = min(
                                plan_safe_craft_clicks(post_stones, min_active_level, max_level),
                                max_soul_sweeps - soul_sweeps,
                            )
                            if safe_clicks <= 0:
                                break
                            reps = self._run_hc_clicks(pid, 21, safe_clicks, interval_ticks)
                            all_replies.extend(reps)
                            rounds_done += safe_clicks
                            soul_sweeps += safe_clicks
                            min_active_level += safe_clicks
                        else:
                            # Too many >= max_level stones to fit in backpack -> pull strictly one wave-front tier & use slot 23!
                            target_lv = min(s["level"] for s in low_stones)
                            if free_inv < 3:
                                self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                                self.log(username, "背包空位不足，暂停分批合成", level="WARN")
                                break

                            def _is_target_lv(_sid, cname, _reg, lore_lines, _item, _tlv=target_lv):
                                return "原初之石" in cname and parse_stone_level(cname, lore_lines) == _tlv

                            def _is_not_target_stone(_sid, cname, _reg, lore_lines, _item, _tlv=target_lv):
                                return "原初之石" in cname and parse_stone_level(cname, lore_lines) != _tlv

                            pulled_cnt, _more, _gui = self._pull_from_open_soul_space_verified(
                                pid,
                                username,
                                match_fn=_is_target_lv,
                                forbidden_fn=_is_not_target_stone,
                                max_pulls=1,
                                allow_paging=False,
                                min_free_slots=2,
                            )
                            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                            if pulled_cnt <= 0:
                                break
                            pulled_to_backpack = True
                            reps = self._run_hc_clicks(pid, 23, 1, interval_ticks)
                            all_replies.extend(reps)
                            rounds_done += 1
                            soul_sweeps += 1
                            min_active_level = target_lv + 1
                            self._deposit_backpack_stones_to_soul(pid)
                            pulled_to_backpack = False
            finally:
                if pulled_to_backpack:
                    try:
                        self._deposit_backpack_stones_to_soul(pid)
                    except Exception as e:
                        self.log(username, f"归还保护宝石到灵魂空间异常: {e}", level="WARN")

            # Inspect final Soul Space + Backpack to check if any >= max_level stone appeared!
            final_max_qty = 0
            try:
                _, final_stones, _ = self._inspect_soul_stones(pid)
                self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
                final_max_qty += sum(s["qty"] for s in final_stones if s["level"] >= max_level)
                inv_snap = self.mcp.snapshot(["inventory"], include_nbt=True, pid=pid)
                for s in inv_snap.get("inventory") or []:
                    item = s.get("item") or {}
                    if item.get("empty"):
                        continue
                    cname = strip_color(item.get("name") or "")
                    if "原初之石" in cname:
                        lv = parse_stone_level(cname, extract_lore_lines(item.get("nbt") or ""))
                        if lv >= max_level:
                            final_max_qty += int(item.get("count", 1) or 1)
            except Exception as e:
                self.log(username, f"合成后检查最高等级原初之石失败: {e}", level="WARN")

            summary = " ; ".join(all_replies[-3:]) if all_replies else f"完成 {rounds_done} 次合成检查"
            self.log(
                username,
                f"合成至 {max_level} 级完成（共点击 {rounds_done} 次，当前 ≥{max_level} 级原初之石：{final_max_qty} 个）：{summary}",
            )

            mail_result = None
            if auto_mail_max and final_max_qty > 0:
                acc = self.config_store.get_account(username) or {}
                m_cfg = cfg.get("mail") or {}
                rcpt = str(acc.get("recipient_override") or "").strip() or str(m_cfg.get("recipient") or "").strip()
                if not rcpt:
                    self.log(username, f"已产出 {final_max_qty} 个 ≥{max_level} 级原初之石，但尚未填写收件人，跳过自动邮寄", level="WARN")
                elif rcpt.lower() == username.lower():
                    self.log(username, f"当前账号即为收件人大号，保留 {final_max_qty} 个 ≥{max_level} 级原初之石")
                else:
                    self.log(username, f"检测到 {final_max_qty} 个 ≥{max_level} 级原初之石，自动将最高等级邮寄给 {rcpt}...")
                    try:
                        mail_result = self._mail_items_locked(
                            username,
                            rt,
                            override_cfg={"min_stone_level": max_level, "craft_before_mail": False},
                            skip_craft=True,
                        )
                    except Exception as e:
                        self.log(username, f"自动邮寄最高等级原初之石失败: {e}", level="ERROR")
            elif auto_mail_max:
                self.log(username, f"本次合成暂未产出 {max_level} 级原初之石，无需邮寄")

            with rt.lock:
                rt.last_craft_ts = time.time()
                rt.state = "MINING" if rt.in_mine else "HUB"
                rt.state_detail = f"已合至 {max_level} 级" + (f" · 已自动寄出" if mail_result and mail_result.get("batches") else "")
            return {
                "ok": True,
                "rounds": rounds_done,
                "max_level": max_level,
                "max_level_qty": final_max_qty,
                "mailed": bool(mail_result and mail_result.get("batches")),
                "replies": all_replies,
            }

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
            f"开始合成：灵魂空间={craft_soul}, 背包一键={craft_inv}, 轮数={clicks}（不限等级）",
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
    # Action 3.5: Daily Online Rewards (/menu slot 34 -> 每日在线奖励)
    # ------------------------------------------------------------------
    def _open_daily_rewards_gui(self, pid):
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
                        "locatorMode": "DIRECT_SLOT",
                        "slot": "34",
                        "windowId": "-1",
                        "button": "0",
                        "clickType": "PICKUP",
                    },
                },
                {"type": "wait_until_gui_title", "params": {"title": "在线奖励", "timeoutTicks": 120, "timeoutSkipCount": 0}},
                {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
            ],
            wait_ms=15000,
            pid=pid,
        )
        snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
        gui = snap.get("gui") or {}
        if "在线奖励" not in strip_color(gui.get("title") or ""):
            raise RuntimeError(f"未打开每日在线奖励界面，当前界面: {strip_color(gui.get('title') or '') or '无'}")
        return gui

    def _read_server_online_minutes_from_gui(self, gui):
        for s in gui.get("slots") or []:
            sid = int(s.get("slotId", -1))
            if sid < 0 or sid >= 54:
                continue
            item = s.get("item") or {}
            if item.get("empty"):
                continue
            lore = extract_lore_lines(item.get("nbt") or "")
            for line in lore:
                m = ONLINE_TODAY_RE.search(line)
                if m:
                    return int(m.group(1))
        return None

    def sync_online_minutes(self, username):
        """One-time daily sync of true server-side 今日在线 minutes from /menu -> slot 34 -> slot 49."""
        rt = self.get_runtime(username)
        if not rt.action_lock.acquire(blocking=False):
            return None
        try:
            pid, _ = self._resolve_target(username)
            gui = self._open_daily_rewards_gui(pid)
            srv_min = self._read_server_online_minutes_from_gui(gui)
            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
            td = today_str()
            with rt.lock:
                rt.ensure_today_locked()
                if srv_min is not None and srv_min * 60.0 > rt.online_seconds:
                    rt.online_seconds = float(srv_min * 60.0)
                rt.reward_server_synced_date = td
            self._save_online_stats(force=True)
            if srv_min is not None:
                self.log(username, f"已同步服务端今日在线时长：{srv_min} 分钟")
            return srv_min
        finally:
            rt.action_lock.release()

    def claim_daily_rewards(self, username, override_cfg=None):
        """Slowly click every reward slot in 每日在线奖励 (/menu slot 34) one by one."""
        rt = self.get_runtime(username)
        with rt.action_lock:
            pid, _ = self._resolve_target(username)
            cfg = self.config_store.get()
            r_cfg = dict(cfg.get("online_reward") or {})
            if override_cfg:
                r_cfg.update(override_cfg)
            delay_sec = max(0.8, min(5.0, (int(r_cfg.get("click_delay_ms", 1500) or 1500)) / 1000.0))

            with rt.lock:
                rt.state = "BUSY"
                rt.state_detail = "正在逐个领取每日在线奖励..."

            gui = self._open_daily_rewards_gui(pid)
            srv_min = self._read_server_online_minutes_from_gui(gui)
            td = today_str()
            with rt.lock:
                rt.ensure_today_locked()
                if srv_min is not None and srv_min * 60.0 > rt.online_seconds:
                    rt.online_seconds = float(srv_min * 60.0)
                rt.reward_server_synced_date = td

            # Detect all reward slots dynamically (order top-to-bottom, left-to-right)
            reward_slots = []
            for s in sorted(gui.get("slots") or [], key=lambda x: int(x.get("slotId", 999))):
                sid = int(s.get("slotId", -1))
                if sid < 0 or sid >= 45:
                    continue
                item = s.get("item") or {}
                if item.get("empty"):
                    continue
                reg = str(item.get("registry") or "")
                cname = strip_color(item.get("name") or "")
                if "glass_pane" in reg or "skull" in reg:
                    continue
                if "分钟" in cname or "dragon_breath" in reg or "potion" in reg:
                    reward_slots.append((sid, cname or f"槽位{sid}"))
            if not reward_slots:
                reward_slots = [(sid, f"槽位{sid}") for sid in DAILY_REWARD_FALLBACK_SLOTS]

            self.log(
                username,
                f"开始逐个领取每日在线奖励（共 {len(reward_slots)} 档，每档间隔 {delay_sec:.1f}s，服务端今日在线: {srv_min if srv_min is not None else '未知'} 分钟）",
            )

            claimed_ok = 0
            skipped = 0
            for idx, (sid, label) in enumerate(reward_slots):
                # Reopen GUI if previous click closed it (17mc closes 每日在线奖励 after every click!)
                if idx > 0:
                    snap_chk = self.mcp.snapshot(["gui"], include_nbt=False, pid=pid)
                    g_chk = snap_chk.get("gui") or {}
                    if not g_chk.get("open") or "在线奖励" not in strip_color(g_chk.get("title") or ""):
                        self._open_daily_rewards_gui(pid)

                chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
                after_id = chat_before.get("nextAfterId")
                conn_id = chat_before.get("connectionId")

                with rt.lock:
                    rt.state_detail = f"领取在线奖励 ({idx + 1}/{len(reward_slots)}: {label})"

                self.mcp.run_actions(
                    [
                        {
                            "type": "window_click",
                            "params": {
                                "locatorMode": "DIRECT_SLOT",
                                "slot": str(sid),
                                "windowId": "-1",
                                "button": "0",
                                "clickType": "PICKUP",
                            },
                        },
                        {"type": "delay", "params": {"ticks": "10", "normalizeDelayTo20Tps": True}},
                    ],
                    wait_ms=8000,
                    pid=pid,
                )
                time.sleep(delay_sec)

                c_after = self.mcp.chat(limit=8, after_id=after_id, connection_id=conn_id, stream="received", pid=pid)
                msgs = " | ".join(strip_color(m.get("text", "")) for m in (c_after.get("messages") or []))
                if "已领取过" in msgs or "条件未达" in msgs or "不足" in msgs:
                    skipped += 1
                else:
                    claimed_ok += 1

            self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=4000, pid=pid)
            target_min = max(1, int(r_cfg.get("target_minutes", 920) or 920))
            with rt.lock:
                if (srv_min is not None and srv_min >= target_min) or (int(rt.online_seconds // 60) >= target_min):
                    rt.reward_claimed_date = td
                rt.state = "MINING" if rt.in_mine else "HUB"
                rt.state_detail = "每日在线奖励领取完成"
            self._save_online_stats(force=True)
            self.log(
                username,
                f"每日在线奖励全部点击完成（共 {len(reward_slots)} 档：新领/触发 {claimed_ok} 档，已领或未满 {skipped} 档）",
            )
            return {"ok": True, "total": len(reward_slots), "claimed": claimed_ok, "skipped": skipped, "server_minutes": srv_min}

    # ------------------------------------------------------------------
    # Helper: Open Soul Space & Iterate Pages
    # ------------------------------------------------------------------
    def _open_soul_space(self, pid):
        # Locate 「灵魂空间」 Nether Star in hotbar (0..8) OR upper backpack (9..35); fail fast if absent!
        inv_snap = self.mcp.snapshot(["inventory"], include_nbt=False, pid=pid)
        star_slot = None
        for s in inv_snap.get("inventory") or []:
            slot_idx = int(s.get("slot", -1))
            if slot_idx < 0 or slot_idx > 35:
                continue
            item = s.get("item") or {}
            if item.get("empty"):
                continue
            cname = strip_color(item.get("name") or "")
            reg = str(item.get("registry") or "")
            if "灵魂空间" in cname or (reg == "minecraft:nether_star" and "灵魂" in cname):
                star_slot = slot_idx
                break

        if star_slot is None:
            raise RuntimeError("背包与快捷栏中均未找到「灵魂空间」道具，请先放入背包或快捷栏")

        if 0 <= star_slot <= 8:
            open_act = {
                "type": "use_hotbar_item",
                "params": {
                    "itemName": "灵魂空间",
                    "matchMode": "CONTAINS",
                    "useMode": "RIGHT_CLICK",
                    "changeLocalSlot": False,
                    "count": "1",
                },
            }
        else:
            open_act = {
                "type": "silentuse",
                "params": {
                    "item": "灵魂空间",
                    "tempslot": "8",
                    "switchDelayTicks": "2",
                    "useDelayTicks": "2",
                    "switchBackDelayTicks": "2",
                },
            }

        self.mcp.run_actions(
            [
                {"type": "close_container_window", "params": {}},
                {"type": "delay", "params": {"ticks": "6", "normalizeDelayTo20Tps": True}},
                open_act,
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
        for _ in range(16):
            time.sleep(0.4)
            snap = self.mcp.snapshot(["gui"], include_nbt=True, pid=pid)
            gui = snap.get("gui") or {}
            slots = gui.get("slots") or []
            if gui.get("open") and len(slots) >= 90:
                slot18 = next((s for s in slots if s.get("slotId") == 18), None)
                slot51 = next((s for s in slots if s.get("slotId") == 51), None)
                n18 = strip_color((slot18.get("item") or {}).get("name") or "") if slot18 else ""
                n51 = strip_color((slot51.get("item") or {}).get("name") or "") if slot51 else ""
                if "收件人" in n18 and "确认发送" in n51:
                    # Brief settle on slower / higher-latency Cloud VMs before clicking Slot 20
                    time.sleep(0.35)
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

    def _ensure_free_hotbar_slot_in_compose(self, pid, username=""):
        """Ensure player's hotbar (slots 81..89 in 90-slot Mail Compose GUI) has >= 1 empty slot
        so clicking Slot 20 (编辑正文) never fails with '快捷栏没有空位 请腾出一格后重新编辑正文'."""
        snap = self.mcp.snapshot(["gui"], include_nbt=False, pid=pid)
        gui = snap.get("gui") or {}
        slots = gui.get("slots") or []
        if not gui.get("open") or len(slots) < 90:
            return False

        slot_map = {int(s.get("slotId", -1)): (s.get("item") or {}) for s in slots}
        # Hotbar is container slots 81..89
        if any(slot_map.get(sid, {"empty": True}).get("empty") for sid in range(81, 90)):
            return True

        # Find an empty slot in upper backpack (container slots 54..80)
        empty_bp = next((sid for sid in range(54, 81) if slot_map.get(sid, {"empty": True}).get("empty")), None)
        if empty_bp is None:
            if username:
                self.log(username, "背包与快捷栏 36 格已全满，无法自动腾出快捷栏空位写邮件正文", level="WARN")
            return False

        # Choose the best hotbar item to move into upper backpack (avoid moving Soul Star / Self Menu if possible)
        protect_kws = (self.config_store.get().get("mail") or {}).get("protect_keywords") or []
        src_hb = None
        for sid in range(89, 80, -1):
            item = slot_map.get(sid) or {}
            cname = strip_color(item.get("name") or "")
            reg = str(item.get("registry") or "")
            if not _is_protected(cname, reg, protect_kws):
                src_hb = sid
                break
        if src_hb is None:
            for sid in range(89, 80, -1):
                item = slot_map.get(sid) or {}
                cname = strip_color(item.get("name") or "")
                reg = str(item.get("registry") or "")
                if not ((reg == "minecraft:nether_star" and "灵魂" in cname) or (reg == "minecraft:clock" and "自助菜单" in cname)):
                    src_hb = sid
                    break
        if src_hb is None:
            src_hb = 89

        moved_name = strip_color((slot_map.get(src_hb) or {}).get("name") or "物品")
        self.mcp.run_actions(
            [
                {
                    "type": "window_click",
                    "params": {
                        "locatorMode": "DIRECT_SLOT",
                        "slot": str(src_hb),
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
                        "slot": str(empty_bp),
                        "windowId": "-1",
                        "button": "0",
                        "clickType": "PICKUP",
                    },
                },
                {"type": "delay", "params": {"ticks": "5", "normalizeDelayTo20Tps": True}},
            ],
            wait_ms=6000,
            pid=pid,
        )
        if username:
            self.log(username, f"检测到快捷栏已满，已自动将「{moved_name}」移至背包空位以腾出格位编辑邮件正文")
        return True

    def _set_mail_body(self, pid, body_text="ok", username=""):
        """Click Slot 20 (编辑正文) -> right-click 编辑邮件正文 book -> type text -> click 完成 -> wait Compose reopen.
        Auto-frees a hotbar slot if hotbar is full (prevents '快捷栏没有空位'), with lag-tolerant retries.
        """
        text_to_type = "".join(ch for ch in str(body_text or "ok") if 32 <= ord(ch) <= 126).strip() or "ok"

        # Guarantee >= 1 empty hotbar slot before clicking Slot 20 (server requires empty hotbar slot for book!)
        self._ensure_free_hotbar_slot_in_compose(pid, username=username)

        def _find_body_book():
            inv_snap = self.mcp.snapshot(["inventory"], include_nbt=False, pid=pid)
            for s in inv_snap.get("inventory") or []:
                item = s.get("item") or {}
                if item.get("empty"):
                    continue
                if item.get("registry") == "minecraft:writable_book":
                    cname = strip_color(item.get("name") or "")
                    if "编辑邮件正文" in cname or "邮件正文" in cname or "正文" in cname:
                        return True, (0 <= int(s.get("slot", 99)) <= 8)
            return False, True

        chat_before = self.mcp.chat(limit=1, stream="received", pid=pid)
        c_after_id = chat_before.get("nextAfterId")
        c_conn_id = chat_before.get("connectionId")

        book_in_hotbar = True
        found_book = False

        # Click Slot 20 with up to 2 attempts if Compose GUI stayed open due to Cloud VM / server lag
        for click_try in range(2):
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
                    {"type": "delay", "params": {"ticks": "16", "normalizeDelayTo20Tps": True}},
                ],
                wait_ms=8000,
                pid=pid,
            )

            # Wait up to 6.0s per attempt for 编辑邮件正文 writable_book to arrive in inventory
            for _ in range(15):
                found_book, book_in_hotbar = _find_body_book()
                if found_book:
                    break
                time.sleep(0.4)
            if found_book:
                break

            # If Mail Compose 90-slot container is still open on attempt 1, click was dropped -> retry!
            if click_try == 0:
                g_chk = (self.mcp.snapshot(["gui"], include_nbt=False, pid=pid)).get("gui") or {}
                if g_chk.get("open") and len(g_chk.get("slots") or []) >= 90:
                    time.sleep(0.4)
                    continue
                break

        if not found_book:
            srv_hint = ""
            try:
                c_now = self.mcp.chat(limit=10, after_id=c_after_id, connection_id=c_conn_id, stream="received", pid=pid)
                hints = [strip_color(m.get("text") or "") for m in (c_now.get("messages") or []) if m.get("text")]
                hints = [h for h in hints if any(k in h for k in ("背包", "满", "冷却", "邮件", "正文", "书", "请", "无法", "失败"))]
                if hints:
                    srv_hint = f"（服端提示: {' | '.join(hints[-2:])[:80]}）"
            except Exception:
                pass
            raise RuntimeError(f"点击「编辑正文」后背包中未收到「编辑邮件正文」书本{srv_hint}")

        # Close pause menu if window was unfocused, then right-click the book (up to 2 tries on low-FPS VMs)
        book_gui = None
        for open_try in range(2):
            try:
                self.mcp.gui("close", pid=pid)
            except Exception:
                pass
            time.sleep(0.2)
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
                    "params": {"item": "编辑邮件正文", "tempslot": "8", "switchDelayTicks": "3", "useDelayTicks": "3", "switchBackDelayTicks": "3"},
                }
            self.mcp.run_actions(
                [use_act, {"type": "delay", "params": {"ticks": "12", "normalizeDelayTo20Tps": True}}],
                wait_ms=10000,
                pid=pid,
            )

            # Wait up to 5.6s for GuiScreenBook
            for _ in range(16):
                g = self.mcp.gui("inspect", pid=pid)
                if "GuiScreenBook" in str(g.get("screenClass") or ""):
                    book_gui = g
                    break
                time.sleep(0.35)
            if book_gui:
                break
            found_book, book_in_hotbar = _find_body_book()
            if not found_book:
                break
        if not book_gui:
            raise RuntimeError("右键「编辑邮件正文」后未打开书本编辑界面")

        for ch in text_to_type:
            kc = LWJGL_KEYS.get(ch.lower(), 0)
            self.mcp.gui("key", pid=pid, key=ch, character=ch, keyCode=kc)
            time.sleep(0.05)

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
        for _ in range(18):
            time.sleep(0.4)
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
        min_stone_lv = max(0, int(mail_cfg.get("min_stone_level") or 0))

        def _match_mail_item(_sid, cname, reg, lore_lines, _item):
            if _is_protected(cname, reg, protect_kws):
                return False
            lore_text = " | ".join(lore_lines)
            return _matches_keywords(
                cname,
                lore_text,
                item_kws,
                lore_kws,
                selected_names=selected_names,
                lore_lines=lore_lines,
                min_stone_level=min_stone_lv,
            )

        # Strictly forbid any lower-level 原初之石 from ever staying in backpack during mailing!
        def _forbidden_mail_item(_sid, cname, reg, lore_lines, _item):
            if "原初之石" not in cname:
                return False
            if min_stone_lv > 0:
                lv = parse_stone_level(cname, lore_lines)
                return 0 < lv < min_stone_lv
            if (not selected_names) and lore_kws and ((not item_kws) or any("原初之石" in str(k) for k in item_kws)):
                return not _match_mail_item(_sid, cname, reg, lore_lines, _item)
            return False

        # Count empty inventory slots (0..35)
        inv_snap = self.mcp.snapshot(["inventory"], pid=pid)
        empty_slots = sum(
            1 for s in (inv_snap.get("inventory") or []) if 0 <= int(s.get("slot", -1)) <= 35 and (s.get("item") or {}).get("empty")
        )
        # Even if inventory looks full, still open Soul Space if we may need to cleanse stray low-level stones!
        has_stray_low = False
        if min_stone_lv > 0 or ((not selected_names) and lore_kws):
            inv_nbt = self.mcp.snapshot(["inventory"], include_nbt=True, pid=pid)
            for s in inv_nbt.get("inventory") or []:
                slot_idx = int(s.get("slot", -1))
                if slot_idx < 0 or slot_idx > 35:
                    continue
                item = s.get("item") or {}
                if item.get("empty"):
                    continue
                cname = strip_color(item.get("name") or "")
                reg = str(item.get("registry") or "")
                lore_lines = extract_lore_lines(item.get("nbt") or "")
                if _forbidden_mail_item(slot_idx, cname, reg, lore_lines, item):
                    has_stray_low = True
                    break

        if empty_slots <= 1 and not has_stray_low:
            return 0, True  # inventory full

        pulled = 0
        more_left = False
        self._open_soul_space(pid)
        try:
            pulled, more_left, _gui = self._pull_from_open_soul_space_verified(
                pid,
                username,
                match_fn=_match_mail_item,
                forbidden_fn=_forbidden_mail_item,
                max_pulls=36,
                allow_paging=True,
                min_free_slots=2,
            )
        finally:
            try:
                self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=3000, pid=pid)
            except Exception:
                pass

        if pulled > 0:
            lv_note = f"（仅 ≥{min_stone_lv} 级）" if min_stone_lv > 0 else ""
            self.log(username, f"已从灵魂空间校验取出 {pulled} 格待寄物品到背包{lv_note}")
        return pulled, more_left

    def mail_items(self, username, override_cfg=None, selected_names=None):
        rt = self.get_runtime(username)
        with rt.action_lock:
            return self._mail_items_locked(username, rt, override_cfg=override_cfg, selected_names=selected_names)

    def _mail_items_locked(self, username, rt, override_cfg=None, selected_names=None, skip_craft=False):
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
        sel_set = set(selected_names) if selected_names else None

        # Auto-apply craft.max_level when mailing 原初之石 without manual scan picks or custom Lore filter
        craft_cfg = cfg.get("craft") or {}
        craft_max_lv = max(0, int(craft_cfg.get("max_level") or 0))
        if mail_cfg.get("min_stone_level") is not None:
            min_stone_lv = max(0, int(mail_cfg.get("min_stone_level") or 0))
        elif (not sel_set) and (not lore_kws) and craft_max_lv > 0 and (
            (not item_kws) or any("原初之石" in str(k) for k in item_kws)
        ):
            min_stone_lv = craft_max_lv
            mail_cfg["min_stone_level"] = min_stone_lv
            self.log(username, f"按最高合成等级过滤：仅取出并邮寄 ≥{min_stone_lv} 级原初之石（低星保留在灵魂空间）")
        else:
            min_stone_lv = 0

        scan_soul = bool(mail_cfg.get("scan_soul_space", True))
        scan_inv = bool(mail_cfg.get("scan_inventory", True))
        max_batches = max(1, min(15, int(mail_cfg.get("max_batches", 5) or 5)))

        # Optional pre-craft (skipped when triggered by craft itself!)
        if (not skip_craft) and mail_cfg.get("craft_before_mail"):
            self._craft_items_locked(username, rt, from_mail=True)

        with rt.lock:
            rt.state = "BUSY"
            lv_tag = f" ≥{min_stone_lv}级原初之石" if min_stone_lv > 0 else ""
            rt.state_detail = f"正在寄出{lv_tag}给 {recipient}..."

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
                lore_lines = extract_lore_lines(item.get("nbt") or "")
                lore_text = " | ".join(lore_lines)
                if _is_protected(cname, reg, protect_kws):
                    continue
                if not scan_inv and not scan_soul:
                    continue
                if _matches_keywords(
                    cname,
                    lore_text,
                    item_kws,
                    lore_kws,
                    selected_names=sel_set,
                    lore_lines=lore_lines,
                    min_stone_level=min_stone_lv,
                ):
                    matching_inv.append((slot_idx, cname, int(item.get("count", 1) or 1)))

            if not matching_inv:
                if sent_batches == 0:
                    self.log(username, "灵魂空间与背包中未找到符合条件的待寄物品，无需寄件")
                break

            self.log(username, f"第 {batch} 封邮件：发现 {len(matching_inv)} 组待寄物品，打开邮箱寄给 {recipient}...")

            # Open compose + set body/recipient/subject with 1 automatic retry for Cloud VM / server lag
            # (strictly BEFORE attaching items or pressing Confirm Send, so double-sending is impossible!)
            gui = None
            for prep_try in range(2):
                try:
                    gui = self._open_mail_compose(pid, username)
                    # 1) Set Body first via Slot 20 -> GuiScreenBook -> 完成 (reopens Compose cleanly)
                    gui = self._set_mail_body(pid, body_text, username=username)
                    # 2) Set Recipient via Slot 18
                    gui = self._set_mail_chat_field(pid, 18, recipient, "收件人", "收件人")
                    # 3) Set Subject via Slot 19 (required by server!)
                    gui = self._set_mail_chat_field(pid, 19, subject, "标题", "标题")
                    break
                except RuntimeError as prep_err:
                    try:
                        self.mcp.run_actions([{"type": "close_container_window", "params": {}}], wait_ms=3000, pid=pid)
                    except Exception:
                        pass
                    if prep_try == 0:
                        self.log(username, f"写邮件界面准备遇卡顿 ({prep_err})，2 秒后自动重试一次...", level="WARN")
                        time.sleep(2.0)
                        continue
                    raise

            try:
                # 4) Move up to 18 matching stacks from container slots 54..89 to attachment slots 0..17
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
                        lore_lines = extract_lore_lines(item.get("nbt") or "")
                        lore_text = " | ".join(lore_lines)
                        if _is_protected(cname, reg, protect_kws):
                            continue
                        if _matches_keywords(
                            cname,
                            lore_text,
                            item_kws,
                            lore_kws,
                            selected_names=sel_set,
                            lore_lines=lore_lines,
                            min_stone_level=min_stone_lv,
                        ):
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

                # 5) Verify recipient & attachments before pressing Confirm Send (Slot 51)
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
