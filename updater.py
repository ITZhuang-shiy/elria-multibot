import hashlib
import json
import os
import pathlib
import shutil
import threading
import time
import urllib.error
import urllib.request

APP_DIR = pathlib.Path(__file__).resolve().parent
VERSION_FILE = APP_DIR / "version.json"
RESTART_EXIT_CODE = 42

# Strict whitelist of updateable paths — NEVER overwrites user's config.json, logs/, python_embed/, mods_bundle/
ALLOWED_UPDATE_PREFIXES = ("web/",)
ALLOWED_UPDATE_FILES = {
    "app_server.py",
    "bot_engine.py",
    "config_store.py",
    "mc_launcher.py",
    "mcp_client.py",
    "updater.py",
    "version.json",
}
FORBIDDEN_NAMES = {"config.json", "config.json.tmp"}


def is_safe_managed_path(rel_path):
    if not isinstance(rel_path, str):
        return False
    norm = rel_path.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return False
    base = norm.split("/")[-1].lower()
    if base in FORBIDDEN_NAMES:
        return False
    if norm in ALLOWED_UPDATE_FILES:
        return True
    if any(norm.startswith(p) for p in ALLOWED_UPDATE_PREFIXES) and norm.endswith((".html", ".js", ".css", ".svg", ".json")):
        return True
    return False


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest().lower()


def sha256_file(path):
    p = pathlib.Path(path)
    if not p.is_file():
        return ""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def parse_version(v):
    parts = []
    for tok in str(v or "0.0.0").lstrip("vV").split("."):
        num = ""
        for ch in tok:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def read_local_version():
    default = {
        "version": "1.0.0",
        "released_at": "",
        "changelog": "",
        "repo": "ITZhuang-shiy/elria-multibot",
        "branch": "main",
        "mirrors": [
            "https://gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
            "https://edgeone.gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
            "https://gh-proxy.com/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
            "https://hk.gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
            "https://fastly.jsdelivr.net/gh/{repo}@{branch}/{path}",
            "https://gcore.jsdelivr.net/gh/{repo}@{branch}/{path}",
            "https://raw.githubusercontent.com/{repo}/{branch}/{path}",
        ],
    }
    if VERSION_FILE.is_file():
        try:
            raw = json.loads(VERSION_FILE.read_text(encoding="utf-8-sig"))
            default.update(raw)
        except Exception:
            pass
    return default


def _build_urls(info, rel_path, custom_mirror="", query="", ref_override=""):
    repo = info.get("repo", "ITZhuang-shiy/elria-multibot")
    branch = ref_override or info.get("branch", "main")
    templates = []
    if custom_mirror and str(custom_mirror).strip():
        cm = str(custom_mirror).strip()
        if "{path}" in cm:
            templates.append(cm)
        else:
            # If user pasted a .../main prefix and we have a pinned tag ref, rewrite /main -> /{ref}
            if ref_override and cm.rstrip("/").endswith("/main"):
                templates.append(cm.rstrip("/")[:-5] + "/" + ref_override + "/{path}")
            templates.append(cm.rstrip("/") + "/{path}")
    for m in info.get("mirrors") or []:
        if m and m not in templates:
            templates.append(m)
    # Always include reliable China mirrors even if local version.json came from an older release
    for fallback_m in (
        "https://gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
        "https://edgeone.gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
        "https://gh-proxy.com/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
        "https://hk.gh-proxy.org/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
        "https://fastly.jsdelivr.net/gh/{repo}@{branch}/{path}",
        "https://gcore.jsdelivr.net/gh/{repo}@{branch}/{path}",
        "https://raw.githubusercontent.com/{repo}/{branch}/{path}",
    ):
        if fallback_m not in templates:
            templates.append(fallback_m)
    q = f"?{query}" if query else ""
    out = []
    for t in templates:
        # Skip jsDelivr for mutable main manifest.json (jsDelivr caches @main aggressively; use it for pinned tag refs!)
        if not ref_override and "jsdelivr.net" in t and rel_path == "manifest.json":
            continue
        url = t.format(repo=repo, branch=branch, path=rel_path.lstrip("/")) + q
        if url not in out:
            out.append(url)
    return out


