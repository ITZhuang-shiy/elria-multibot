import copy
import json
import pathlib
import threading

APP_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"


def default_config():
    """Clean, portable default configuration (contains NO personal accounts or hardcoded paths)."""
    return {
        "server": {
            "host": "17mc.xyz",
            "port": 25565,
        },
        "client": {
            "mc_root": "",          # Empty = auto-detect relative to launcher directory
            "version_name": "",     # Empty = auto-detect Forge 1.12.2 (prefer 艾尔莉雅)
            "java_path": "",        # Empty = auto-detect Java 8
            "xmx_mb": 768,
            "width": 160,
            "height": 90,
            "launch_mode": "queue_login",  # queue_login (登录完立即下一个) | queue_mine (等进矿区再下一个) | wave (错峰并发)
            "launch_interval_sec": 2,
            "queue_timeout_sec": 90,
            "max_concurrent_starting": 3,
            "max_concurrent_actions": 2,
            "auto_reconnect": True,
            "reconnect_interval_sec": 15,
            "reconnect_batch_size": 2,
            "reconnect_batch_delay_sec": 8,
            "reconnect_wait_timeout_sec": 45,
            "minimize_windows": True,
            "auto_install_mod": True,
            "afk_lite_mode": True,
            "strip_cosmetic_mods": True,
            "afk_fps": 5,
        },
        "update": {
            "auto_check_on_start": True,
            "custom_mirror": "",
        },
        "accounts": [],
        "craft": {
            "mode": "interval",  # interval (定时合成，推荐) | manual (仅手动)
            "interval_minutes": 30,
            "max_level": 0,      # 0 = 不限制；例如填 5 表示每次一直合到 5 星 (✪✪✪✪✪)，绝不合 6 星
            "auto_mail_max_level": True,  # 合成出现最高等级时，自动将最高等级原初之石邮寄给收件人
            "craft_soul_space": True,
            "craft_inventory": False,
            "click_times": 3,
            "click_interval_ms": 600,
        },
        "online_reward": {
            "enabled": True,
            "target_minutes": 920,
            "click_delay_ms": 1500,
        },
        "auto_restart": {
            "enabled": True,             # 开启防久挂变卡自动滚动重启（每次仅重启 1 个号，不影响其他号挂机）
            "mode": "adaptive",          # adaptive (按在线号数自动调节周期，推荐) | fixed (固定小时数)
            "few_accounts_hours": 12.0,  # 号少时（≤5 个号）的重启周期（小时）
            "many_accounts_hours": 4.0,  # 号多时（≥20 个号）的重启周期（小时）
            "fixed_hours": 6.0,          # 固定模式下的重启周期（小时）
            "gap_seconds": 20,           # 单号重启回矿区后的缓冲间隔（秒），确保 HUB 稳定
        },
        "mail": {
            "recipient": "",
            "subject": "矿区挂机物品",
            "body": "ok",
            "auto_mode": "after_craft",  # after_craft (由定时合成出最高级触发) | manual
            "interval_minutes": 30,
            "craft_before_mail": True,
            "scan_soul_space": True,
            "scan_inventory": True,
            "item_keywords": ["原初之石"],
            "lore_keywords": [],
            "protect_keywords": [
                "灵魂空间",
                "自助菜单",
                "自主菜单",
                "魔能",
                "训练营",
                "VIP",
                "神圣圣典",
            ],
            "return_to_mine_after_mail": True,
            "max_batches": 5,
        },
    }


def _deep_merge(base, override):
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class ConfigStore:
    def __init__(self, path=DEFAULT_CONFIG_PATH):
        self.path = pathlib.Path(path)
        self._lock = threading.RLock()
        self._data = default_config()
        self.load()

    def load(self):
        with self._lock:
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
                    self._data = _deep_merge(default_config(), raw)
                except Exception:
                    self._data = default_config()
            else:
                self._data = default_config()
                self._save_locked()
            return copy.deepcopy(self._data)

    def _save_locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch):
        with self._lock:
            self._data = _deep_merge(self._data, patch)
            self._save_locked()
            return copy.deepcopy(self._data)

    def upsert_account(self, account):
        username = str(account.get("username", "")).strip()
        if not username:
            raise ValueError("账号名不能为空")
        entry = {
            "username": username,
            "password": str(account.get("password", "")),
            "enabled": bool(account.get("enabled", True)),
            "auto_mine": bool(account.get("auto_mine", True)),
            "recipient_override": str(account.get("recipient_override", "")).strip(),
            "note": str(account.get("note", "")).strip(),
        }
        with self._lock:
            accounts = self._data.setdefault("accounts", [])
            for idx, existing in enumerate(accounts):
                if str(existing.get("username", "")).lower() == username.lower():
                    accounts[idx] = entry
                    self._save_locked()
                    return copy.deepcopy(entry)
            accounts.append(entry)
            self._save_locked()
            return copy.deepcopy(entry)

    def delete_account(self, username):
        username = str(username).strip()
        with self._lock:
            accounts = self._data.setdefault("accounts", [])
            before = len(accounts)
            accounts[:] = [a for a in accounts if str(a.get("username", "")).lower() != username.lower()]
            if len(accounts) != before:
                self._save_locked()
                return True
            return False

    def get_account(self, username):
        with self._lock:
            for a in self._data.get("accounts", []):
                if str(a.get("username", "")).lower() == str(username).lower():
                    return copy.deepcopy(a)
        return None
