"""Run from the backend root with venv/bin/python and a terminal."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen

from dotenv import set_key, dotenv_values


def run(*args):
    subprocess.run(args, check=True)


def install(source, target):
    info = target.stat()
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        tmp = Path(folder) / "env"
        shutil.copyfile(source, tmp)
        os.chown(tmp, info.st_uid, info.st_gid)
        os.chmod(tmp, info.st_mode & 0o777)
        os.replace(tmp, target)


def running_config():
    # Check the restarted production workers even if the VPS cannot reach the public edge.
    socket = Path("gunicorn.sock")
    if socket.is_socket():
        raw = subprocess.check_output([
            "curl", "-fsS", "--max-time", "12", "--unix-socket", str(socket.resolve()),
            "-H", "X-Forwarded-Proto: https", "http://api.ramjicart.in/api/config/public",
        ])
        return json.loads(raw)
    with urlopen("https://api.ramjicart.in/api/config/public", timeout=12) as response:
        return json.load(response)


def main():
    if not sys.stdin.isatty():
        sys.exit("Use an interactive SSH terminal")
    env = Path(".env")
    if not env.is_file() or env.is_symlink():
        sys.exit("Check backend .env")
    run(sys.executable, "manage.py", "check")
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", nargs="?", choices=["on", "off"], default="on")
    parser.add_argument("--frontend-verified", action="store_true",
                        help="Use only after confirming the live login, registration, checkout and JS from another network")
    args = parser.parse_args()
    disable = args.mode == "off"
    values = {"TURNSTILE_ENABLED": "False" if disable else "True"}
    if not disable:
        if not args.frontend_verified:
            try:
                with urlopen("https://ramjicart.in/js/api.js?v=verify1", timeout=12) as response:
                    if b"X-Turnstile-Token" not in response.read():
                        sys.exit("Frontend pending. Retry after deployment.")
            except (URLError, TimeoutError) as exc:
                sys.exit(f"Frontend check failed ({exc}). No changes made. Verify frontend independently.")
        site = input("Site key: ").strip()
        secret = getpass.getpass("Secret key (hidden): ").strip()
        if not (re.fullmatch(r"0x[\w-]{15,80}", site, re.ASCII)
                and re.fullmatch(r"0x[\w-]{25,150}", secret, re.ASCII)
                and len(site) < len(secret)):
            sys.exit("Check Site key and Secret key. Nothing saved.")
        values.update(TURNSTILE_SITE_KEY=site, TURNSTILE_SECRET_KEY=secret)
    os.umask(0o077)
    folder = Path(tempfile.mkdtemp(prefix="ramjicart-turnstile-", dir="/root"))
    print("Backup:", folder)
    backup = folder / "env.backup"
    shutil.copyfile(env, backup)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        new = Path(temp) / "env"
        shutil.copyfile(env, new)
        for key, value in values.items():
            set_key(str(new), key, value)
        config = dotenv_values(new)
        if any(config.get(k) != v for k, v in values.items()):
            sys.exit("Settings check failed")
        try:
            install(new, env)
            run(sys.executable, "manage.py", "check")
            run("systemctl", "restart", "gunicorn")
            time.sleep(4)
            run("systemctl", "is-active", "gunicorn")
            live = running_config()["turnstile"]
            if disable and live is not None or not disable and (live or {}).get("siteKey") != site:
                raise RuntimeError("Live configuration mismatch")
        except BaseException:
            install(backup, env)
            run("systemctl", "restart", "gunicorn")
            print("Restored previous environment")
            raise
    print("Turnstile OFF" if disable else "Turnstile ON - verify a real login now")


if __name__ == "__main__":
    main()

