"""Tests for backup.py, run with `python3 -m unittest` in this directory."""
import gzip
import io
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

import backup

VALID_CONFIG = """
schedule: "0 3 * * *"
targets:
  - name: app
    type: sqlite
    path: /data/app.db
  - name: keycloak
    type: postgres
    host: keycloak-db
    user: keycloak
    password: ${TEST_DB_PASSWORD}
destinations:
  - name: offsite
    remote: ${TEST_REMOTE:-local:/backups}
    encryption_password: secret
"""


class TestCase(unittest.TestCase):
    """Runs every test in an empty temp directory used as BACKUP_DIR and with a clean environment."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(backup, "BACKUP_DIR", self.tmp / "backups"))
        self.enterContext(mock.patch.dict(os.environ, {"TEST_DB_PASSWORD": "db-secret"}))
        self.enterContext(redirect_stdout(io.StringIO()))

    def write_config(self, text):
        config_file = self.tmp / "backup.yml"
        config_file.write_text(text)
        self.enterContext(mock.patch.object(backup, "CONFIG_FILE", config_file))

    def create_sqlite(self, path):
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE users (name TEXT)")
            db.execute("INSERT INTO users VALUES ('anna')")
            db.commit()


class ResolvePlaceholdersTest(TestCase):
    def test_replaces_variables_in_nested_values(self):
        config = {"a": ["${TEST_DB_PASSWORD}", {"b": "x-${TEST_DB_PASSWORD}-y"}], "c": 5, "d": None}
        self.assertEqual(backup.resolve_placeholders(config), {"a": ["db-secret", {"b": "x-db-secret-y"}], "c": 5, "d": None})

    def test_uses_default_if_variable_is_unset_or_empty(self):
        os.environ["TEST_EMPTY"] = ""
        self.assertEqual(backup.resolve_placeholders("${TEST_UNSET:-fallback}"), "fallback")
        self.assertEqual(backup.resolve_placeholders("${TEST_EMPTY:-fallback}"), "fallback")
        self.assertEqual(backup.resolve_placeholders("${TEST_UNSET:-}"), "")

    def test_prefers_variable_over_default(self):
        self.assertEqual(backup.resolve_placeholders("${TEST_DB_PASSWORD:-fallback}"), "db-secret")

    def test_exits_if_variable_without_default_is_missing(self):
        with self.assertRaisesRegex(SystemExit, "TEST_UNSET is not set"):
            backup.resolve_placeholders("${TEST_UNSET}")

    def test_keeps_special_characters_of_values(self):
        os.environ["TEST_SPECIAL"] = r"p@$s\1 ${x}"
        self.assertEqual(backup.resolve_placeholders("${TEST_SPECIAL}"), r"p@$s\1 ${x}")


class LoadConfigTest(TestCase):
    def test_loads_valid_config(self):
        self.write_config(VALID_CONFIG)
        config = backup.load_config()
        self.assertEqual(config["targets"][1]["password"], "db-secret")
        self.assertEqual(config["destinations"][0]["remote"], "local:/backups")

    def assert_invalid(self, old, new, error):
        self.write_config(VALID_CONFIG.replace(old, new))
        with self.assertRaisesRegex(SystemExit, error):
            backup.load_config()

    def test_rejects_unknown_type(self):
        self.assert_invalid("type: sqlite", "type: mysql", "unknown type 'mysql'")

    def test_rejects_missing_keys(self):
        self.assert_invalid("    host: keycloak-db\n", "", r"target keycloak is missing \['host'\]")
        self.assert_invalid("    encryption_password: secret\n", "", r"destination offsite is missing \['encryption_password'\]")

    def test_rejects_duplicate_names(self):
        self.assert_invalid("name: keycloak", "name: app", "duplicate target name 'app'")

    def test_rejects_invalid_destination_name(self):
        self.assert_invalid("name: offsite", "name: Off-Site", "destination name 'Off-Site' may only contain")

    def test_requires_targets_and_destinations(self):
        self.write_config("targets: []\ndestinations: []\n")
        with self.assertRaisesRegex(SystemExit, "at least one target is required"):
            backup.load_config()


class BackupTypesTest(TestCase):
    def test_sqlite(self):
        self.create_sqlite(self.tmp / "app.db")
        file = self.tmp / "app.db.gz"
        backup.backup_sqlite({"path": self.tmp / "app.db"}, file)

        restored = self.tmp / "restored.db"
        restored.write_bytes(gzip.decompress(file.read_bytes()))
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("SELECT name FROM users").fetchall(), [("anna",)])
        self.assertEqual([path.name for path in self.tmp.iterdir() if path.name.endswith(".db.gz.db")], [])

    def test_sqlite_fails_if_database_is_missing(self):
        with self.assertRaises(FileNotFoundError):
            backup.backup_sqlite({"path": self.tmp / "missing.db"}, self.tmp / "app.db.gz")

    def test_directory_with_include(self):
        for name in ["uploads", "extensions", "cache"]:
            (self.tmp / "data" / name).mkdir(parents=True)
            (self.tmp / "data" / name / "file.txt").write_text(name)
        file = self.tmp / "files.tar.gz"
        backup.backup_directory({"path": self.tmp / "data", "include": ["uploads", "extensions"]}, file)

        with tarfile.open(file) as tar:
            self.assertEqual(sorted(tar.getnames()), ["extensions", "extensions/file.txt", "uploads", "uploads/file.txt"])

    def test_directory_without_include_contains_everything(self):
        (self.tmp / "data" / "sub").mkdir(parents=True)
        (self.tmp / "data" / "a.txt").write_text("a")
        file = self.tmp / "files.tar.gz"
        backup.backup_directory({"path": self.tmp / "data"}, file)

        with tarfile.open(file) as tar:
            self.assertEqual(sorted(tar.getnames()), ["a.txt", "sub"])

    def fake_pg_dumpall(self, script):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "pg_dumpall").write_text(f"#!/bin/sh\n{script}\n")
        (bin_dir / "pg_dumpall").chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def test_postgres(self):
        self.fake_pg_dumpall('echo "$PGPASSWORD $*"')
        file = self.tmp / "db.sql.gz"
        backup.backup_postgres({"host": "db", "user": "keycloak", "password": "secret"}, file)
        self.assertEqual(gzip.decompress(file.read_bytes()).decode(), "secret --clean -h db -p 5432 -U keycloak\n")

    def test_postgres_fails_on_dump_error(self):
        self.fake_pg_dumpall("exit 3")
        with self.assertRaisesRegex(RuntimeError, "exit code 3"):
            backup.backup_postgres({"host": "db", "user": "keycloak", "password": "secret"}, self.tmp / "db.sql.gz")


class CreateBackupTest(TestCase):
    def test_creates_backup_and_deletes_old_backups(self):
        self.create_sqlite(self.tmp / "app.db")
        target_dir = backup.BACKUP_DIR / "app"
        target_dir.mkdir(parents=True)
        old_file, recent_file = target_dir / "app_old.db.gz", target_dir / "app_recent.db.gz"
        old_file.touch()
        recent_file.touch()
        fifteen_days_ago = time.time() - 15 * 24 * 60 * 60
        os.utime(old_file, (fifteen_days_ago, fifteen_days_ago))

        backup.create_backup({"name": "app", "type": "sqlite", "path": self.tmp / "app.db"}, "2026-01-01_0300", 14)

        self.assertEqual(sorted(path.name for path in target_dir.iterdir()), ["app_2026-01-01_0300.db.gz", "app_recent.db.gz"])

    def test_removes_partial_file_on_failure(self):
        with self.assertRaises(FileNotFoundError):
            backup.create_backup({"name": "app", "type": "sqlite", "path": self.tmp / "missing.db"}, "2026-01-01_0300", 14)
        self.assertEqual(list((backup.BACKUP_DIR / "app").iterdir()), [])

    def test_fails_on_empty_backup(self):
        with mock.patch.dict(backup.BACKUP_TYPES, {"sqlite": (lambda target, file: file.touch(), "db.gz", [])}):
            with self.assertRaisesRegex(RuntimeError, "empty"):
                backup.create_backup({"name": "app", "type": "sqlite"}, "2026-01-01_0300", 14)
        self.assertEqual(list((backup.BACKUP_DIR / "app").iterdir()), [])


class RcloneTest(TestCase):
    def test_rclone_env_defines_one_remote_per_destination(self):
        os.environ["RCLONE_CONFIG"] = str(self.tmp / "rclone" / "rclone.conf")
        env = backup.rclone_env({"destinations": [{"name": "offsite", "remote": "s3:bucket"}]})

        self.assertTrue((self.tmp / "rclone" / "rclone.conf").is_file())
        self.assertEqual(env["RCLONE_CONFIG_OFFSITE_TYPE"], "alias")
        self.assertEqual(env["RCLONE_CONFIG_OFFSITE_REMOTE"], "s3:bucket")
        self.assertEqual(env["RCLONE_BUFFER_SIZE"], "0")


@unittest.skipUnless(shutil.which("rclone") and shutil.which("gpg"), "needs rclone and gpg, run the tests in the backup image")
class UploadTest(TestCase):
    """Uploads to a local directory with the real rclone and gpg."""

    password = "pa$$ word, with: special chars"

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote"
        self.destination = {"name": "offsite", "remote": str(self.remote), "encryption_password": self.password, "retention_days": 30}
        os.environ["RCLONE_CONFIG"] = str(self.tmp / "rclone.conf")
        self.env = backup.rclone_env({"destinations": [self.destination]})

    def create_local_backup(self, target, name, content, days_old=0):
        file = backup.BACKUP_DIR / target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        mtime = time.time() - days_old * 24 * 60 * 60
        os.utime(file, (mtime, mtime))
        return file

    def upload(self, targets=("app",)):
        backup.upload_backups(self.destination, [{"name": target} for target in targets], self.env)

    def remote_files(self):
        return sorted(str(path.relative_to(self.remote)) for path in self.remote.rglob("*") if path.is_file())

    def decrypt(self, path, password=None):
        return subprocess.run(
            ["gpg", "--homedir", self.tmp, "--batch", "--quiet", "--pinentry-mode", "loopback", "--passphrase-fd", "0", "-d", path],
            input=(password or self.password).encode(), capture_output=True, check=True,
        ).stdout

    def tearDown(self):
        subprocess.run(["gpgconf", "--homedir", self.tmp, "--kill", "gpg-agent"], check=False)

    def test_uploads_gpg_encrypted_files_that_can_be_decrypted_with_gpg(self):
        content = os.urandom(100_000)
        self.create_local_backup("app", "app_1.db.gz", content)
        self.upload()

        self.assertEqual(self.remote_files(), ["app/app_1.db.gz.gpg"])
        encrypted = (self.remote / "app" / "app_1.db.gz.gpg").read_bytes()
        self.assertNotIn(content[:1000], encrypted)
        self.assertEqual(self.decrypt(self.remote / "app" / "app_1.db.gz.gpg"), content)
        with self.assertRaises(subprocess.CalledProcessError):
            self.decrypt(self.remote / "app" / "app_1.db.gz.gpg", "wrong password")

    def test_uploads_only_missing_files_of_configured_targets(self):
        self.create_local_backup("app", "app_1.db.gz", b"one")
        self.upload()
        uploaded_at = (self.remote / "app" / "app_1.db.gz.gpg").stat().st_mtime_ns

        self.create_local_backup("app", "app_2.db.gz", b"two")
        self.create_local_backup("restore", "manual.db.gz", b"not a target")
        self.upload()

        self.assertEqual(self.remote_files(), ["app/app_1.db.gz.gpg", "app/app_2.db.gz.gpg"])
        self.assertEqual((self.remote / "app" / "app_1.db.gz.gpg").stat().st_mtime_ns, uploaded_at)
        self.assertEqual([path.name for path in backup.BACKUP_DIR.iterdir() if path.name.startswith(".upload")], [])

    def test_keeps_backup_time_and_deletes_old_files_on_destination(self):
        self.create_local_backup("app", "app_old.db.gz", b"old", days_old=20)
        self.create_local_backup("app", "app_new.db.gz", b"new")
        self.upload()
        self.assertEqual(self.remote_files(), ["app/app_new.db.gz.gpg", "app/app_old.db.gz.gpg"])

        os.utime(self.remote / "app" / "app_old.db.gz.gpg", (0, time.time() - 31 * 24 * 60 * 60))
        self.upload()
        self.assertEqual(self.remote_files(), ["app/app_new.db.gz.gpg"])

    def test_skips_local_files_older_than_remote_retention(self):
        self.create_local_backup("app", "app_old.db.gz", b"old", days_old=31)
        self.upload()
        self.assertEqual(self.remote_files(), [])


class NotifyUptimeKumaTest(TestCase):
    def test_sends_status_and_message(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            backup.notify_uptime_kuma({"uptime_kuma_push_url": "https://kuma/api/push/token"}, "down", "Backup failed for app")
        self.assertEqual(urlopen.call_args.args[0], "https://kuma/api/push/token?status=down&msg=Backup+failed+for+app")

    def test_does_nothing_without_url(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            backup.notify_uptime_kuma({"uptime_kuma_push_url": ""}, "up", "OK")
        urlopen.assert_not_called()

    def test_ignores_connection_errors(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("unreachable")):
            backup.notify_uptime_kuma({"uptime_kuma_push_url": "https://kuma"}, "up", "OK")


class RunTest(TestCase):
    config = {
        "targets": [{"name": "app"}, {"name": "db"}],
        "destinations": [{"name": "offsite"}, {"name": "onedrive"}],
    }

    def run_backup(self, create_error=None, upload_error=None):
        self.enterContext(mock.patch.object(backup, "rclone_env", return_value={}))
        create = self.enterContext(mock.patch.object(backup, "create_backup", side_effect=create_error))
        upload = self.enterContext(mock.patch.object(backup, "upload_backups", side_effect=upload_error))
        notify = self.enterContext(mock.patch.object(backup, "notify_uptime_kuma"))
        exit_code = backup.run(self.config)
        return exit_code, create, upload, notify

    def test_success(self):
        exit_code, create, upload, notify = self.run_backup()
        self.assertEqual(exit_code, 0)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args.args[2], 14)
        self.assertEqual(upload.call_count, 2)
        notify.assert_called_once_with(self.config, "up", "OK")

    def test_continues_after_failures_and_reports_them(self):
        def fail_for_app(target, *args):
            if target["name"] == "app":
                raise RuntimeError("broken")

        def fail_for_onedrive(destination, *args):
            if destination["name"] == "onedrive":
                raise RuntimeError("unreachable")

        exit_code, create, upload, notify = self.run_backup(fail_for_app, fail_for_onedrive)
        self.assertEqual(exit_code, 1)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(upload.call_count, 2)
        notify.assert_called_once_with(self.config, "down", "Backup failed for app, onedrive")


if __name__ == "__main__":
    unittest.main()
