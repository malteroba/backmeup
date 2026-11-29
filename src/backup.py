"""Config driven backups of postgres servers, sqlite databases and directories.

Every target from the config file is backed up to BACKUP_DIR/<name>/ and uploaded to every destination, encrypted
with gpg (decrypt with `gpg -d <file>.gpg`). Old backups are deleted locally and on the destinations.

Commands:
  schedule  (default) run the backup periodically according to the schedule in the config file
  run       run a backup once
  rclone    run any rclone command with one remote per destination configured, e.g. `rclone ls offsite:`
"""
import gzip
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime
from pathlib import Path

import yaml

CONFIG_FILE = Path(os.environ.get("BACKUP_CONFIG", "/config/backup.yml"))
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "/backups"))


def log(message):
    print(f"[backup {datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


# ---------------------------------------------------------------------
# Backup types
# ---------------------------------------------------------------------

def backup_postgres(target, file):
    env = {**os.environ, "PGPASSWORD": str(target["password"])}
    command = ["pg_dumpall", "--clean", "-h", target["host"], "-p", str(target.get("port", 5432)), "-U", target["user"]]
    with gzip.open(file, "wb") as output, subprocess.Popen(command, env=env, stdout=subprocess.PIPE) as dump:
        shutil.copyfileobj(dump.stdout, output)
    if dump.returncode != 0:
        raise RuntimeError(f"pg_dumpall failed with exit code {dump.returncode}")


def backup_sqlite(target, file):
    source_path = Path(target["path"])
    if not source_path.is_file():
        raise FileNotFoundError(f"{source_path} does not exist")

    copy_path = file.with_name(file.name + ".db")
    try:
        with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(copy_path)) as copy:
            source.backup(copy)
            result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"integrity check failed: {result}")
        with open(copy_path, "rb") as data, gzip.open(file, "wb") as output:
            shutil.copyfileobj(data, output)
    finally:
        copy_path.unlink(missing_ok=True)


def backup_directory(target, file):
    root = Path(target["path"])
    with tarfile.open(file, "w:gz") as tar:
        for name in target.get("include") or sorted(os.listdir(root)):
            tar.add(root / name, arcname=name)


BACKUP_TYPES = {
    # type: (function, file extension, required config keys)
    "postgres": (backup_postgres, "sql.gz", ["host", "user", "password"]),
    "sqlite": (backup_sqlite, "db.gz", ["path"]),
    "directory": (backup_directory, "tar.gz", ["path"]),
}


# ---------------------------------------------------------------------
# Config and helpers
# ---------------------------------------------------------------------

