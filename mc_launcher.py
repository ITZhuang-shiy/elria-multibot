import base64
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
AFK_GAMEDIR = APP_DIR / "afk_gamedir"

_AFK_PREP_LOCK = threading.Lock()

# Purely cosmetic / audio / visual mods safely skipped in isolated AFK Lite mode
# (never touches user's original .minecraft/mods!)
COSMETIC_MOD_SKIP_PREFIXES = (
    "wwe",
    "bajaudiocompat",
    "geckolib",
    "optifine",
    "greatscrollabletooltips",
    "dragontooltipbridge",
    "clienteffects",
    "howecraft-questclient",
    "customskinloader",
    "easiervillagertrading",
    "fsword-wings",
)

AFK_LITE_MOD_NAME = "ElriaAfkLite-1.0.0.jar"
AFK_LITE_MOD_SHA256 = "71052c967d6e6f3f63481e268270e7eade5ce066d198808ac9817879e2b6c0aa"
AFK_LITE_MOD_B64 = (
    "UEsDBBQACAgIADS/nF0AAAAAAAAAAAAAAAAJAAQATUVUQS1JTkYv/soAAAMAUEsHCAAAAAACAAAAAAAAAFBLAwQUAAgICAA0v5xd"
    "AAAAAAAAAAAAAAAAFAAAAE1FVEEtSU5GL01BTklGRVNULk1G803My0xLLS7RDUstKs7Mz7NSMNQz4OVyLkpNLElN0XWqBAqY6xno"
    "GRoqaDjmJlbl5+kl5+cqeOYl62nycvFyAQBQSwcIkifOG0EAAABAAAAAUEsDBAoAAAgAADS/nF0AAAAAAAAAAAAAAAAEAAAAY29t"
    "L1BLAwQKAAAIAAA0v5xdAAAAAAAAAAAAAAAACgAAAGNvbS9lbHJpYS9QSwMECgAACAAANL+cXQAAAAAAAAAAAAAAABIAAABjb20v"
    "ZWxyaWEvYWZrbGl0ZS9QSwMEFAAICAgANL+cXQAAAAAAAAAAAAAAACQAAABjb20vZWxyaWEvYWZrbGl0ZS9FbHJpYUFma0xpdGUu"
    "Y2xhc3OlWQl8HNV5/3/alWYsj21Z8iUf8mLAyJKstXxbMsI6jbAk21ohYzkgxqtZeazVjpjdtWwaoAmQNAlJSQlpZWggEHBL0wRf"
    "QoSYkrg1R1paSpoQ2tIbeqZpm7bQGtz/m1mtJFvGhvpnz5v53vvu861f+eA7zwNYK9F85CCgIWggF3mCgv3mATMcNxN94e1791vR"
    "lCBvs52wU7WCQOmKrmnQMU1DvoHpMAQlUWcgbMVd2wybsf64nbLCTeqrLtbfyg/BdIVrm3H7dqtXIN0Kf6aBWQo5L2bacatXgWYb"
    "KFSg6YOudcC2htqcXkvB5xiYq+DTYpt2mclGZyihoPMNLEAxT6fsaH+Dk06kLJfEW9TeIgOLFYbW1F5X39rUOA0lWKohZOAKLBOU"
    "JqxUeMBOWFHXjKVijttnhanDgJMIt41BmxWUPJu6mto7e+pvjAjWtU6BFxuIj+FaB6xEap+Z6I1bbrhJfdSnkzX5uApXa1hu4BqU"
    "CtZ8DBoC3bX67KSn4dzS1vPdU6NcUoZyDRUGVqJykgcjh4g3QMc5afpxro9sO+Edrp1IRVKuZQ7UaFglmD8BJ8XNvvq0He+13HyE"
    "EdCxRrBhz0S/3hzqtlxnpWsleChU17wtpKAhK2HupUNDpSmTuqWaB5PXKgrrDKzHBvrbHBwkhmDlRD18hjUrLgBlZKhRXt1koFp5"
    "XCOvnuYdEUV2syJ7rWBxacvFkXVcJ1hSEWJcJZOh5k2hlMO/fX1xK5QJtRWKVp2BejTQ2CnHxxfMKb2QKj3ahGYNWw1cjxZB0RQW"
    "pZCD6iueOM9hY4p25WMbWjW0GWjHdsGs8SMNcTNJlxfQeI1WNG66Vm+zbcUvw2SuFYszHMLecYq5Ex0aIgY6ceMk9046J5iRtFJ1"
    "0ShtY9NzgmBp94ouDbuY2eM47U4kHd3nYTQdjFqDKdtJKB12G+jGHsHsCeK2Wal9DglvmULePa3naTqlBj4FqnCzUuEWwYKLndFw"
    "q2Dp+XL6e1lBdeylMsy8ymzmVUbjNrOrMpvwSpleAxZidB7zst0coC2uvoTJfRU07Jucc95BHfsFRiydiPZsqFpbtarnoI44IbTU"
    "BK46EgYcDAryY3Ziatv5XPZcnvcztlMZ4xpIglk/Y2DrBJ6ChRdH03GA52PKz0rqdWt7hnQcZIAm++3BDi/XdzluvFcJfruBX8An"
    "VWGm4Jlguu5jy+1HrRL7TgN34Rdp0VhkMlNB8UURdXx6ouDrV/e4Ou4hKJp2WaNSkahrWV7n+IyBzyryM2MNE7d0fG4igbVVPZaO"
    "LwhyhxRrhfhFA19SiHkxTxod909E2LC255COX1EOZuhErFSKmiYV3lcMPKjwZsS2TtjR8auCsimDMpk5Ujn5/PA4u7Vr1q3qsXU8"
    "RDXi9oCdanZ51DVTXsf8dQNfUwxnxVon7el4VKntkahaR+9W9UR1PMY651fxRvYYMxG1GvalE/2e6N8w8IRPqWPSCR1HssJsXL1x"
    "Y5XS/TfpskEznbS2J1qdJFtoNO0R+S0D31REZsd2XLBbhm8Z+LbqWQHLpceOCq49r800exOCKtqs3078gBXKhnIoEwPM8ZDfNWmm"
    "44Ll55HomHDMcfqTxDN7D1VqODlWv72I6tznOkOqfel45kOJqIEmRHkdtzqkWsezqg1957wKPdacL9qXVA5918Apb+ayEsm0a43z"
    "ULXvdwy8gO8x4OzEAaef5WjTFPT3fDjLDGgaTuN3NfyegTN4UVD34WOIimBvFAl3crry5pCrGrzYzH4zMQb3mUkl1CXmoqmI7VCo"
    "FOplvKLhBwZ+Xwm14WPSoSiRzrqOzny8ij/U8EcGXsMfs2eQQDg+tL8vHnY4c3Bh9A7GzUOsWHaygSGQUvMoJ9puhflDA3+i0HQ7"
    "WUcPHLDy8WNF7o1JlOzEYDoV3mYd2uuYbq868qaBP8WfeTQJVuOpaqEtK7p1vMXWdF4Q7fAHjtAAh9vQylovev5SRc9fqSGm+8OC"
    "ZSf+xsDf4u8oMlsI4/MSwZYBKcR3DPw9/oEthpWl3nHilkkh502B360mk534JwP/jH9h4PF8i/L1VGdb/JvAvxr4mRq259a1tm7f"
    "1dPYUbd1e3vD9o4m9bpLXS3+3cB/4Oe0LMXOTDdFpRd2UdWB/8vAf6sZTONR1YHz0Yf3DPyPgk1POa3OkOU20OU6zlKbXtfscxJR"
    "x/XOfWDgHG8A0KNOImXaCbJZNKkb7TPdiHVb2mL9qlnBW8jLkmNIQEVeoKm9UZdclrStabvBSSRUDrKDi8bSp1wad8zeTiY8yeoy"
    "jfKxA/TzRC78PwfzZYbM1GSWIQUye9IwwKLCYsMYTcYta1DFxg0cr6Ro0njVoq4vbnqQETk+tchcCuRdrCpNP37yZb4s0KTYkIWy"
    "iAV1nEDWq/l9E1w85ezZrcsSdqksYY7o+bJUQppcYcgyuXISXSVYn7p3KLrZj9Ip6E4awDMnaxThqw1ZLteoxEqkusx42vJyriVf"
    "VkiZJuWGVMhKtqVx5DYzxXkqwEpAq5W2tPhnw4asUgcDA+ZBXVYzXbIa1MXjzlCjFwwNDAa+DemylqZOuWmGRpmsN2SDbGQIUYkd"
    "LquBm2IV2DiFFpdzKalRbqg2pEb5wBg03aSVtXiwgYnNoGllGWtPD+y13E7Tn6pVz/Dmo8u4AYab21pbxi7NpgoGr9zx3sCIiKTM"
    "aH+bOZghXNzBu689YHXZ3vxel0g4KQ+F8b/qEsx4xb7Ko3y9f+Ws0aSRyTnFxMb6FrH7EmaKTUpQf8GUt7ms9qMNeoKG/w+RzLhK"
    "+9Pn2c4kaL6UfS+jtXlmrvkot/1Iem8y6tp7LR+fsb6Zo5z/i0l+xEm7UavZVs6aPbEbVCq1BFde2kmkmMuOYfeO5W3mhxaGVcK7"
    "p8z06GZv4SxQByw3ySAgYlXlqkre72f6w2XE7uUEFj8UYNUStjYzqsqNCqUOa8BJWV0+HoNHysithbXQ9ZxjJTXhRa/qI5uX2XDh"
    "7OA1bk16BJUfLUQ1ocmuuCQORZ+IhSvYqXKocgEWqt+G+LZQ/ZrgrT/zvnPUr1neOiuzFmbWuZl1gXc+R92pvJWXFG/9bGb9UmZ9"
    "MLN+LbM+kVm/6a0aW1Qu8mj8zfy6gXDhWlL2DA0eOAlNPWaoR4F6FKnHvKOes671pM3jcw6C1GIalmAmSlCEpZQtxBO1ch1yPLq3"
    "IuDpGz6GhYcRPHoMS8pGcOUxrHgO4d3PoKpw9QjWHsPGEdQU1vJ1BFtG0KgY5XiM5kH1tpVkV0mRV5FRFd9WyxZCA2BjrOOL0qKe"
    "6+fVRTDD+WHy1RTn8raK52sD64Nzg0sew7KKucHV1bllxbkjuKE6rzgvOIIdxXlPV+fdE5Qj596Sp2mGOeq3MnRlJCjxyKwjdAOV"
    "3Yhl2MTdalxD2Epc60kSRuAD6Jo0iJzjoTwN2/jhfWscCfjoOkcyOT6cRmzyFGymxLxzZyR+lAopVmsmSbw8K3HgFLaN4KaM1J8Y"
    "l/rNjNSlWIGeSVLXEdpAlzRiOZq424xywqrQcqHUoamk7plK6q207KmxyJFn+cYklvllJ6AdRj6XGcP0dKE5imhrWXnuKfTtDhTa"
    "kd3Bwv7IKAZO4rYsNK2gQ4QeOok7stBPKejdPvTeLPSXFPTzPvS+LPSXFfTLPvSBwq+SZ1tZRWbv19TeYX/v4Sz0EQX9ug99PAt9"
    "UkF/w4c+RR1uO+OpcseLmF0WZCYcw28XPq0iU31pjN/CY/w6gmWtY9tjAT3CKC4fwehYJKtEfpvj5Am8g597q++hWzCfzzZGdDtP"
    "7GR6d9A7EfqnE7twIwYYgXfjJnwOu/EIunESe/AD3sZ+Qsy36Oe3mVzvYC8n5Cjp9pFyL96FhfcRk3nY53mYoTiTgJeVB7Ftxjky"
    "old19ThRQgdeLy1+8AXu9INP3mCiDo97keXgOd+xfKdVhEGYM4Ln2ypeJKT8BL5/DC89iTfKdp/AvOCtrBGB2lH8wTDmjuL1Ycwa"
    "xY+GMa2gYRQ/qT2C3OrgkmGsJ6GiwwiXcS04DC14BEFVZyYUhT+nDdXuCP7CN2PZElWDTuCBM4iXKVaPsDhxLSgdPIxutVExgr+u"
    "DhYHz2AbP5864+0/VRwMjOBtvj18BovUUhxUdIehF5QcQZ5XeP7Rl2MOl8d9tMeLg7kZ+LAHuKNCkTkarD2Gnw5jNSH3nkG5WsbZ"
    "Li5mVv7bCP5zBO9W5xbnFv7vCN4fRm6g1iOwhAQ8e4k8iUGaQelx3xlYalFUXkQ3c94nvSVLmoTOoEqVK0Va5X6RkM/7h1GsXvO8"
    "15nqVffY5QVV3SBojuSPiqFsnkv7th1lHa1nFN2ME/KSvCqvSSGLeLn8iPFYwQGSqyyW171vPz7f5G0QiGMGI3Emy1QhC1UxbiNW"
    "irUvzVg9gAoc4qnbsYVltx53MnLvIo9Pk8unGKF3Yz/u4e69+Cqb00MsdifwBTyP+3AaX8QrbFQ/xP28tX6Z97IHOAR8RabjMOV6"
    "SBbhYVmMR6UEX5dyPCbr8LhU4xssPU/ITjwpETwln8C35JP4ttyFp+UzOCr345g8iOPyCDV5ASflNJ6Vl/CcvIpT8hq+K6/je9Tu"
    "Bfkxvu/lxn1YMAPTz2I2K9xZrJR65oR0MTvOcTPIVcNpbomqf7qULDmr/u8m5xxbXO74Jv+p/Z3eTs75OwF/R3Lew/yCs1gvHyAu"
    "XkHtew85bZoUvguPL7Jt7AauumzLNuZdbLHqT7hI5ozKvONYmFtQUiSL9VEpGZGrRqV0VCqPY2ORVBXJmlFZNyqbjuOn453ab6Dz"
    "2KXne/35ajqxlGtAWr1q3uaxXsrT7ciV7UnZITuT0iGRpHTKjd3SJbuScpPs9pp+AKelm5ZXl9ZuuXlLsdwit8re5dP+D1BLBwh7"
    "9A4cUQ4AAMUbAABQSwMEFAAICAgAEaGcXQAAAAAAAAAAAAAAAAoAAABtY21vZC5pbmZvVY9Bi8JADIXv/RVhTgp2sB4XPCjqxQqC"
    "txUPQydicNpIJlVE/O87tVvYPeSS7+W9l2MG8EoDYGr25M0XGAxCzp2vgRTNpIeNq7Fj647BYrOF8g/1GCuhmxI3negbhXPBxqNA"
    "4Ee+2R8+J4KRW6kQorsndGaB3m/XBqUlK4xcpXR3ih64CU94kF4gX30a2VSpC52rtDi2Q3Zyir+5hZ3a6bCvq3+kmNnZgFyrF5aS"
    "oiZ27H8aKphT0ryzU/YDUEsHCHSNXKS9AAAAGgEAAFBLAQIUABQACAgIADS/nF0AAAAAAgAAAAAAAAAJAAQAAAAAAAAAAAAAAAAA"
    "AABNRVRBLUlORi/+ygAAUEsBAhQAFAAICAgANL+cXZInzhtBAAAAQAAAABQAAAAAAAAAAAAAAAAAPQAAAE1FVEEtSU5GL01BTklG"
    "RVNULk1GUEsBAgoACgAACAAANL+cXQAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAwAAAAGNvbS9QSwECCgAKAAAIAAA0v5xdAAAA"
    "AAAAAAAAAAAACgAAAAAAAAAAAAAAAADiAAAAY29tL2VscmlhL1BLAQIKAAoAAAgAADS/nF0AAAAAAAAAAAAAAAASAAAAAAAAAAAA"
    "AAAAAAoBAABjb20vZWxyaWEvYWZrbGl0ZS9QSwECFAAUAAgICAA0v5xde/QOHFEOAADFGwAAJAAAAAAAAAAAAAAAAAA6AQAAY29t"
    "L2VscmlhL2Fma2xpdGUvRWxyaWFBZmtMaXRlLmNsYXNzUEsBAhQAFAAICAgAEaGcXXSNXKS9AAAAGgEAAAoAAAAAAAAAAAAAAAAA"
    "3Q8AAG1jbW9kLmluZm9QSwUGAAAAAAcABwCxAQAA0hAAAAAA"
)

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


