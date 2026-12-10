# Deployment

This project uses a Windows desktop app and a separate public relay service. The relay serves the landing page and admin panel, validates app accounts against PostgreSQL, and provides REST/WebSocket endpoints. The desktop app connects to the relay for account validation and obtains the EntitySports push token; `main.py` then connects directly to the EntitySports WebSocket.

The examples in this guide target an Ubuntu 24.04 DigitalOcean Droplet with Caddy and PostgreSQL. They are templates, not a deployment to a live server. Replace every example domain and password before use.

## Test locally first

From the project directory on Windows:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe .\desktop.py
```

The workspace launcher can start a local relay when its selected app config points to a loopback relay URL. The relay reads the workspace `.env`; `DATABASE_URL` must point to a reachable test database. Use the same test database for landing-page signup, the admin panel, and desktop login.

Open the landing page at `http://127.0.0.1:8443/` and the admin panel at `http://127.0.0.1:8443/admin` when the configured local relay port is 8443. Configure the global EntitySports token in the admin panel before testing the desktop live feed. Do not use production credentials or a production database for local tests.

The desktop click limit is warning-only: each completed click is reported to the local monitor asynchronously. Reaching the limit or detecting a match mismatch logs a warning but does not block or cancel clicks; do not treat it as an enforcement control. Setting the limit to `0` disables the count threshold warning, but click observations continue.

## Droplet prerequisites

- Ubuntu 24.04 LTS and a domain whose DNS points to the Droplet.
- A PostgreSQL database reachable from the Droplet. A managed database is recommended; a local PostgreSQL service is also supported through `DATABASE_URL`.
- Caddy installed and allowed to receive inbound TCP traffic on ports 80 and 443.
- Port 8443 should remain bound to loopback and should not be exposed publicly.

Install Python tooling:

```sh
sudo apt update
sudo apt install -y python3 python3-venv python3-pip
```

Install Caddy using its official Ubuntu package repository.

Create a restricted service account and directories:

```sh
sudo useradd --system --home /opt/dms --create-home --shell /usr/sbin/nologin dms
sudo install -d -o dms -g dms /opt/dms/app /opt/dms/app/downloads
sudo install -d -o root -g root -m 700 /etc/dms
```

Upload the relay application files to `/opt/dms/app`:

- `relay_server.py`, `auth_store.py`, and `entity_stream.py`
- `landing.html`, `landing.css`, `landing.js`, and `landing-logo.png`
- `admin.html`, `admin.css`, and `admin.js`
- `requirements-relay.txt`
- The `deploy` directory containing the systemd and Caddy templates.

Do not upload `.env`, the local `config.json`, `.venv`, or local account/key files as part of the application bundle. Securely transfer `service_keys.json` to `/etc/dms/` for licensed clicker operations. Transfer `users.json` there only if legacy user-key authentication is still required; database-based app accounts do not use it.

Install the relay's server-only dependencies:

```sh
sudo -u dms python3 -m venv /opt/dms/venv
sudo -u dms /opt/dms/venv/bin/pip install --upgrade pip
sudo -u dms /opt/dms/venv/bin/pip install -r /opt/dms/app/requirements-relay.txt
```

## Configure the relay

Copy `deploy/relay.env.example` to `/etc/dms/relay.env`, edit it, then secure it:

```sh
sudo install -o root -g root -m 600 deploy/relay.env.example /etc/dms/relay.env
sudoedit /etc/dms/relay.env
```

Set these values:

- `APP_ENV=production`
- `HOST=127.0.0.1` and `PORT=8443`
- `DATABASE_URL` for the PostgreSQL database. URL-encode special characters in the username or password.
- `ALLOWED_ORIGINS` to the exact HTTPS origin, for example `https://your-domain.example`; do not use `*` in production.
- `BOOTSTRAP_ADMIN_USERNAME`, `BOOTSTRAP_ADMIN_EMAIL`, and `BOOTSTRAP_ADMIN_PASSWORD` together for the first admin account. After confirming that account can sign in, remove these three values and restart the service.
- `ES_PUSH_ENABLED=0`; the desktop `main.py` process owns the EntitySports push connection.
- `ES_REST_TOKEN` if the relay's EntitySports REST match endpoints are required.
- `APP_INSTALLER_FILE` to the final Windows installer path.
- `SERVICE_KEYS_FILE` to the securely provisioned service-key file for licensed clicker operations.
- `USERS_FILE` to a securely provisioned file only if legacy user-key authentication is still required.

The global EntitySports push token can be entered in the admin panel. An optional `ES_PUSH_TOKEN` environment value seeds the database only when that setting is empty; it is not required when the admin panel is used.

Existing database users are migrated with no registered device and bind on their first successful desktop login. The schema migration revokes pre-feature sessions, so users and admins must sign in again after upgrading. Admins can clear a user's device binding from the user table; this revokes that user's server sessions. It does not immediately close an already-established direct EntitySports socket in a running desktop process, so the old client must log out or close before relying on the reset.

## Start the systemd service

Install and enable the provided unit:

```sh
sudo install -m 644 deploy/dms-relay.service /etc/systemd/system/dms-relay.service
sudo systemctl daemon-reload
sudo systemctl enable --now dms-relay
sudo systemctl status dms-relay
```

The production startup check refuses to run without `DATABASE_URL` or with wildcard/empty `ALLOWED_ORIGINS`.

## Configure HTTPS and WebSockets

Replace `your-domain.example` in `deploy/Caddyfile.example` with the real domain, then install it as `/etc/caddy/Caddyfile`:

```sh
sudo install -m 644 deploy/Caddyfile.example /etc/caddy/Caddyfile
sudoedit /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Caddy obtains and renews TLS certificates automatically when DNS and ports 80/443 are correctly configured.

Caddy's reverse proxy supports WebSocket upgrades, including the relay's `/relay` endpoint. Verify the service:

```sh
curl --fail https://your-domain.example/health
curl --fail https://your-domain.example/api/app/download-info
```

The landing page and admin panel should be available at `/` and `/admin`. The download-info response must report `"available": true` after the installer has been uploaded.

## Build and publish the Windows installer

Build the installer on Windows after the real domain and HTTPS endpoint are ready:

```powershell
.\build_installer.ps1 -RelayUrl "wss://your-domain.example/relay"
```

The installer is written to `downloads/DarkMullingSystemSetup.exe`. Upload it to the path configured by `APP_INSTALLER_FILE` on the Droplet, then restart the relay:

```sh
sudo systemctl restart dms-relay
```

The installer must be built with the hosted relay URL; a local `127.0.0.1` URL will not work for users' PCs.

## Secret handling

Keep `/etc/dms/relay.env`, `service_keys.json`, and any legacy `users.json` outside the public web root and restrict their file permissions. Never commit `.env`, `config.json`, user/key files, or credentials. Rotate any credential that has been exposed.

Because the selected direct-main design sends the global EntitySports token to the authenticated desktop process, a technically capable app user can extract that token from their own machine or network traffic. This design keeps the token out of the web UI but cannot make it secret from desktop users. If the EntitySports token must remain private, the relay must own the upstream WebSocket connection and forward only normalized match data instead.

The MAC check is a device restriction, not tamper-proof identity: a determined user can spoof a MAC address, and network adapter changes may require an admin reset.
