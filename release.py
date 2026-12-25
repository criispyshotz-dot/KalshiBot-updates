"""Builds a release: python release.py "What changed" "Another change"

First raise VERSION in KalshiBot/app.py and run the tests. Then run this, commit and push.
latest.json is what the app reads, so an update goes live when it reaches the main branch.
"""
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "KalshiBot"
sys.path.insert(0, str(SRC))
from update import unpack  # noqa: E402  the same checks the app will make

notes = sys.argv[1:] or sys.exit(__doc__)
version = int(re.search(r'(?m)^VERSION = "(\d+)"', (SRC / "app.py").read_text(encoding="utf-8")).group(1))
files = sorted([*SRC.glob("*.py"), *(SRC / n for n in (
    "START.bat", "README.md", "requirements.txt", "icon.ico", "config.toml", ".env.example"))])
for f in files:
    if b"PRIVATE KEY-----\n" in f.read_bytes():
        sys.exit(f"{f.name} contains a private key. Not releasing.")
out = ROOT / "releases" / f"KalshiBot-{version}.zip"
if out.exists():
    sys.exit(f"Version {version} already exists. Raise VERSION in KalshiBot/app.py first.")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in files:
        z.write(f, f"KalshiBot/{f.name}")
data = out.read_bytes()
sha = hashlib.sha256(data).hexdigest()
unpack(data, sha)
(ROOT / "latest.json").write_text(json.dumps({"version": version, "sha256": sha, "notes": notes}, indent=2) + "\n")
print(f"Built version {version}: {out.name}")