def ensure_afk_lite_mod():
    """Ensure the tiny 4.5KB ElriaAfkLite zero-render mod exists in mods_bundle (self-materialized for seamless OTA)."""
    MODS_BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
    dst = MODS_BUNDLE_DIR / AFK_LITE_MOD_NAME
    if dst.is_file():
        h = hashlib.sha256(dst.read_bytes()).hexdigest().lower()
        if h == AFK_LITE_MOD_SHA256:
            return dst
    raw = base64.b64decode(AFK_LITE_MOD_B64)
    if hashlib.sha256(raw).hexdigest().lower() != AFK_LITE_MOD_SHA256:
        raise RuntimeError("内置 ElriaAfkLite 模组校验异常")
    dst.write_bytes(raw)
    return dst


def _is_same_path(a, b):
    try:
        return str(pathlib.Path(a).resolve()).lower() == str(pathlib.Path(b).resolve()).lower()
    except OSError:
        return False


def _ensure_config_junction(afk_dir, mc_root):
    """Link afk_gamedir/config -> mc_root/config via NTFS junction (no admin needed, never deletes target files)."""
    src_cfg = pathlib.Path(mc_root) / "config"
    src_cfg.mkdir(parents=True, exist_ok=True)
    dst_cfg = pathlib.Path(afk_dir) / "config"
    if dst_cfg.exists() or dst_cfg.is_symlink():
        if _is_same_path(dst_cfg, src_cfg):
            return
        # Only unlink junction/empty dir via rmdir (NEVER shutil.rmtree a junction!)
        try:
            os.rmdir(dst_cfg)
        except OSError:
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "rmdir", str(dst_cfg)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
    if not dst_cfg.exists():
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst_cfg), str(src_cfg)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if res.returncode == 0:
                return
        # Fallback for non-NTFS drives: copy MythosScript config folder
        dst_cfg.mkdir(parents=True, exist_ok=True)
        ms_src = src_cfg / "我的世界脚本"
        if ms_src.is_dir():
            shutil.copytree(ms_src, dst_cfg / "我的世界脚本", dirs_exist_ok=True)


