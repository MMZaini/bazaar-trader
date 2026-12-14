"""Install the Bazaar Bridge mod into a separate Minecraft launcher profile (Fabric, Minecraft 26.4).

    python tools/install.py            (close the Minecraft Launcher first)

Idempotent. It:
 1. installs Fabric Loader for 26.4 into %APPDATA%/.minecraft/versions with the official Fabric
    installer in -noprofile mode (it does not touch your existing profiles);
 2. creates a separate game directory, %APPDATA%/.minecraft/bazaarbot, whose mods/ holds Fabric API
    and bazaarbridge. The default mods directory is left untouched.
 3. copies options.txt (keybinds/video settings) into the new game directory if it has none yet.
    servers.dat is deliberately NOT copied: use Direct Connect, or copy it yourself;
 4. adds/updates the launcher profile "Bazaar Trader (Fabric 26.4)" pointing at that game directory,
    after backing up launcher_profiles.json.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

MC_VERSION = "26.4"
LOADER_VERSION = "0.20.1"
FABRIC_API_VERSION = "0.169.3+26.4"
PROFILE_KEY = "bazaarbot"
PROFILE_NAME = "Bazaar Trader (Fabric 26.4)"

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache"
MC_DIR = Path(os.environ.get("APPDATA", "")) / ".minecraft"
GAME_DIR = MC_DIR / "bazaarbot"
VERSION_ID = f"fabric-loader-{LOADER_VERSION}-{MC_VERSION}"


def _download(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "bazaarbot-installer"})
    with urllib.request.urlopen(req, timeout=60) as r, dest.open("wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def _launcher_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=15).stdout.lower()
    except Exception:
        return False
    return '"minecraft.exe"' in out or '"minecraftlauncher.exe"' in out


def install_loader() -> None:
    vdir = MC_DIR / "versions" / VERSION_ID
    if (vdir / f"{VERSION_ID}.json").exists():
        print(f"[1/4] Fabric {VERSION_ID} already installed")
        return
    print(f"[1/4] installing Fabric loader {LOADER_VERSION} for {MC_VERSION}")
    with urllib.request.urlopen("https://meta.fabricmc.net/v2/versions/installer", timeout=30) as r:
        installers = json.load(r)
    inst = next(i for i in installers if i.get("stable"))
    jar = _download(inst["url"], CACHE / f"fabric-installer-{inst['version']}.jar")
    subprocess.run(
        ["java", "-jar", str(jar), "client", "-dir", str(MC_DIR), "-mcversion", MC_VERSION,
         "-loader", LOADER_VERSION, "-noprofile"],
        check=True,
    )
    if not (vdir / f"{VERSION_ID}.json").exists():
        raise SystemExit(f"Fabric installer finished but {vdir} is missing")


def _swap_jar_when_unlocked(mods: Path, new_jar: Path, timeout: float) -> None:
    """The running game keeps its mod jars locked (Windows). Wait until the old bridge jar can be deleted
    (i.e. the game was closed), then put the new one in place. Two bridge jars must never coexist."""
    import time

    deadline = time.monotonic() + timeout
    announced = False
    while True:
        try:
            for old in mods.glob("bazaarbridge-*.jar"):
                old.unlink()
            shutil.copy2(new_jar, mods / new_jar.name)
            print(f"  installed {new_jar.name}")
            return
        except PermissionError:
            if time.monotonic() > deadline:
                raise SystemExit("timed out waiting for Minecraft to close")
            if not announced:
                print("  waiting for Minecraft to close (the old mod jar is in use)...", flush=True)
                announced = True
            time.sleep(0.5)


def install_mods(wait: float = 0.0) -> None:
    print(f"[2/4] preparing game directory {GAME_DIR}")
    mods = GAME_DIR / "mods"
    mods.mkdir(parents=True, exist_ok=True)
    api_name = f"fabric-api-{FABRIC_API_VERSION}.jar"
    api = _download(
        f"https://maven.fabricmc.net/net/fabricmc/fabric-api/fabric-api/{FABRIC_API_VERSION}/{api_name}",
        CACHE / api_name,
    )
    for old in mods.glob("fabric-api-*.jar"):
        if old.name != api_name:
            old.unlink()
    shutil.copy2(api, mods / api_name)

    libs = ROOT / "mod" / "build" / "libs"
    jars = sorted((p for p in libs.glob("bazaarbridge-*.jar") if "sources" not in p.name),
                  key=lambda p: p.stat().st_mtime)
    if not jars:
        raise SystemExit("mod jar not found: build it first (cd mod && gradlew build)")
    if wait > 0:
        _swap_jar_when_unlocked(mods, jars[-1], wait)
    else:
        for old in mods.glob("bazaarbridge-*.jar"):
            old.unlink()
        shutil.copy2(jars[-1], mods / jars[-1].name)
    print(f"  mods: {api_name}, {jars[-1].name}")


# The bot talks to the game through requests answered once per rendered frame, so the game must not
# throttle itself while unattended: vanilla "afk" drops to 30 FPS after 1 min and 10 FPS after 10 min
# without real keyboard/mouse input.
BOT_OPTIONS = {"inactivityFpsLimit": '"minimized"', "pauseOnLostFocus": "false"}


def _set_options(path: Path, values: dict[str, str]) -> None:
    """Rewrite only the given keys (the rest of the file is copied through untouched, never printed)."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        key = line.split(":", 1)[0]
        if key in values:
            lines[i] = f"{key}:{values[key]}"
            seen.add(key)
    lines += [f"{k}:{v}" for k, v in values.items() if k not in seen]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def copy_options() -> None:
    src, dst = MC_DIR / "options.txt", GAME_DIR / "options.txt"
    if src.exists() and not dst.exists():
        shutil.copy2(src, dst)
        print("[3/4] copied options.txt (settings/keybinds)")
    _set_options(dst, BOT_OPTIONS)
    print(f"[3/4] bot profile options set: {BOT_OPTIONS}")


def add_profile() -> None:
    path = MC_DIR / "launcher_profiles.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, path.with_name(f"launcher_profiles.json.bak-bazaarbot-{stamp}"))
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    profiles = data.setdefault("profiles", {})
    prof = profiles.get(PROFILE_KEY, {})
    prof.update({
        "name": PROFILE_NAME,
        "type": "custom",
        "lastVersionId": VERSION_ID,
        "gameDir": str(GAME_DIR),
        "icon": "Furnace",
        "lastUsed": now,
    })
    prof.setdefault("created", now)
    profiles[PROFILE_KEY] = prof
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[4/4] launcher profile '{PROFILE_NAME}' -> {VERSION_ID}, gameDir={GAME_DIR}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="edit launcher_profiles.json even if the launcher is running")
    ap.add_argument("--mods-only", action="store_true", help="only refresh the mod jars (after a rebuild)")
    ap.add_argument("--wait", type=float, default=0.0,
                    help="with --mods-only: if the game is running, wait up to this many seconds for it to close")
    a = ap.parse_args()
    if not MC_DIR.exists():
        raise SystemExit(f"{MC_DIR} not found")
    if a.mods_only:
        install_mods(wait=a.wait)
        return 0
    if _launcher_running() and not a.force:
        raise SystemExit("The Minecraft Launcher is running: close it first (it may overwrite launcher_profiles.json), "
                         "or pass --force.")
    install_loader()
    install_mods()
    copy_options()
    add_profile()
    print("done. Open the Minecraft Launcher, choose 'Bazaar Trader (Fabric 26.4)' and press Play.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
