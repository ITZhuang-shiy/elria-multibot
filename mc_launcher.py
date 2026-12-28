import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile

APP_DIR = pathlib.Path(__file__).resolve().parent
MODS_BUNDLE_DIR = APP_DIR / "mods_bundle"
PORTABLE_JRE8_DIR = APP_DIR / "jre8"

JAVA8_MIRROR_DIRS = [
    ("清华 TUNA 镜像", "https://mirrors.tuna.tsinghua.edu.cn/Adoptium/8/jre/x64/windows/"),
    ("南大 NJU 镜像", "https://mirror.nju.edu.cn/adoptium/8/jre/x64/windows/"),
    ("北外 BFSU 镜像", "https://mirrors.bfsu.edu.cn/Adoptium/8/jre/x64/windows/"),
]
JAVA8_OFFICIAL_API = "https://api.adoptium.net/v3/binary/latest/8/ga/windows/x64/jre/hotspot/normal/eclipse?project=jdk"


def offline_uuid(username):
    """Standard Minecraft offline-mode UUID v3 (matches server OfflinePlayer:<name>)."""
    raw = bytearray(hashlib.md5(("OfflinePlayer:" + username).encode("utf-8")).digest())
    raw[6] = (raw[6] & 0x0F) | 0x30
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw))).replace("-", "")


def _is_valid_mc_root(path):
    p = pathlib.Path(path)
    return p.is_dir() and (p / "versions").is_dir() and (p / "libraries").is_dir()


def detect_mc_root(configured=""):
    """Portable .minecraft auto-detector (works on any drive/folder without hardcoded paths)."""
    candidates = []
    if configured and str(configured).strip():
        p = pathlib.Path(str(configured).strip())
        if _is_valid_mc_root(p):
            return p
        if _is_valid_mc_root(p / ".minecraft"):
            return p / ".minecraft"

    # Relative to APP_DIR (typical: unzipped right inside the 艾尔莉雅 client folder!)
    for base in (APP_DIR.parent, APP_DIR, APP_DIR.parent.parent):
        candidates.append(base / ".minecraft")
        if base.is_dir():
            try:
                for child in base.iterdir():
                    if child.is_dir() and child.name not in ("python_embed", "logs", "分发包"):
                        candidates.append(child / ".minecraft")
            except OSError:
                pass

    for c in candidates:
        if _is_valid_mc_root(c):
            return c.resolve()
    return None


def detect_version_name(mc_root, configured=""):
    if not mc_root:
        return ""
    versions_dir = pathlib.Path(mc_root) / "versions"
    if not versions_dir.is_dir():
        return ""

    def _has_json(name):
        return (versions_dir / name / f"{name}.json").is_file()

    if configured and _has_json(configured):
        return configured
    if _has_json("艾尔莉雅"):
        return "艾尔莉雅"

    # Prefer any Forge 1.12.2 version JSON
    fallback = ""
    for d in sorted(versions_dir.iterdir()):
        if not d.is_dir():
            continue
        jf = d / f"{d.name}.json"
        if not jf.is_file():
            continue
        if not fallback:
            fallback = d.name
        try:
            txt = jf.read_text(encoding="utf-8", errors="ignore")
            if "FMLTweaker" in txt or "minecraftforge" in txt:
                return d.name
        except OSError:
            pass
    return fallback


def _probe_java_exe(exe_path):
    p = pathlib.Path(exe_path)
    if not p.is_file():
        return None
    try:
        out = subprocess.check_output(
            [str(p), "-version"],
            stderr=subprocess.STDOUT,
            timeout=12,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).decode("utf-8", errors="ignore")
    except Exception:
        return None
    low = out.lower()
    is_java8 = ('"1.8.' in out) or ("version 1.8." in low) or ("openjdk 8" in low)
    is_64bit = ("64-bit" in low) or ("amd64" in low) or ("x86_64" in low)
    m = re.search(r'version\s+"([^"]+)"', out)
    ver = m.group(1) if m else (out.splitlines()[0].strip()[:40] if out.strip() else "unknown")
    return {
        "path": str(p),
        "version": ver,
        "is_java8": is_java8,
        "is_64bit": is_64bit,
    }


