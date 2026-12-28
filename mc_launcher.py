import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile

APP_DIR = pathlib.Path(__file__).resolve().parent
MODS_BUNDLE_DIR = APP_DIR / "mods_bundle"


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


def _is_java8_exe(exe_path):
    p = pathlib.Path(exe_path)
    if not p.is_file():
        return False
    try:
        out = subprocess.check_output(
            [str(p), "-version"],
            stderr=subprocess.STDOUT,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).decode("utf-8", errors="ignore")
        return '"1.8.' in out or "version 1.8." in out
    except Exception:
        return False


def detect_java8(configured="", mc_root=None):
    """Auto-detect a valid 64-bit Java 8 executable on Windows."""
    candidates = []
    if configured and str(configured).strip():
        candidates.append(pathlib.Path(str(configured).strip()))

    # 1) Windows Registry JavaSoft JRE/JDK 1.8
    if os.name == "nt":
        try:
            import winreg

            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for sub in (
                    r"SOFTWARE\JavaSoft\Java Runtime Environment",
                    r"SOFTWARE\JavaSoft\Java Development Kit",
                    r"SOFTWARE\Eclipse Adoptium\JRE",
                    r"SOFTWARE\Eclipse Adoptium\JDK",
                ):
                    try:
                        with winreg.OpenKey(root, sub) as key:
                            i = 0
                            while True:
                                try:
                                    ver = winreg.EnumKey(key, i)
                                    i += 1
                                    if ver.startswith("1.8") or ver.startswith("8."):
                                        with winreg.OpenKey(key, ver) as vk:
                                            jh, _ = winreg.QueryValueEx(vk, "JavaHome")
                                            if jh:
                                                candidates.append(pathlib.Path(jh) / "bin" / "java.exe")
                                except OSError:
                                    break
                    except OSError:
                        pass
        except Exception:
            pass

    # 2) Environment variables
    for env_k in ("JAVA8_HOME", "JDK8_HOME", "JAVA_HOME"):
        val = os.environ.get(env_k)
        if val:
            candidates.append(pathlib.Path(val) / "bin" / "java.exe")

    # 3) Common install folders + portable jre8 next to launcher/.minecraft
    search_roots = [
        pathlib.Path(r"C:\Program Files\Java"),
        pathlib.Path(r"C:\Program Files\Eclipse Adoptium"),
        pathlib.Path(r"C:\Program Files\AdoptOpenJDK"),
        pathlib.Path(r"C:\Program Files\Zulu"),
        APP_DIR / "jre8",
        APP_DIR.parent / "jre8",
    ]
    if mc_root:
        search_roots.append(pathlib.Path(mc_root).parent / "jre8")
        search_roots.append(pathlib.Path(mc_root).parent / "PCL" / "Java")
    for sr in search_roots:
        if (sr / "bin" / "java.exe").is_file():
            candidates.append(sr / "bin" / "java.exe")
        elif sr.is_dir():
            try:
                for child in sorted(sr.iterdir(), reverse=True):
                    if child.is_dir() and ("1.8" in child.name or "8u" in child.name or "jre8" in child.name.lower() or "jdk8" in child.name.lower()):
                        candidates.append(child / "bin" / "java.exe")
            except OSError:
                pass

    # 4) System PATH
    which_java = shutil.which("java")
    if which_java:
        candidates.append(pathlib.Path(which_java))

    seen = set()
    for cand in candidates:
        try:
            res = str(cand.resolve())
        except OSError:
            res = str(cand)
        if res.lower() in seen:
            continue
        seen.add(res.lower())
        if _is_java8_exe(res):
            return res
    return ""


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
        self._cached_java8 = ""

    def resolve_environment(self, force_refresh=False):
        cfg = self.config_store.get()
        c = cfg.get("client") or {}
        mc_root = detect_mc_root(c.get("mc_root", ""))
        ver_name = detect_version_name(mc_root, c.get("version_name", "")) if mc_root else ""
        if force_refresh or not self._cached_java8 or (c.get("java_path") and c.get("java_path") != self._cached_java8):
            self._cached_java8 = detect_java8(c.get("java_path", ""), mc_root=mc_root)
        mod_file = find_mythos_mod(mc_root) if mc_root else None
        bundled_mod = find_bundled_mod()
        return {
            "mc_root": str(mc_root) if mc_root else "",
            "mc_root_ok": mc_root is not None,
            "version_name": ver_name,
            "version_ok": bool(ver_name),
            "java_path": self._cached_java8,
            "java_ok": bool(self._cached_java8),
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
