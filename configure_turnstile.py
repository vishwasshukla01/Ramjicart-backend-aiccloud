"""Run from the backend root with venv/bin/python and a terminal."""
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


def main():
    if not sys.stdin.isatty():
        sys.exit("Use an interactive SSH terminal")
    env = Path(".env")
    if not env.is_file() or env.is_symlink():
        sys.exit("Check backend .env")
    run(sys.executable, "manage.py", "check")
    disable = sys.argv[1:] == ["off"]
    values = {"TURNSTILE_ENABLED": "False" if disable else "True"}
    if not disable:
        with urlopen("https://ramjicart.in/js/api.js?v=verify1", timeout=12) as response:
            if b"X-Turnstile-Token" not in response.read():
                sys.exit("Frontend pending. Retry after deployment.")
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
            with urlopen("https://api.ramjicart.in/api/config/public", timeout=12) as response:
                live = json.load(response)["turnstile"]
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