def _is_java8_exe(exe_path):
    info = _probe_java_exe(exe_path)
    return bool(info and info["is_java8"])


def _extract_java_paths_from_text_file(file_path):
    out = []
    p = pathlib.Path(file_path)
    if not p.is_file():
        return out
    try:
        raw = p.read_bytes()[:262144]
        for enc in ("utf-8", "gbk"):
            txt = raw.decode(enc, errors="ignore")
            for m in re.findall(r'([A-Za-z]:\\[^"\r\n<>|*?\t;]+?\\bin\\java(?:w)?\.exe)', txt, flags=re.IGNORECASE):
                cand = pathlib.Path(m.strip())
                if cand.name.lower() == "javaw.exe":
                    alt = cand.with_name("java.exe")
                    if alt.is_file():
                        out.append(alt)
                out.append(cand)
    except OSError:
        pass
    return out


def _collect_java_under_root(root, max_depth=3):
    found = []
    rp = pathlib.Path(root)
    if not rp.is_dir():
        return found

    def _walk(cur, depth):
        exe = cur / "bin" / "java.exe"
        if exe.is_file():
            found.append(exe)
            return
        if depth <= 0:
            return
        try:
            children = sorted(cur.iterdir(), reverse=True)
        except OSError:
            return
        for ch in children:
            if ch.is_dir() and not ch.name.startswith("."):
                _walk(ch, depth - 1)

    _walk(rp, max_depth)
    return found


