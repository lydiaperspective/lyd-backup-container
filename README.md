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

## Quick start (Podman)

1. Copy `.env.example` to `.env` and set a strong `APP_PASSWORD`.
2. Review and edit `compose.yaml` to mount the source data and destination paths you want to back up.
3. Start the service:

   ```sh
   podman compose up -d
   ```

4. Open `http://localhost:8080` and sign in with `ADMIN_USER` / `APP_PASSWORD`.

The application container includes rclone and the Podman client. To pause a target during a task, enter comma-separated values in the Podman management field: `compose:project-name` for a Podman Compose project, `pod:pod-name` for a pod, or a container name for an individual container. The target is started again after the backup, including after a backup error.

To use Pod Management, mount the host Podman socket at `/run/podman/podman.sock` and set `PODMAN_HOST=unix:///run/podman/podman.sock`. Socket access is highly privileged; only enable it on a trusted host and protect the UI with a strong password.

## Storage connections

- **Local / NFS / SMB:** mount the filesystem into the container, then register its container path in **Connections**. For NFS/SMB, configure the mount on the host and bind-mount it read/write. The web UI registers and validates an existing mount; it does not run host mount commands.
- **rclone:** add a remote in **Connections**. The app stores the rclone configuration under the persistent `/data/rclone` volume. Use rclone's remote name/path syntax, for example `myremote:backups/server`. Backups transfer directly to the remote with `rclone copy`; the current version does not create a FUSE-mounted cloud filesystem.

A destination is either a local path or an rclone remote path. Sources are local paths visible inside the container. The app never mounts host shares itself; it manages paths already mounted into the container.

## Scheduling

Schedules are evaluated in the container's local timezone. Set `TZ` in `.env` (for example `America/Edmonton`) to control it. Cron expressions use the standard five-field format.

## Notes and safety

- Start with a test backup and verify the destination before relying on this service.
- A backup uses rclone copy semantics: it adds/updates destination files and does not delete destination-only files.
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