def prepare_afk_gamedir(mc_root, strip_cosmetic_mods=True, afk_fps=5, log_fn=None):
    """Prepare isolated ultra-low-resource gameDir for 10~30 account AFK without touching user's .minecraft."""
    with _AFK_PREP_LOCK:
        AFK_GAMEDIR.mkdir(parents=True, exist_ok=True)
        _ensure_config_junction(AFK_GAMEDIR, mc_root)

        # Sync required mods into afk_gamedir/mods (never modifies original .minecraft/mods!)
        mods_src = pathlib.Path(mc_root) / "mods"
        mods_dst = AFK_GAMEDIR / "mods"
        mods_dst.mkdir(parents=True, exist_ok=True)

        desired = {}  # filename -> source Path
        if mods_src.is_dir():
            for jar in sorted(mods_src.glob("*.jar")):
                if not jar.is_file():
                    continue
                low = jar.name.lower()
                if strip_cosmetic_mods and any(low.startswith(p) for p in COSMETIC_MOD_SKIP_PREFIXES):
                    continue
                desired[jar.name] = jar

        # Guarantee MythosScript + ElriaAfkLite are always present
        if not any(n.lower().startswith("mythosscript") for n in desired):
            bundled = find_bundled_mod()
            if bundled:
                desired[bundled.name] = bundled
        afk_mod = ensure_afk_lite_mod()
        desired[afk_mod.name] = afk_mod

        # Remove stale jars no longer in desired set
        for existing in list(mods_dst.glob("*.jar")):
            if existing.name not in desired:
                try:
                    existing.unlink()
                except OSError:
                    pass

        # Copy missing/updated jars (fast size+mtime check)
        for fname, src_p in desired.items():
            dst_p = mods_dst / fname
            try:
                if dst_p.is_file() and dst_p.stat().st_size == src_p.stat().st_size:
                    continue
                shutil.copy2(src_p, dst_p)
            except OSError:
                pass

        # Write minimal zero-VRAM-bloat options.txt
        fps = max(2, min(30, int(afk_fps or 5)))
        opts = [
            "renderDistance:2",
            f"maxFps:{fps}",
            "fboEnable:false",
            "mipmapLevels:0",
            "particles:2",
            "fancyGraphics:false",
            "ao:0",
            "renderClouds:false",
            "entityShadows:false",
            "useVbo:false",
            "enableVsync:false",
            "pauseOnLostFocus:false",
            "guiScale:1",
            "soundCategory_master:0.0",
            "soundCategory_music:0.0",
            "soundCategory_record:0.0",
            "soundCategory_weather:0.0",
            "soundCategory_block:0.0",
            "soundCategory_hostile:0.0",
            "soundCategory_neutral:0.0",
            "soundCategory_player:0.0",
            "soundCategory_ambient:0.0",
            "soundCategory_voice:0.0",
        ]
        (AFK_GAMEDIR / "options.txt").write_text("\n".join(opts) + "\n", encoding="utf-8")
        return AFK_GAMEDIR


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


