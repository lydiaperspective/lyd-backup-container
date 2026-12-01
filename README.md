# Lyd Backup Container

A self-hosted backup manager designed for Podman. It provides a web UI for defining scheduled backup jobs, managing rclone destinations and local/network storage, tracking backup history, and optionally stopping selected Podman containers while a backup runs.

## Features

- Create, run, enable, disable, and delete backup tasks.
- Local filesystem, mounted NFS/SMB paths, and rclone destinations.
- rclone-powered cloud remotes and sync/copy backups.
- Hourly, daily, weekly, monthly, and cron schedules.
- Exclude files and folders with comma-separated patterns.
- Live progress, transfer statistics, logs, duration, result, and failed-file reporting.
- Optional Podman container/pod stop-and-restart around a backup.
- SQLite persistence; backup history survives container restarts.

## Your configured storage layout

The Compose file maps your host paths into the application container as follows:

| Host path | Container path | Access |
|---|---|---|
| `/var/lydsrv/Config` | `/sources/Config` | Read-only |
| `/var/lydsrv/Storage` | `/sources/Storage` | Read-only |
| `/var/lydsrv/Media` | `/sources/Media` | Read-only |
| `/var/lydsrv/Pictures` | `/sources/Pictures` | Read-only |
| `/var/lydsrv/Pods` | `/sources/Pods` | Read-only |
| `/var/lydsrv/Backups` | `/sources/Backups` | Read-only |
| `/var/lydsrv/Mnt/USBRaid` | `/destinations/USBRaid` | Read/write |
| Host rclone mount directory | `/destinations/rclone` | Read/write |

The rclone bind mount currently assumes the host-side mountpoint is `/var/lydsrv/Mnt/Rclone`. If your actual host mountpoint is different, change the left side of that volume entry in `compose.yaml`; keep `/destinations/rclone` as the container path. Ensure the rclone mount is available on the host before starting backups.

Create tasks using the **container paths** in the table. For example, to back up Config to the USB RAID, use source `/sources/Config` and destination `/destinations/USBRaid/Config`. To target the rclone-mounted directory, use a destination such as `/destinations/rclone/Config`.

## Quick start (Podman)

1. Copy `.env.example` to `.env` and set a strong `APP_PASSWORD`.
2. Review `compose.yaml`. Confirm the host-side rclone mountpoint and ensure all listed source/destination directories exist.
3. Start the service:

   ```sh
   podman compose up -d --build
   ```

4. Open `http://localhost:8083` and sign in with `ADMIN_USER` / `APP_PASSWORD`.

The WebUI is published on host port **8083** by default and forwarded to port 8080 inside the container. Set `APP_PORT` in your `.env` file to override the host port.

The application container includes rclone and the Podman client. To pause a target during a task, enter comma-separated values in the Podman management field: `compose:project-name` for a Podman Compose project, `pod:pod-name` for a pod, or a container name for an individual container. The target is started again after the backup, including after a backup error.

To use Pod Management, mount the host Podman socket at `/run/podman/podman.sock` and set `PODMAN_HOST=unix:///run/podman/podman.sock`. Socket access is highly privileged; only enable it on a trusted host and protect the UI with a strong password.

## Storage connections

- **Local / NFS / SMB:** mount the filesystem into the container, then register its container path in **Connections**. For NFS/SMB, configure the mount on the host and bind-mount it read/write. The web UI registers and validates an existing mount; it does not run host mount commands.
- **rclone remote transfers:** add a remote in **Connections**. The app stores the rclone configuration under the persistent `/data/rclone` volume. Use rclone's remote name/path syntax, for example `myremote:backups/server`. Backups transfer directly to the remote with `rclone copy`.
- **rclone mounted directory:** the Compose configuration exposes the host mountpoint at `/destinations/rclone`. This is a filesystem path destination. It is distinct from an rclone remote configured in the app.

A destination can be a local path or an rclone remote path. Sources are local paths visible inside the container. The app does not mount host shares or rclone FUSE mounts itself.

## Rclone Manager

The **Storage connections** area includes a guided Rclone Manager for Google Drive, OneDrive, Dropbox, Amazon S3 / S3-compatible storage, Backblaze B2, SFTP, and WebDAV. Create remotes from provider-specific forms, test connectivity, and browse remote folders. Remote configuration is stored in the persistent `/data/rclone/rclone.conf` file with restrictive file permissions.

For OAuth-backed providers (Google Drive, OneDrive, and Dropbox), the container uses rclone's headless authorization flow. On a computer with a browser and a compatible rclone installation, run the command shown in the UI, such as `rclone authorize "drive"`. Paste only the JSON token value from the command output into the OAuth token field. The token is a credential; do not share it or include it in screenshots or logs. See the [rclone headless remote setup guide](https://rclone.org/remote_setup/) for details.

The UI tests remotes by listing their root and browses directories using rclone. A successful test confirms the configured remote can be accessed; it does not guarantee that every folder is writable. Use a small test backup before relying on a new destination.

## Scheduling

Schedules are evaluated in the container's local timezone. Set `TZ` in `.env` (for example `America/Edmonton`) to control it. Cron expressions use the standard five-field format.

## Notes and safety

- Start with a test backup and verify the destination before relying on this service.
- **Copy mode** uses rclone copy semantics: it adds/updates destination files and does not delete destination-only files.
- **Versioned mode** writes each run to a unique timestamped subfolder under `versions/YYYYMMDD-HHMMSS` inside the configured destination. It preserves earlier runs and does not prune old versions automatically.
- **Compress before upload** creates a `.tar.gz` archive of the source, applies the task's exclude patterns, uploads the archive to the destination, and removes the temporary local archive afterward. With Copy mode the archive name is stable and replaced on later runs; with Versioned mode each archive is stored in that run's timestamped version folder. Compression needs temporary free space in the persistent `/data` volume at least as large as the archive being created.
- The task destination field suggests existing folders on configured rclone remotes as you type (for example, `gdrive:/Backups/`). Live progress is polled from the running rclone process approximately once per second.
- Stopping a selected container/pod is disruptive. The app attempts to restart it even when a backup fails.
- The Podman socket effectively grants control over the host's containers. Do not expose this UI to the public internet without additional network-level protection.
- Use filesystem permissions and read-only source mounts where practical.
- Configure cloud credentials through rclone remotes; do not put secrets in task names or paths.

## Development

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8080
```