def _fetch_bytes(urls, timeout=10, expected_sha256=""):
    last_err = None
    expected = (expected_sha256 or "").lower().strip()
    for url in urls:
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "ElriaMultiBot-Updater/1.0", "Cache-Control": "no-cache"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = resp.read()
                    if not data:
                        continue
                    if expected:
                        actual = sha256_bytes(data)
                        if actual != expected:
                            norm = data.replace(b"\r\n", b"\n")
                            if sha256_bytes(norm) == expected:
                                return norm, url
                            last_err = RuntimeError(f"SHA256 不匹配 ({url})")
                            break  # Don't retry same stale URL; try next mirror
                    return data, url
            except Exception as e:
                last_err = e
                if attempt == 0:
                    time.sleep(0.3)
                continue
    raise RuntimeError(f"所有更新源均无法校验通过: {last_err}")


class AutoUpdater:
    def __init__(self, config_store, log_fn=None):
        self.config_store = config_store
        self.log_fn = log_fn or (lambda acc, msg, level="INFO": None)
        self._lock = threading.Lock()
        self._remote_history = []
        self._last_check = {
            "checked": False,
            "has_update": False,
            "current_version": read_local_version().get("version", "1.0.0"),
            "latest_version": "",
            "changelog": "",
            "released_at": "",
            "changed_files": [],
            "mirror_used": "",
            "error": "",
            "checked_at": 0,
        }

    def _merge_history(self, local_info, remote_history=None):
        merged = []
        seen = set()
        cur_ver_t = parse_version(local_info.get("version", "1.0.0"))

        def _add_entries(entries, default_remote=False):
            for e in entries or []:
                if not isinstance(e, dict):
                    continue
                v = str(e.get("version") or "").strip()
                if not v or v in seen:
                    continue
                seen.add(v)
                items = [str(x).strip() for x in (e.get("items") or []) if str(x).strip()]
                merged.append({
                    "version": v,
                    "date": str(e.get("date") or "").strip(),
                    "items": items,
                    "is_newer": default_remote and (parse_version(v) > cur_ver_t),
                })

        _add_entries(remote_history, default_remote=True)
        _add_entries(local_info.get("history") or [], default_remote=False)
        # Fallback if neither has structured history
        if not merged and local_info.get("changelog"):
            merged.append({
                "version": str(local_info.get("version", "1.0.0")),
                "date": str(local_info.get("released_at", ""))[:10],
                "items": [str(local_info.get("changelog"))],
                "is_newer": False,
            })
        return merged

    def get_status(self):
        with self._lock:
            out = dict(self._last_check)
            rem_hist = list(self._remote_history)
        info = read_local_version()
        out["current_version"] = info.get("version", "1.0.0")
        out["repo"] = info.get("repo", "")
        out["history"] = self._merge_history(info, rem_hist)
        return out

    def check(self):
        info = read_local_version()
        cfg = self.config_store.get()
        custom_mirror = (cfg.get("update") or {}).get("custom_mirror", "")
        urls = _build_urls(info, "manifest.json", custom_mirror=custom_mirror, query=f"t={int(time.time())}")
        try:
            raw, used_url = _fetch_bytes(urls, timeout=8)
            manifest = json.loads(raw.decode("utf-8-sig"))
        except Exception as e:
            res = {
                "checked": True,
                "ok": False,
                "has_update": False,
                "current_version": info["version"],
                "latest_version": "",
                "changelog": "",
                "released_at": "",
                "changed_files": [],
                "mirror_used": "",
                "error": str(e),
                "checked_at": time.time(),
            }
            with self._lock:
                self._last_check = res
            return res

        latest_ver = str(manifest.get("version") or info["version"])
        files_map = manifest.get("files") or {}
        changed = []
        for rel_path, meta in files_map.items():
            if not is_safe_managed_path(rel_path):
                continue
            expected_sha = str((meta or {}).get("sha256") or "").lower()
            local_sha = sha256_file(APP_DIR / rel_path)
            if not expected_sha or local_sha != expected_sha:
                changed.append(rel_path)

        ver_newer = parse_version(latest_ver) > parse_version(info["version"])
        has_update = ver_newer or (parse_version(latest_ver) == parse_version(info["version"]) and len(changed) > 0)
        remote_hist = manifest.get("history") or []
        if not remote_hist and latest_ver and manifest.get("changelog"):
            remote_hist = [{
                "version": latest_ver,
                "date": str(manifest.get("released_at") or "")[:10],
                "items": [str(manifest.get("changelog"))],
            }]
        res = {
            "checked": True,
            "ok": True,
            "has_update": has_update,
            "current_version": info["version"],
            "latest_version": latest_ver,
            "changelog": str(manifest.get("changelog") or ""),
            "released_at": str(manifest.get("released_at") or ""),
            "changed_files": changed,
            "mirror_used": used_url.rsplit("/manifest.json", 1)[0],
            "error": "",
            "checked_at": time.time(),
            "history": self._merge_history(info, remote_hist),
            "_manifest": manifest,
        }
        with self._lock:
            self._remote_history = list(remote_hist)
            self._last_check = {k: v for k, v in res.items() if k != "_manifest"}
        if has_update:
            self.log_fn("系统", f"发现新版本 v{latest_ver}（共 {len(changed)} 个文件待更新）：{res['changelog']}")
        return res

    def apply(self):
        check_res = self.check()
        if not check_res.get("ok"):
            raise RuntimeError(f"无法获取更新清单: {check_res.get('error')}")
        manifest = check_res.get("_manifest") or {}
        files_map = manifest.get("files") or {}
        changed = check_res.get("changed_files") or []
        if not changed and not check_res.get("has_update"):
            return {"ok": True, "updated_files": [], "new_version": check_res["current_version"], "restart_required": False}

        info = read_local_version()
        cfg = self.config_store.get()
        custom_mirror = (cfg.get("update") or {}).get("custom_mirror", "")

        staging_dir = APP_DIR / ".update_staging"
        backup_dir = APP_DIR / ".update_backup"
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(backup_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        backup_dir.mkdir(parents=True, exist_ok=True)

        # 1) Download & SHA-256 verify all changed files into staging (use immutable Git tag ref if provided!)
        downloaded = []
        try:
            target_ver = str(manifest.get("version") or int(time.time()))
            pinned_ref = str(manifest.get("ref") or "").strip()
            for rel_path in changed:
                if not is_safe_managed_path(rel_path):
                    continue
                expected_sha = str((files_map.get(rel_path) or {}).get("sha256") or "").lower()
                urls = _build_urls(info, rel_path, custom_mirror=custom_mirror, query=f"v={target_ver}", ref_override=pinned_ref)
                if pinned_ref:
                    # Also append main branch fallback in case tag propagation lags slightly
                    urls.extend(
                        u for u in _build_urls(info, rel_path, custom_mirror=custom_mirror, query=f"v={target_ver}")
                        if u not in urls
                    )
                data, _ = _fetch_bytes(urls, timeout=15, expected_sha256=expected_sha)
                st_path = staging_dir / rel_path
                st_path.parent.mkdir(parents=True, exist_ok=True)
                st_path.write_bytes(data)
                downloaded.append(rel_path)

            # 2) Backup existing files and swap atomically
            swapped = []
            try:
                for rel_path in downloaded:
                    live_path = APP_DIR / rel_path
                    if live_path.is_file():
                        bk_path = backup_dir / rel_path
                        bk_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(live_path, bk_path)
                    live_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staging_dir / rel_path, live_path)
                    swapped.append(rel_path)
            except Exception:
                # Rollback from backup
                for rel_path in swapped:
                    bk_path = backup_dir / rel_path
                    if bk_path.is_file():
                        shutil.copy2(bk_path, APP_DIR / rel_path)
                raise

            # Update local version.json metadata (LF newlines, syncing latest mirror list too!)
            new_info = read_local_version()
            new_info["version"] = str(manifest.get("version") or new_info["version"])
            new_info["released_at"] = str(manifest.get("released_at") or new_info.get("released_at", ""))
            new_info["changelog"] = str(manifest.get("changelog") or new_info.get("changelog", ""))
            VERSION_FILE.write_bytes((json.dumps(new_info, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

            self.log_fn("系统", f"热更新完成 -> v{new_info['version']}（已更新 {len(downloaded)} 个文件，保留本地账号配置）")
            return {
                "ok": True,
                "updated_files": downloaded,
                "new_version": new_info["version"],
                "restart_required": True,
            }
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
            shutil.rmtree(backup_dir, ignore_errors=True)