def detect_java8_detail(configured="", mc_root=None):
    """Auto-detect a valid Java 8 executable (preferring 64-bit) across system, PCL, HMCL, and portable paths."""
    candidates = []
    if configured and str(configured).strip():
        cfg_p = pathlib.Path(str(configured).strip())
        if cfg_p.is_dir():
            candidates.extend(_collect_java_under_root(cfg_p, max_depth=2))
        else:
            candidates.append(cfg_p)

    # 1) Portable jre8 next to app / client (highest priority after manual setting)
    portable_roots = [PORTABLE_JRE8_DIR, APP_DIR.parent / "jre8"]
    if mc_root:
        portable_roots.append(pathlib.Path(mc_root).parent / "jre8")
    for pr in portable_roots:
        candidates.extend(_collect_java_under_root(pr, max_depth=2))

    # 2) PCL / PCL2 launch scripts & configs (often already point to working Java 8!)
    appdata = pathlib.Path(os.environ.get("APPDATA", "")) if os.environ.get("APPDATA") else None
    localappdata = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None
    pcl_dirs = [APP_DIR.parent / "PCL"]
    if mc_root:
        pcl_dirs.insert(0, pathlib.Path(mc_root).parent / "PCL")
    if appdata:
        pcl_dirs.append(appdata / "PCL")
    for pd in pcl_dirs:
        candidates.extend(_extract_java_paths_from_text_file(pd / "LatestLaunch.bat"))
        candidates.extend(_extract_java_paths_from_text_file(pd / "Setup.ini"))
        candidates.extend(_collect_java_under_root(pd / "Java", max_depth=3))

    # 3) Windows Registry (Oracle, Adoptium, AdoptOpenJDK, Zulu, BellSoft, Corretto)
    if os.name == "nt":
        try:
            import winreg

            reg_paths = (
                r"SOFTWARE\JavaSoft\Java Runtime Environment",
                r"SOFTWARE\JavaSoft\Java Development Kit",
                r"SOFTWARE\Eclipse Adoptium\JRE",
                r"SOFTWARE\Eclipse Adoptium\JDK",
                r"SOFTWARE\AdoptOpenJDK\JRE",
                r"SOFTWARE\AdoptOpenJDK\JDK",
                r"SOFTWARE\Azul Systems\Zulu",
                r"SOFTWARE\BellSoft\Liberica",
                r"SOFTWARE\Amazon\Corretto",
            )
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sub in reg_paths:
                    try:
                        with winreg.OpenKey(root, sub) as key:
                            i = 0
                            while True:
                                try:
                                    ver = winreg.EnumKey(key, i)
                                    i += 1
                                    with winreg.OpenKey(key, ver) as vk:
                                        for val_name in ("JavaHome", "InstallationPath"):
                                            try:
                                                jh, _ = winreg.QueryValueEx(vk, val_name)
                                                if jh:
                                                    candidates.append(pathlib.Path(jh) / "bin" / "java.exe")
                                                    break
                                            except OSError:
                                                pass
                                except OSError:
                                    break
                    except OSError:
                        pass
        except Exception:
            pass

    # 4) Environment variables
    for env_k in ("JAVA8_HOME", "JDK8_HOME", "JRE8_HOME", "JAVA_HOME"):
        val = os.environ.get(env_k)
        if val:
            candidates.append(pathlib.Path(val) / "bin" / "java.exe")

    # 5) Common Java & Minecraft launcher runtime directories
    search_roots = [
        pathlib.Path(r"C:\Program Files\Java"),
        pathlib.Path(r"C:\Program Files\Eclipse Adoptium"),
        pathlib.Path(r"C:\Program Files\AdoptOpenJDK"),
        pathlib.Path(r"C:\Program Files\Zulu"),
        pathlib.Path(r"C:\Program Files\BellSoft"),
        pathlib.Path(r"C:\Program Files\Amazon Corretto"),
        pathlib.Path(r"C:\Program Files\Microsoft"),
        pathlib.Path(r"C:\Program Files\Semeru"),
        pathlib.Path(r"C:\Program Files (x86)\Java"),
        pathlib.Path(r"C:\Program Files (x86)\Minecraft Launcher\runtime"),
        pathlib.Path(r"C:\Java"),
        pathlib.Path(r"D:\Java"),
        pathlib.Path(r"E:\Java"),
        pathlib.Path(r"D:\Program Files\Java"),
        pathlib.Path(r"E:\Program Files\Java"),
    ]
    if mc_root:
        search_roots.append(pathlib.Path(mc_root) / "runtime")
    if appdata:
        search_roots.append(appdata / ".minecraft" / "runtime")
        search_roots.append(appdata / ".hmcl" / "java")
    if localappdata:
        search_roots.append(localappdata / "Programs" / "Eclipse Adoptium")
        search_roots.append(localappdata / "Packages" / "Microsoft.4297127D64EC6_8wekyb3d8bbwe" / "LocalCache" / "Local" / "runtime")

    for sr in search_roots:
        candidates.extend(_collect_java_under_root(sr, max_depth=3))

    # 6) All Java executables in system PATH (not just the first)
    if os.name == "nt":
        try:
            where_out = subprocess.check_output(
                ["where", "java"],
                stderr=subprocess.DEVNULL,
                timeout=4,
                creationflags=subprocess.CREATE_NO_WINDOW,
            ).decode("utf-8", errors="ignore")
            for line in where_out.splitlines():
                s = line.strip()
                if s:
                    candidates.append(pathlib.Path(s))
        except Exception:
            pass
    which_java = shutil.which("java")
    if which_java:
        candidates.append(pathlib.Path(which_java))

    seen = set()
    fallback_32 = None
    other_javas = []

    for cand in candidates:
        try:
            res = str(cand.resolve())
        except OSError:
            res = str(cand)
        key = res.lower()
        if key in seen:
            continue
        seen.add(key)
        info = _probe_java_exe(res)
        if not info:
            continue
        if info["is_java8"]:
            if info["is_64bit"]:
                return {
                    "java_path": info["path"],
                    "java_version": info["version"],
                    "java_is_64bit": True,
                    "other_java_found": other_javas[:3],
                }
            if not fallback_32:
                fallback_32 = info
        else:
            other_javas.append(f"Java {info['version']} ({info['path']})")

    if fallback_32:
        return {
            "java_path": fallback_32["path"],
            "java_version": fallback_32["version"],
            "java_is_64bit": False,
            "other_java_found": other_javas[:3],
        }
    return {
        "java_path": "",
        "java_version": "",
        "java_is_64bit": False,
        "other_java_found": other_javas[:3],
    }


def detect_java8(configured="", mc_root=None):
    """Auto-detect a valid 64-bit Java 8 executable on Windows."""
    return detect_java8_detail(configured=configured, mc_root=mc_root).get("java_path", "")


