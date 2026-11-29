> [!WARNING]
> **AI-generated project:** the source code, documentation and GitHub configuration were created with the help of AI for 
> personal use. Review them before use, and regularly test that your backups can be restored. Use at your own risk.

# Docker backup

Config-driven backups for the services running in your Docker setup: PostgreSQL servers, SQLite databases and directories.

- Backs up every target to `/backups/<target>/`
- Encrypts each backup with GPG (AES-256) and uploads it to one or more [rclone](https://rclone.org/) destinations
- Deletes old backups locally and on the destinations
- Runs on a cron schedule
- Optionally reports success or failure to [Uptime Kuma](https://github.com/louislam/uptime-kuma)

## Quick start

The examples assume that the image's entrypoint runs `backup.py`. Replace `<owner>/<repo>` with your repository in lowercase.

1. Create `config/backup.yml`:

   ```yaml
   schedule: "0 3 * * *"        # every day at 03:00
   retention_days: 14           # local backups

   targets:
     - name: app-db
       type: postgres
       host: postgres
       user: postgres
       password: ${POSTGRES_PASSWORD}

     - name: app-sqlite
       type: sqlite
       path: /data/app/app.db

     - name: app-files
       type: directory
       path: /data/files
       include:                 # optional, default is everything in path
         - uploads
         - settings

   destinations:
     - name: offsite
       remote: ":sftp,host=backup.example.com,user=backup,key_file=/config/ssh/id_ed25519:backups"
       encryption_password: ${BACKUP_ENCRYPTION_PASSWORD}
       retention_days: 90
   ```

2. Create `compose.yml`:

   ```yaml
   services:
     backup:
       image: ghcr.io/<owner>/<repo>:latest
       restart: unless-stopped
       environment:
         TZ: Europe/Berlin
         POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
         BACKUP_ENCRYPTION_PASSWORD: ${BACKUP_ENCRYPTION_PASSWORD}
       volumes:
         - ./config:/config
         - ./backups:/backups
         - app-data:/data/app
         - app-files:/data/files:ro

   volumes:
     app-data:
       external: true
     app-files:
       external: true
   ```

   The container must share a Docker network with your PostgreSQL server so that `host` resolves.

3. Test one backup, then start the scheduler:

   ```bash
   docker compose run --rm backup run
   docker compose up -d
   ```

> [!IMPORTANT]
> Store the encryption password somewhere outside the backed-up system. Without it, uploaded backups cannot be restored.

## Commands

| Command | Description |
|---|---|
| `schedule` (default) | Runs backups according to `schedule` in the config. It does not run one immediately on startup. |
| `run` | Runs one backup. Exits with code 1 if any target or destination fails. |
| `rclone <args>` | Runs any rclone command with one remote per destination, e.g. `rclone ls offsite:` |

## Configuration

### General

| Key | Required | Default | Description |
|---|---|---|---|
| `schedule` | for `schedule` | | Cron expression, evaluated in the `TZ` time zone |
| `retention_days` | no | `14` | How long local backups are kept |
| `uptime_kuma_push_url` | no | | Push monitor URL **without** the query string (remove `?status=up&msg=OK&ping=`) |
| `targets` | yes | | At least one target |
| `destinations` | yes | | At least one destination |

### Targets

Every target needs a unique `name` and a `type`. The name is used for folder and file names.

| Type | Required keys | Optional keys | Output |
|---|---|---|---|
| `postgres` | `host`, `user`, `password` | `port` (5432) | `.sql.gz`, all databases via `pg_dumpall --clean` |
| `sqlite` | `path` | | `.db.gz`, consistent online copy with integrity check |
| `directory` | `path` | `include` (list of files or folders inside `path`) | `.tar.gz` |

- **PostgreSQL:** the user needs permission to read all databases and roles, typically a superuser. The `pg_dumpall` version in the image must not be older than the server's major version.
- **SQLite:** databases in WAL mode may require write access to the database folder, so the example does not mount it read-only.
- **Directory:** files are archived while in use. Stop the writing service first if you need a consistent snapshot.

### Destinations

| Key | Required | Default | Description |
|---|---|---|---|
| `name` | yes | | Unique, only `a-z`, `0-9` and `_` |
| `remote` | yes | | Anything an rclone [alias remote](https://rclone.org/alias/) can point to |
| `encryption_password` | yes | | GPG passphrase for this destination |
| `retention_days` | no | `90` | How long backups are kept on this destination |

`remote` can be:

- a [connection string](https://rclone.org/docs/#connection-strings), such as the SFTP example above
- a remote from `/config/rclone/rclone.conf`, such as `myremote:backups`
- a path inside the container, such as `/mnt/nas/backups`

To set up a remote interactively (needed for providers with a browser login, such as OneDrive), start with a valid config file and run:

```bash
docker compose run --rm backup rclone config
```

> [!WARNING]
> Use a dedicated folder for each destination. Retention deletes **every file** older than `retention_days` below `remote`, including files this tool did not create.

### Environment variables in the config

All string values support placeholders:

| Syntax | Behavior |
|---|---|
| `${VARIABLE}` | Value of the variable. Startup fails if it is unset or empty. |
| `${VARIABLE:-default}` | Value of the variable, or `default` if it is unset or empty |

Placeholders always produce strings, so write `retention_days` as a plain number.

### Environment variables of the container

| Variable | Default | Description |
|---|---|---|
| `BACKUP_CONFIG` | `/config/backup.yml` | Config file |
| `BACKUP_DIR` | `/backups` | Local backup folder |
| `RCLONE_CONFIG` | `/config/rclone/rclone.conf` | rclone config file, created if missing |
| `TZ` | `UTC` | Time zone for the schedule |

## How it works

1. Each target is written to a `.partial` file and renamed only if it succeeds and is not empty. A failing target does not stop the others.
2. After a successful backup, that target's local files older than `retention_days` are deleted.
3. For each destination, local backups that are missing there and within its retention period are encrypted and uploaded as `<target>/<file>.gpg`. Failed uploads are retried on the next run while the local file still exists.
4. After a successful upload, old files on the destination are deleted.
5. The result is reported to Uptime Kuma, if configured.

A scheduled run is skipped if the previous one is still running.

> [!NOTE]
> Local backups are **not encrypted**. Restrict access to the backup folder.

## Restore

Download and decrypt a backup. `gpg` asks for the destination's encryption password.

```bash
docker compose run --rm backup rclone lsf -R offsite:
docker compose run --rm -v ./restore:/restore backup rclone copy offsite:app-db/<file>.sql.gz.gpg /restore
gpg -o restore/<file>.sql.gz -d restore/<file>.sql.gz.gpg
```

Local files in `./backups/<target>/` need no decryption.

**PostgreSQL** (the dump drops and recreates existing objects):

```bash
gunzip -c <file>.sql.gz | psql -h <host> -U <user> -d postgres
```

**SQLite** (stop the application first):

```bash
gunzip -c <file>.db.gz > app.db
rm -f app.db-wal app.db-shm   # in the database folder, before starting the application
```

**Directory:**

```bash
mkdir -p restored
tar -xzf <file>.tar.gz -C restored
```

## Development

The code is in `src/`. Running it outside the container requires Python 3, `pg_dumpall`, `gpg`, `gpgconf`, `rclone` and, for scheduling, [supercronic](https://github.com/aptible/supercronic). The Docker image must provide these too.

```bash
pip install -r requirements-dev.txt
PYTHONPATH=src python -m pytest
```

| Workflow | Runs on | Does |
|---|---|---|
| `test.yml` | every push | Runs all tests |
| `docker-publish.yml` | push to `main`, version tags, pull requests to `main`, manual | Builds the image and pushes it to ghcr.io (pull requests only build) |

Dependabot checks Python packages, GitHub Actions and Docker base images weekly.