MCP_BASE_PORT = 8765
MCP_SHARD_GROUP_SIZE = 6  # <=6 clients per MythosScript HUB port (5 workers/32 threads -> 27 free threads, zero CallerRunsPolicy freeze!)


def assign_mcp_shard_port(username, accounts_list=None, group_size=None, base_port=MCP_BASE_PORT):
    """Deterministically assign each account to a small MCP HUB shard (<=6 clients per port).
    Prevents MythosScript's 32-thread HUB HttpServer from saturating when 20~30 workers long-poll on 1 port!
    """
    low = str(username or "").strip().lower()
    g = max(1, int(group_size or MCP_SHARD_GROUP_SIZE))
    for idx, acc in enumerate(accounts_list or []):
        if str((acc or {}).get("username") or "").strip().lower() == low:
            return int(base_port) + (idx // g)
    return int(base_port)


class ManagedProcess:
    def __init__(self, username, popen, log_path, mcp_port=MCP_BASE_PORT):
        self.username = username
        self.popen = popen
        self.pid = popen.pid
        self.log_path = log_path
        self.mcp_port = int(mcp_port or MCP_BASE_PORT)
        self.started_at = time.time()

    @property
    def alive(self):
        return self.popen.poll() is None


class MinecraftLauncher:
    def __init__(self, config_store, log_fn=None, on_port_launched=None):
        self.config_store = config_store
        self.log_fn = log_fn or (lambda acc, msg: None)
        self.on_port_launched = on_port_launched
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

    def get_shard_port(self, username):
        cfg = self.config_store.get()
        return assign_mcp_shard_port(username, cfg.get("accounts") or [])

    def _ensure_sharding_not_blocked_by_static_file(self, game_dir, shard_port):
        """MythosScript only honors -Dmythosscript.mcp.port when config/我的世界脚本/mcp_server.json does not pin port 8765."""
        if int(shard_port) == MCP_BASE_PORT:
            return
        cfg_file = pathlib.Path(game_dir) / "config" / "我的世界脚本" / "mcp_server.json"
        if not cfg_file.is_file():
            return
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
            if int(raw.get("port", 8765) or 8765) == 8765:
                bak = cfg_file.with_suffix(".json.bak")
                if not bak.exists():
                    cfg_file.rename(bak)
                else:
                    cfg_file.unlink()
                self.log_fn("系统", "已解除 mcp_server.json 对单端口 8765 的固定限制，启用多 HUB 分片端口")
        except Exception:
            pass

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
        afk_lite = bool(client_cfg.get("afk_lite_mode", False))
        afk_fps = max(2, min(30, int(client_cfg.get("afk_fps", 5) or 5)))
        shard_port = assign_mcp_shard_port(username, cfg.get("accounts") or [])

        if afk_lite:
            game_dir = prepare_afk_gamedir(
                mc_root,
                strip_cosmetic_mods=bool(client_cfg.get("strip_cosmetic_mods", True)),
                afk_fps=afk_fps,
                log_fn=self.log_fn,
            )
            self._ensure_sharding_not_blocked_by_static_file(game_dir, shard_port)
            xmx = max(512, int(client_cfg.get("xmx_mb", 640) or 640))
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
                "-Xms128m",
                "-XX:+UseSerialGC",
                "-XX:CICompilerCount=2",
                "-XX:ReservedCodeCacheSize=64m",
                "-XX:SoftRefLRUPolicyMSPerMB=0",
                "-XX:+PerfDisableSharedMem",
                "-Dlog4j2.formatMsgNoLookups=true",
                "-Dsun.stdout.encoding=GBK",
                "-Dsun.stderr.encoding=GBK",
                f"-Dmythosscript.mcp.port={shard_port}",
                "-Delria.afkLite=true",
                f"-Delria.afkFps={afk_fps}",
            ]
            win_w = min(240, max(120, int(client_cfg.get("width", 160) or 160)))
            win_h = min(160, max(80, int(client_cfg.get("height", 90) or 90)))
        else:
            game_dir = mc_root
            self._ensure_sharding_not_blocked_by_static_file(game_dir, shard_port)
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
                f"-Dmythosscript.mcp.port={shard_port}",
            ]
            win_w = int(client_cfg.get("width", 640) or 640)
            win_h = int(client_cfg.get("height", 360) or 360)

        game_args = [
            "--username", str(username),
            "--version", ver_name,
            "--gameDir", str(game_dir),
            "--assetsDir", str(mc_root / "assets"),
            "--assetIndex", str(asset_index),
            "--uuid", offline_uuid(username),
            "--accessToken", "0",
            "--userType", "legacy",
            "--tweakClass", "net.minecraftforge.fml.common.launcher.FMLTweaker",
            "--versionType", "Forge",
            "--width", str(win_w),
            "--height", str(win_h),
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
            client_cfg = cfg["client"]
            afk_lite = bool(client_cfg.get("afk_lite_mode", False))
            mc_root = pathlib.Path(env["mc_root"])
            run_cwd = AFK_GAMEDIR if afk_lite else mc_root
            log_dir = APP_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"client_{username}.log"

            creationflags = 0
            startupinfo = None
            if os.name == "nt":
                creationflags = subprocess.CREATE_NO_WINDOW
                if afk_lite:
                    creationflags |= 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
                if afk_lite or client_cfg.get("minimize_windows"):
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE

            log_fh = open(log_path, "wb")
            try:
                popen = subprocess.Popen(
                    cmd,
                    cwd=str(run_cwd),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                    startupinfo=startupinfo,
                )
            finally:
                log_fh.close()

            shard_port = self.get_shard_port(username)
            mp = ManagedProcess(username, popen, log_path, mcp_port=shard_port)
            self._procs[key] = mp
            if self.on_port_launched:
                try:
                    self.on_port_launched(shard_port)
                except Exception:
                    pass
            mode_tag = (
                f"伪无头省资源 · {client_cfg.get('afk_fps', 5)}FPS · 按F9可预览"
                if afk_lite
                else "标准模式"
            )
            self.log_fn(
                username,
                f"已拉起客户端进程 (PID={mp.pid}, MCP分片:{shard_port}, {mode_tag}, 内存上限 {client_cfg.get('xmx_mb', 1280)}MB)",
            )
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