def _resolve_java8_download_sources():
    sources = []
    headers = {"User-Agent": "ElriaMultiBot-JavaInstaller/1.0"}
    for label, dir_url in JAVA8_MIRROR_DIRS:
        try:
            req = urllib.request.Request(dir_url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as r:
                html = r.read().decode("utf-8", errors="ignore")
            zips = sorted(set(re.findall(r"(OpenJDK8U-jre_x64_windows_hotspot_[A-Za-z0-9_.-]+\.zip)", html)))
            if zips:
                sources.append((label, dir_url.rstrip("/") + "/" + zips[-1]))
        except Exception:
            continue
    sources.append(("Adoptium 官方源", JAVA8_OFFICIAL_API))
    return sources


def install_portable_java8(progress_cb=None):
    """Download and extract official Eclipse Temurin OpenJDK 8 JRE x64 into APP_DIR/jre8."""
    def _cb(pct, msg):
        if progress_cb:
            try:
                progress_cb(int(pct), str(msg))
            except Exception:
                pass

    _cb(2, "正在选择最快的国内 Java 8 下载镜像...")
    sources = _resolve_java8_download_sources()
    tmp_zip = APP_DIR / ".jre8_download.zip.tmp"
    tmp_extract = APP_DIR / ".jre8_extract_tmp"
    headers = {"User-Agent": "ElriaMultiBot-JavaInstaller/1.0"}

    downloaded_ok = False
    last_err = None
    for label, url in sources:
        try:
            _cb(5, f"正在连接 {label}...")
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                last_report = 0.0
                with open(tmp_zip, "wb") as f:
                    while True:
                        chunk = resp.read(131072)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        now = time.time()
                        if now - last_report >= 0.35:
                            last_report = now
                            mb_done = done / (1024 * 1024)
                            if total > 0:
                                mb_tot = total / (1024 * 1024)
                                pct = 5 + int(min(1.0, done / total) * 75)
                                _cb(pct, f"正在从 {label} 下载便携版 Java 8：{mb_done:.1f} / {mb_tot:.1f} MB ({int(done * 100 / total)}%)")
                            else:
                                _cb(40, f"正在从 {label} 下载便携版 Java 8：{mb_done:.1f} MB...")
                if total > 0 and done < total:
                    raise RuntimeError(f"下载不完整 ({done}/{total} bytes)")
            downloaded_ok = True
            break
        except Exception as e:
            last_err = f"{label}: {e}"
            try:
                if tmp_zip.is_file():
                    tmp_zip.unlink()
            except OSError:
                pass
            continue

    if not downloaded_ok:
        raise RuntimeError(f"便携版 Java 8 下载失败（所有镜像均不可用）：{last_err}")

    try:
        _cb(83, "下载完成，正在解压便携版 Java 8...")
        shutil.rmtree(tmp_extract, ignore_errors=True)
        tmp_extract.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            names = zf.namelist()
            if not any(n.lower().endswith("/bin/java.exe") or n.lower() == "bin/java.exe" for n in names):
                raise RuntimeError("压缩包内未找到 bin/java.exe，安装包可能损坏")
            zf.extractall(tmp_extract)

        # Locate folder directly containing bin/java.exe
        jre_root = None
        if (tmp_extract / "bin" / "java.exe").is_file():
            jre_root = tmp_extract
        else:
            for ch in tmp_extract.iterdir():
                if ch.is_dir() and (ch / "bin" / "java.exe").is_file():
                    jre_root = ch
                    break
        if not jre_root:
            raise RuntimeError("解压后未找到有效的 Java 8 目录结构")

        _cb(93, "正在部署并校验 Java 8 运行环境...")
        if PORTABLE_JRE8_DIR.exists():
            shutil.rmtree(PORTABLE_JRE8_DIR, ignore_errors=True)
        if jre_root == tmp_extract:
            tmp_extract.rename(PORTABLE_JRE8_DIR)
        else:
            shutil.move(str(jre_root), str(PORTABLE_JRE8_DIR))

        java_exe = PORTABLE_JRE8_DIR / "bin" / "java.exe"
        info = _probe_java_exe(java_exe)
        if not info or not info["is_java8"]:
            raise RuntimeError("解压后的 java.exe 校验失败，请重试")

        _cb(100, f"便携版 Java 8 ({info['version']}) 安装成功！")
        return str(java_exe.resolve())
    finally:
        try:
            if tmp_zip.is_file():
                tmp_zip.unlink()
        except OSError:
            pass
        shutil.rmtree(tmp_extract, ignore_errors=True)


def _rule_allows_windows(rules):
    if not rules:
        return True
    allowed = False
    for rule in rules:
        action = rule.get("action")
        os_info = rule.get("os")
        if os_info is None:
            matched = True
        else:
            matched = os_info.get("name") == "windows"
        if matched:
            allowed = action == "allow"
    return allowed


def _maven_path(coord, classifier=None):
    parts = coord.split(":")
    if len(parts) < 3:
        return None
    group, artifact, version = parts[0], parts[1], parts[2]
    cls = classifier or (parts[3] if len(parts) >= 4 else None)
    fname = f"{artifact}-{version}-{cls}.jar" if cls else f"{artifact}-{version}.jar"
    return pathlib.Path(*group.split(".")) / artifact / version / fname


def _ensure_natives(mc_root, version_name, all_libs):
    natives_dir = pathlib.Path(mc_root) / "versions" / version_name / f"{version_name}-natives"
    natives_dir.mkdir(parents=True, exist_ok=True)
    # If lwjgl64.dll already exists, natives are ready
    if (natives_dir / "lwjgl64.dll").is_file():
        return natives_dir

    libs_root = pathlib.Path(mc_root) / "libraries"
    for lib in all_libs:
        if not _rule_allows_windows(lib.get("rules")):
            continue
        natives_map = lib.get("natives")
        if not isinstance(natives_map, dict) or "windows" not in natives_map:
            continue
        cls = str(natives_map["windows"]).replace("${arch}", "64")
        rel = None
        dl_cls = ((lib.get("downloads") or {}).get("classifiers") or {}).get(cls)
        if isinstance(dl_cls, dict) and dl_cls.get("path"):
            rel = pathlib.Path(dl_cls["path"])
        else:
            rel = _maven_path(lib.get("name", ""), classifier=cls)
        if not rel:
            continue
        jar_path = libs_root / rel
        if not jar_path.is_file():
            continue
        excludes = (lib.get("extract") or {}).get("exclude") or ["META-INF/"]
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                for member in zf.namelist():
                    if member.endswith("/") or any(member.startswith(ex) for ex in excludes):
                        continue
                    out = natives_dir / member
                    out.parent.mkdir(parents=True, exist_ok=True)
                    if not out.is_file():
                        with zf.open(member) as src, open(out, "wb") as dst:
                            shutil.copyfileobj(src, dst)
        except Exception:
            pass
    return natives_dir


def find_mythos_mod(mc_root):
    if not mc_root:
        return None
    mods_dir = pathlib.Path(mc_root) / "mods"
    if not mods_dir.is_dir():
        return None
    for f in sorted(mods_dir.glob("MythosScript*.jar"), reverse=True):
        if f.is_file():
            return f
    return None


def find_bundled_mod():
    if not MODS_BUNDLE_DIR.is_dir():
        return None
    for f in sorted(MODS_BUNDLE_DIR.glob("MythosScript*.jar"), reverse=True):
        if f.is_file():
            return f
    return None


def ensure_mythos_mod(mc_root, log_fn=None):
    existing = find_mythos_mod(mc_root)
    if existing:
        return existing, False
    bundled = find_bundled_mod()
    if not bundled:
        return None, False
    mods_dir = pathlib.Path(mc_root) / "mods"
    mods_dir.mkdir(parents=True, exist_ok=True)
    dst = mods_dir / bundled.name
    shutil.copy2(bundled, dst)
    if log_fn:
        log_fn("系统", f"已自动安装内置模组到游戏 mods 目录: {dst.name}")
    return dst, True


class ManagedProcess:
    def __init__(self, username, popen, log_path):
        self.username = username
        self.popen = popen
        self.pid = popen.pid
        self.log_path = log_path
        self.started_at = time.time()

    @property
    def alive(self):
        return self.popen.poll() is None


class MinecraftLauncher:
    def __init__(self, config_store, log_fn=None):
        self.config_store = config_store
        self.log_fn = log_fn or (lambda acc, msg: None)
        self._lock = threading.RLock()
        self._procs = {}  # username_lower -> ManagedProcess
        self._cached_java_detail = None
        self._cached_java_cfg_key = None
        self._java_install_state = {
            "installing": False,
            "percent": 0,
            "message": "",
            "error": "",
        }

    def get_java_install_state(self):
        with self._lock:
            return dict(self._java_install_state)

    def start_install_portable_java8(self):
        with self._lock:
            if self._java_install_state["installing"]:
                return dict(self._java_install_state)
            self._java_install_state = {
                "installing": True,
                "percent": 1,
                "message": "正在准备下载便携版 Java 8...",
                "error": "",
            }

        def _worker():
            last_logged = {"pct": -10}

            def _progress(pct, msg):
                with self._lock:
                    self._java_install_state["percent"] = pct
                    self._java_install_state["message"] = msg
                if pct - last_logged["pct"] >= 20 or pct in (5, 83, 100):
                    last_logged["pct"] = pct
                    self.log_fn("系统", msg)

            try:
                java_exe = install_portable_java8(progress_cb=_progress)
                with self._lock:
                    self._cached_java_detail = None
                    self._cached_java_cfg_key = None
                    self._java_install_state = {
                        "installing": False,
                        "percent": 100,
                        "message": f"安装完成: {java_exe}",
                        "error": "",
                    }
                self.log_fn("系统", f"便携版 Java 8 已就绪: {java_exe}")
            except Exception as e:
                with self._lock:
                    self._java_install_state = {
                        "installing": False,
                        "percent": 0,
                        "message": "",
                        "error": str(e),
                    }
                self.log_fn("系统", f"便携版 Java 8 安装失败: {e}")

        threading.Thread(target=_worker, name="InstallJava8", daemon=True).start()
        return self.get_java_install_state()

    def resolve_environment(self, force_refresh=False):
        cfg = self.config_store.get()
        c = cfg.get("client") or {}
        mc_root = detect_mc_root(c.get("mc_root", ""))
        ver_name = detect_version_name(mc_root, c.get("version_name", "")) if mc_root else ""
        cfg_key = (str(c.get("java_path", "") or "").strip(), str(mc_root or ""))
        with self._lock:
            need_probe = force_refresh or self._cached_java_detail is None or cfg_key != self._cached_java_cfg_key
        if need_probe:
            detail = detect_java8_detail(c.get("java_path", ""), mc_root=mc_root)
            with self._lock:
                self._cached_java_detail = detail
                self._cached_java_cfg_key = cfg_key
        else:
            with self._lock:
                detail = dict(self._cached_java_detail)

        mod_file = find_mythos_mod(mc_root) if mc_root else None
        bundled_mod = find_bundled_mod()
        return {
            "mc_root": str(mc_root) if mc_root else "",
            "mc_root_ok": mc_root is not None,
            "version_name": ver_name,
            "version_ok": bool(ver_name),
            "java_path": detail.get("java_path", ""),
            "java_version": detail.get("java_version", ""),
            "java_is_64bit": bool(detail.get("java_is_64bit", False)),
            "other_java_found": list(detail.get("other_java_found") or []),
            "java_ok": bool(detail.get("java_path")),
            "java_install": self.get_java_install_state(),
            "mod_installed": mod_file is not None,
            "mod_file": mod_file.name if mod_file else "",
            "bundled_mod_available": bundled_mod is not None,
        }

    def install_bundled_mod(self):
        env = self.resolve_environment()
        if not env["mc_root_ok"]:
            raise FileNotFoundError("未找到 .minecraft 游戏目录，请先在「多开与连接」中设置游戏目录")
        mod_file, copied = ensure_mythos_mod(env["mc_root"], log_fn=self.log_fn)
        if not mod_file:
            raise FileNotFoundError("未找到内置 MythosScript 模组包，请确认 mods_bundle 目录完整")
        return {"ok": True, "mod_file": mod_file.name, "copied": copied}

    def build_command(self, username, auto_connect=True):
        """Build portable Forge 1.12.2 launch command dynamically from version JSONs (zero hardcoded paths)."""
        cfg = self.config_store.get()
        client_cfg = cfg["client"]
        server_cfg = cfg["server"]

        env = self.resolve_environment()
        if not env["mc_root_ok"]:
            raise FileNotFoundError("未自动检测到 .minecraft 目录，请把本软件解压到游戏客户端目录（与 .minecraft 同级），或在「多开与连接」中手动指定目录")
        if not env["version_ok"]:
            raise FileNotFoundError(f"在 {env['mc_root']}\\versions 下未找到可用的 Forge 1.12.2 版本配置")
        if not env["java_ok"]:
            raise FileNotFoundError("未检测到 Java 8！请安装 64 位 Java 8 或在「多开与连接」中手动指定 java.exe 路径")

        mc_root = pathlib.Path(env["mc_root"])
        ver_name = env["version_name"]
        java_exe = env["java_path"]

        if client_cfg.get("auto_install_mod", True):
            ensure_mythos_mod(mc_root, log_fn=self.log_fn)

        ver_json_path = mc_root / "versions" / ver_name / f"{ver_name}.json"
        child_json = json.loads(ver_json_path.read_text(encoding="utf-8-sig"))
        parent_name = child_json.get("inheritsFrom")
        parent_json = {}
        if parent_name:
            pj_path = mc_root / "versions" / parent_name / f"{parent_name}.json"
            if pj_path.is_file():
                parent_json = json.loads(pj_path.read_text(encoding="utf-8-sig"))

        main_class = child_json.get("mainClass") or parent_json.get("mainClass") or "net.minecraft.launchwrapper.Launch"
        asset_index = (
            (child_json.get("assetIndex") or {}).get("id")
            or child_json.get("assets")
            or (parent_json.get("assetIndex") or {}).get("id")
            or parent_json.get("assets")
            or "1.12"
        )
        jar_ver = child_json.get("jar") or parent_name or ver_name
        client_jar = mc_root / "versions" / jar_ver / f"{jar_ver}.jar"
        if not client_jar.is_file():
            client_jar = mc_root / "versions" / ver_name / f"{ver_name}.jar"

        # Merge libraries: child (Forge) first so Forge versions override vanilla libraries
        child_libs = child_json.get("libraries") or []
        parent_libs = parent_json.get("libraries") or []
        all_libs = list(child_libs) + list(parent_libs)
        libs_root = mc_root / "libraries"

        cp_entries = []
        seen_ga = set()
        seen_paths = set()

        for lib in all_libs:
            if not _rule_allows_windows(lib.get("rules")):
                continue
            # Skip natives-only entries from classpath (they are extracted to natives dir)
            if lib.get("natives") and not ((lib.get("downloads") or {}).get("artifact")):
                continue
            name = str(lib.get("name") or "")
            parts = name.split(":")
            if len(parts) < 3:
                continue
            ga_key = (parts[0], parts[1], parts[3] if len(parts) >= 4 else "")
            if ga_key in seen_ga:
                continue

            dl_art = (lib.get("downloads") or {}).get("artifact")
            if isinstance(dl_art, dict) and dl_art.get("path"):
                rel = pathlib.Path(dl_art["path"])
            else:
                rel = _maven_path(name)
            if not rel:
                continue
            jar_path = libs_root / rel
            if not jar_path.is_file():
                continue
            # Skip tiny placeholder jars (e.g. 22-byte lwjgl-platform stub)
            if lib.get("natives") and jar_path.stat().st_size < 100:
                continue

            p_str = str(jar_path.resolve())
            if p_str.lower() not in seen_paths:
                seen_paths.add(p_str.lower())
                seen_ga.add(ga_key)
                cp_entries.append(p_str)

        if client_jar.is_file():
            cp_entries.append(str(client_jar.resolve()))

        natives_dir = _ensure_natives(mc_root, ver_name, all_libs)
        xmx = max(768, int(client_cfg.get("xmx_mb", 1280) or 1280))

        jvm_args = [
            "-XX:HeapDumpPath=MojangTricksIntelDriversForPerformance_javaw.exe_minecraft.exe.heapdump",
            f"-Djava.library.path={natives_dir}",
            "-cp",
            os.pathsep.join(cp_entries),
            "-XX:-OmitStackTraceInFastThrow",
            "-Djdk.lang.Process.allowAmbiguousCommands=True",
            "-Dfml.ignoreInvalidMinecraftCertificates=True",
            "-Dfml.ignorePatchDiscrepancies=True",
            f"-Xmx{xmx}m",
            "-Xms256m",
            "-XX:+UnlockExperimentalVMOptions",
            "-XX:+UseG1GC",
            "-XX:G1NewSizePercent=20",
            "-XX:G1ReservePercent=20",
            "-XX:G1HeapRegionSize=32M",
            "-XX:MaxGCPauseMillis=50",
            "-XX:+PerfDisableSharedMem",
            "-XX:+ParallelRefProcEnabled",
            "-Dlog4j2.formatMsgNoLookups=true",
            "-Dsun.stdout.encoding=GBK",
            "-Dsun.stderr.encoding=GBK",
        ]

        game_args = [
            "--username", str(username),
            "--version", ver_name,
            "--gameDir", str(mc_root),
            "--assetsDir", str(mc_root / "assets"),
            "--assetIndex", str(asset_index),
            "--uuid", offline_uuid(username),
            "--accessToken", "0",
            "--userType", "legacy",
            "--tweakClass", "net.minecraftforge.fml.common.launcher.FMLTweaker",
            "--versionType", "Forge",
            "--width", str(int(client_cfg.get("width", 640) or 640)),
            "--height", str(int(client_cfg.get("height", 360) or 360)),
        ]
        if auto_connect and server_cfg.get("host"):
            game_args.extend(["--server", str(server_cfg["host"]).strip(), "--port", str(int(server_cfg.get("port", 25565) or 25565))])

        return [java_exe] + jvm_args + [main_class] + game_args

    def get_process(self, username):
        with self._lock:
            mp = self._procs.get(username.lower())
            if mp and not mp.alive:
                return None
            return mp

    def is_managed_running(self, username):
        return self.get_process(username) is not None

    def launch(self, username, auto_connect=True):
        key = username.lower()
        with self._lock:
            existing = self._procs.get(key)
            if existing and existing.alive:
                return existing.pid

            env = self.resolve_environment()
            cmd = self.build_command(username, auto_connect=auto_connect)
            cfg = self.config_store.get()
            mc_root = pathlib.Path(env["mc_root"])
            log_dir = APP_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"client_{username}.log"

            creationflags = 0
            startupinfo = None
            if os.name == "nt":
                creationflags = subprocess.CREATE_NO_WINDOW
                if cfg["client"].get("minimize_windows"):
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE

            log_fh = open(log_path, "wb")
            try:
                popen = subprocess.Popen(
                    cmd,
                    cwd=str(mc_root),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                    startupinfo=startupinfo,
                )
            finally:
                log_fh.close()

            mp = ManagedProcess(username, popen, log_path)
            self._procs[key] = mp
            self.log_fn(username, f"已拉起客户端进程 (PID={mp.pid}, 内存上限 {cfg['client'].get('xmx_mb', 1280)}MB)")
            return mp.pid

    def stop(self, username, mcp_client=None, external_pid=None):
        key = username.lower()
        with self._lock:
            mp = self._procs.get(key)
        target_pid = mp.pid if (mp and mp.alive) else external_pid
        if mcp_client and target_pid:
            try:
                mcp_client.client_op("exit", pid=target_pid)
                self.log_fn(username, f"已请求客户端优雅退出 (PID={target_pid})")
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    if mp and not mp.alive:
                        break
                    time.sleep(0.3)
            except Exception:
                pass

        if mp and mp.alive:
            try:
                mp.popen.terminate()
                mp.popen.wait(timeout=4)
            except Exception:
                try:
                    mp.popen.kill()
                except Exception:
                    pass
            self.log_fn(username, f"已结束客户端进程 (PID={mp.pid})")
        elif external_pid and os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(external_pid), "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            self.log_fn(username, f"已结束外部客户端进程 (PID={external_pid})")

        with self._lock:
            self._procs.pop(key, None)

    def stop_all(self, mcp_client=None):
        with self._lock:
            keys = list(self._procs.keys())
        for k in keys:
            with self._lock:
                mp = self._procs.get(k)
            if mp:
                self.stop(mp.username, mcp_client=mcp_client)