def resolve_placeholders(value):
    """Replaces ${VARIABLE} and ${VARIABLE:-default} in all strings of the config with environment variables."""
    if isinstance(value, dict):
        return {key: resolve_placeholders(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_placeholders(item) for item in value]
    if isinstance(value, str):
        def replace(match):
            variable, default = match[1], match[2]
            if os.environ.get(variable):
                return os.environ[variable]
            if default is None:
                sys.exit(f"Invalid config: environment variable {variable} is not set")
            return default
        return re.sub(r"\$\{(\w+)(?::-([^}]*))?}", replace, value)
    return value


def check_entries(config, kind, required_keys):
    entries = config.get(f"{kind}s")
    if not entries:
        sys.exit(f"Invalid config: at least one {kind} is required")
    names = set()
    for index, entry in enumerate(entries):
        name = entry.get("name", f"#{index + 1}")
        missing = [key for key in ["name", *required_keys(entry)] if not entry.get(key)]
        if missing:
            sys.exit(f"Invalid config: {kind} {name} is missing {missing}")
        if name in names:
            sys.exit(f"Invalid config: duplicate {kind} name '{name}'")
        names.add(name)


def load_config():
    config = resolve_placeholders(yaml.safe_load(CONFIG_FILE.read_text()))
    for target in config.get("targets") or []:
        if target.get("type") not in BACKUP_TYPES:
            sys.exit(f"Invalid config: target {target.get('name')} has unknown type '{target.get('type')}', use one of {list(BACKUP_TYPES)}")
    check_entries(config, "target", lambda target: BACKUP_TYPES[target["type"]][2])
    check_entries(config, "destination", lambda destination: ["remote", "encryption_password"])
    for destination in config["destinations"]:
        if not re.fullmatch(r"[a-z0-9_]+", destination["name"]):
            sys.exit(f"Invalid config: destination name '{destination['name']}' may only contain a-z, 0-9 and _")
    return config


def rclone_env(config):
    """Environment defining one rclone remote per destination, named like the destination and pointing to its remote."""
    # an empty config file avoids rclone notices when remotes are defined as connection strings only
    config_file = Path(os.environ.get("RCLONE_CONFIG", "/config/rclone/rclone.conf"))
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.touch()

    env = {
        **os.environ,
        "RCLONE_CONFIG": str(config_file),
        # keep memory usage low, uploads are small and run at night
        "RCLONE_BUFFER_SIZE": "0",
        "RCLONE_ONEDRIVE_CHUNK_SIZE": "5Mi",
    }
    for destination in config["destinations"]:
        prefix = f"RCLONE_CONFIG_{destination['name'].upper()}_"
        env[prefix + "TYPE"] = "alias"
        env[prefix + "REMOTE"] = destination["remote"]
    return env


def encrypt(file, encrypted_file, password, gpg_home):
    subprocess.run(
        ["gpg", "--homedir", gpg_home, "--batch", "--quiet", "--pinentry-mode", "loopback", "--passphrase-fd", "0",
         "--no-symkey-cache", "--symmetric", "--cipher-algo", "AES256", "--compress-algo", "none",
         "--output", encrypted_file, file],
        input=password, text=True, check=True,
    )


def notify_uptime_kuma(config, status, message):
    url = config.get("uptime_kuma_push_url")
    if not url:
        return
    try:
        urllib.request.urlopen(f"{url}?{urllib.parse.urlencode({'status': status, 'msg': message})}", timeout=30)
    except OSError as error:
        log(f"WARNING: could not notify Uptime Kuma: {error}")


# ---------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------

def create_backup(target, timestamp, retention_days):
    name = target["name"]
    function, extension, _ = BACKUP_TYPES[target["type"]]
    target_dir = BACKUP_DIR / name
    target_dir.mkdir(parents=True, exist_ok=True)
    file = target_dir / f"{name}_{timestamp}.{extension}"

    log(f"Creating {target['type']} backup {file}")
    partial_file = file.with_name(file.name + ".partial")
    try:
        function(target, partial_file)
        if partial_file.stat().st_size == 0:
            raise RuntimeError("backup file is empty")
        partial_file.rename(file)
    finally:
        partial_file.unlink(missing_ok=True)

    log(f"Deleting local backups of {name} older than {retention_days} days")
    cutoff = time.time() - retention_days * 24 * 60 * 60
    for old_file in target_dir.iterdir():
        if old_file.stat().st_mtime < cutoff:
            old_file.unlink()


def upload_backups(destination, targets, env):
    """Encrypts every local backup missing on the destination and uploads it as <target>/<file>.gpg."""
    name = destination["name"]
    retention_days = destination.get("retention_days", 90)
    cutoff = time.time() - retention_days * 24 * 60 * 60

    log(f"Uploading backups to {name}")
    subprocess.run(["rclone", "mkdir", f"{name}:"], env=env, check=True)
    listing = subprocess.run(["rclone", "lsf", "-R", "--files-only", f"{name}:"], env=env, check=True, capture_output=True, text=True)
    uploaded = set(listing.stdout.splitlines())

    with tempfile.TemporaryDirectory(dir=BACKUP_DIR, prefix=".upload-") as tmp:
        gpg_home = Path(tmp, "gnupg")
        gpg_home.mkdir(mode=0o700)
        try:
            for target in targets:
                for file in sorted((BACKUP_DIR / target["name"]).glob("*")):
                    remote_path = f"{target['name']}/{file.name}.gpg"
                    if remote_path in uploaded or file.stat().st_mtime < cutoff:
                        continue
                    encrypted_file = Path(tmp, file.name + ".gpg")
                    encrypt(file, encrypted_file, destination["encryption_password"], gpg_home)
                    # keep the backup time as modification time, it is used for the retention on the destination
                    os.utime(encrypted_file, (file.stat().st_atime, file.stat().st_mtime))
                    subprocess.run(["rclone", "copyto", encrypted_file, f"{name}:{remote_path}", "--stats", "0", "-v"], env=env, check=True)
                    encrypted_file.unlink()
        finally:
            subprocess.run(["gpgconf", "--homedir", gpg_home, "--kill", "gpg-agent"], check=False)

    log(f"Deleting backups on {name} older than {retention_days} days")
    subprocess.run(["rclone", "delete", f"{name}:", "--min-age", f"{retention_days}d", "-v"], env=env, check=True)


def run(config):
    env = rclone_env(config)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M")

    failed = []
    for target in config["targets"]:
        try:
            create_backup(target, timestamp, config.get("retention_days", 14))
        except Exception as error:
            log(f"ERROR: backup of {target['name']} failed: {error}")
            failed.append(target["name"])

    for destination in config["destinations"]:
        try:
            upload_backups(destination, config["targets"], env)
        except Exception as error:
            log(f"ERROR: upload to {destination['name']} failed: {error}")
            failed.append(destination["name"])

    if failed:
        log(f"Backup FAILED for {', '.join(failed)}")
        notify_uptime_kuma(config, "down", f"Backup failed for {', '.join(failed)}")
        return 1
    log("Backup finished successfully")
    notify_uptime_kuma(config, "up", "OK")
    return 0


def schedule(config):
    crontab = Path("/tmp/crontab")
    crontab.write_text(f"{config['schedule']} python3 {Path(__file__).resolve()} run\n")
    log(f"Scheduling backups with cron expression '{config['schedule']}' (TZ={os.environ.get('TZ', 'UTC')})")
    # supercronic skips a run if the previous one is still running
    os.execvp("supercronic", ["supercronic", "-passthrough-logs", str(crontab)])


def main():
    command, *args = sys.argv[1:] or ["schedule"]
    if command == "rclone":
        os.execvpe("rclone", ["rclone", *args], rclone_env(load_config()))
    elif command == "run":
        sys.exit(run(load_config()))
    elif command == "schedule":
        schedule(load_config())
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
