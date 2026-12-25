"""Guided start: finds the key, saves settings, checks the connection, then runs the bot."""
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIRST_DAY = {"max_risk_per_trade": 1.0, "max_daily_loss": 5.0, "max_total_loss": 20.0}


def find_key(folder=HERE):
    """The private key file, whatever Windows or Kalshi named it."""
    for p in sorted(folder.iterdir()):
        if p.is_file() and p.suffix.lower() in (".pem", ".key", ".txt", "") and p.stat().st_size < 20000:
            if "PRIVATE KEY-----" in p.read_text(encoding="utf-8", errors="ignore"):
                return p
    return None


def set_limits(path, limits):
    text = path.read_text(encoding="utf-8")
    for k, v in limits.items():
        text, n = re.subn(rf"(?m)^{k} = [\d.]+", f"{k} = {v}", text)
        if n != 1:
            raise SystemExit(f"Couldn't set {k} in config.toml.")
    path.write_text(text, encoding="utf-8")


def setup(folder=HERE):
    env = folder / ".env"
    if env.exists():
        return
    print("\nFIRST-TIME SETUP\n")
    while not (key := find_key(folder)):
        print("I don't see your Kalshi private key file. On kalshi.com, open your account settings,\n"
              "create an API key that can trade, and move the file it downloads into this folder:\n"
              f"  {folder}\n")
        input("Press Enter when it's there... ")
    print(f"Found your key file: {key.name}")
    while not re.fullmatch(r"[A-Za-z0-9-]{20,}", kid := input("Paste your Kalshi API Key ID: ").strip()):
        print("That doesn't look like a key ID. It's the long code shown next to the key on Kalshi.")
    set_limits(folder / "config.toml", FIRST_DAY)
    env.write_text(f"KALSHI_KEY_ID={kid}\nKALSHI_KEY_FILE={key.name}\n", encoding="utf-8")
    print("Saved. Limits: about $1 per window, $5 per day, $20 in total (change them in config.toml).")


def bot(*args):
    p = subprocess.Popen([sys.executable, str(HERE / "bot.py"), *args])
    while True:
        try:
            return p.wait()
        except KeyboardInterrupt:
            pass  # Ctrl+C reaches the bot too; let it finish and print its report


def keep_awake():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)


def main():
    setup()
    print("\nChecking the connection (no orders are placed)...\n")
    if bot("check"):
        print("\nThe check failed, so nothing was started. Copy the text above and send it to Claude.\n"
              "If the key ID was wrong, delete the .env file in this folder and start again.")
        return
    keep_awake()
    while True:
        c = input("\n1 = trade REAL money\n2 = trade pretend money\n3 = show results\n4 = quit\nChoose: ").strip()
        if c == "1":
            bot("live", "--override-gate")
        elif c == "2":
            bot("paper")
        elif c == "3":
            bot("report")
        elif c == "4":
            return


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
