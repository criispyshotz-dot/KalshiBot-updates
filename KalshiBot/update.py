"""Checks GitHub for a new version and installs it. Only runs an install when you click."""
import hashlib
import io
import os
import re
import shutil
import zipfile

import requests

BASE = "https://raw.githubusercontent.com/criispyshotz-dot/KalshiBot-updates/main"
# The only files an update may touch. Keys, settings and trade history are never on this list.
ALLOWED = re.compile(r"KalshiBot/([a-z_]+\.py|START\.bat|README\.md|requirements\.txt|icon\.ico)")
MAX_SIZE = 5_000_000


def fetch(url):
    r = requests.get(url, timeout=20)
    r.raise_for_status()
    if len(r.content) > MAX_SIZE:
        raise ValueError("The update is bigger than expected, so it wasn't installed.")
    return r.content


def name(info):
    """What people see, like 6.1. The whole number in "version" only decides what is newer."""
    n = str(info.get("name", info["version"]))
    return n if re.fullmatch(r"\d+(\.\d+){0,2}", n) else str(info["version"])


def check(current):
    """Details of a newer version, or None."""
    r = requests.get(f"{BASE}/latest.json", timeout=20)
    r.raise_for_status()
    info = r.json()
    info["version"] = int(info["version"])
    if not re.fullmatch(r"[0-9a-f]{64}", info["sha256"]):
        raise ValueError("The update information is damaged.")
    return info if info["version"] > int(current) else None


def unpack(data, sha256):
    """Verifies the whole download before anything on disk changes."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("The download didn't match what was published. Try again in a few minutes.")
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_SIZE:
            raise ValueError("The update is bigger than expected, so it wasn't installed.")
        for i in z.infolist():
            m = ALLOWED.fullmatch(i.filename)
            if m:
                files[m.group(1)] = z.read(i)
    if not {"app.py", "bot.py"} <= set(files):
        raise ValueError("The update is missing files, so it wasn't installed.")
    for name, body in files.items():
        if name.endswith(".py"):
            compile(body, name, "exec")
    return files


def install(info, folder):
    files = unpack(fetch(f"{BASE}/releases/KalshiBot-{info['version']}.zip"), info["sha256"])
    backup = folder / "previous_version"
    shutil.rmtree(backup, ignore_errors=True)
    backup.mkdir()
    for name in files:
        if (folder / name).exists():
            shutil.copy2(folder / name, backup / name)
        (folder / (name + ".new")).write_bytes(files[name])
    try:
        for name in files:
            os.replace(folder / (name + ".new"), folder / name)
    except OSError:
        for f in backup.iterdir():
            shutil.copy2(f, folder / f.name)
        raise
    finally:
        for name in files:
            (folder / (name + ".new")).unlink(missing_ok=True)
