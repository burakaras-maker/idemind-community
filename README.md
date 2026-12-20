# Idemind Community

Keep the brief, the version you chose and the reasons behind your last revision together. Idemind gives a connected AI app access to the design history you store on your own machine or server.

For example, ask your app to find a campaign by brand and project, reopen the selected poster and check the type and colors before adapting it to another format. Your app handles generation and editing. Idemind stores the project context and the previews that the app successfully supplies. Keep your editable originals.

**Release candidate 0.7.115rc1** · [MPL 2.0](LICENSE) · [Attribution](NOTICE.md) · [Security](SECURITY.md)

## Choose how to run it

| Setup | Best for | What you need |
|---|---|---|
| Local MCP over standard input and output | One person using a desktop app that starts a local process | Python 3.12 and a compatible MCP client |
| Remote MCP and Studio | An organization managing access for several people | A single server, persistent disk, an OAuth provider and HTTPS |

MCP is the protocol your app uses to call Idemind. Support for interactive panels, image tools and file access varies by app. Community does not require an Idemind subscription. Your own hosting, AI subscriptions and storage may cost money.

## Start locally

Open a terminal in this repository. Install the pinned dependencies into a fresh virtual environment. All wheel downloads are checked against the hashes in `requirements.lock`.

### macOS or Linux

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python community.py call list_brands --local-user personal
```

### Windows PowerShell

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv\Scripts\python.exe community.py call list_brands --local-user personal
```

A new installation returns `{"ok": true, "data": []}`. Its private data directory defaults to `~/.idemind-community/`. To use a different location, set `DESIGNER_DB` to the absolute path of a database file in a private directory before the first call. Keep the same value in your client.

## Connect a desktop app

Add a local MCP server in your app. Use these fields.

| Field | Value |
|---|---|
| Command | Absolute path to the Python executable in `.venv` |
| First argument | Absolute path to `community.py` |
| Remaining arguments | `serve`, `--local-user`, `personal`, as separate arguments |
| Optional environment | `DESIGNER_DB` if you changed the default |

Your client starts the process. If you launch it manually, it waits for MCP messages. The local user label identifies a set of records. Anyone who can run the process and read the database can access local data. Keep this mode on a trusted machine.

Ask your client to list your brands. Then try a non-confidential project. In another conversation, connect to the same installation and ask for the saved project. A brief may exist without a preview. Verify that the client actually supplied a preview before relying on visual recall.

## Run the checks

```sh
.venv/bin/python -m pip check
.venv/bin/python test_community.py
```

On Windows use `.venv\Scripts\python.exe` for both commands. The checks start a real local MCP client and server, read and write temporary records, reopen a saved preview, verify account separation and exercise the Studio web routes with a simulated identity. The tests do not contact an identity provider.

## Optional Docker Compose

With Docker Compose v2, run `docker compose build local`. Configure your desktop app to launch `docker compose run --rm -T local` from this directory. The local container has no network access, so it cannot download remote images. Its data lives in the `memory` volume. The separate web profile uses the `studio` volume. Do not run multiple processes against one data directory.

## Optional web service and Studio

Use one server process on local persistent storage. Keep it behind a TLS reverse proxy that preserves the public Host header. Never expose a local-user command as a network service.

1. Register a confidential OAuth client for Studio. Set its redirect URI to your HTTPS origin followed by `/account/callback`.
2. Configure OpenID discovery with the exact issuer and key URL. The provider must advertise PKCE S256 and `client_secret_post`. The authorization and token endpoints must use the issuer's origin. Tokens must use RS256 with a key ID and contain the issuer, subject, audience, issue time and expiry. Maximum lifetime is one hour. Grant `design:read` and `design:memory` to Studio. Grant `design:write` only to clients that need to save changes.
3. Supply the following environment variables on the host. Use the identity provider and client registration you control.

| Setting | Value |
|---|---|
| `DESIGNER_WEB_ORIGIN` | Public HTTPS origin with no path or trailing slash |
| `DESIGNER_RESOURCE_URL` | The same origin followed by `/mcp`, also the token audience |
| `DESIGNER_OAUTH_ISSUER` | Exact issuer URL |
| `DESIGNER_JWKS_URL` | HTTPS key set URL advertised by the issuer |
| `DESIGNER_WEB_CLIENT_ID` | Studio's confidential client ID |

4. For Compose, put only the client secret in `private/web-client-secret`. Protect it with filesystem permissions. The container user has UID 10001 and needs read access. This file is excluded from the repository and build context.
5. Run `docker compose --profile web up --build web`. The host port is bound to `127.0.0.1:8780`. Forward requests from the reverse proxy. For a direct Python deployment, set `DESIGNER_SECRET_FILE` to a protected absolute path, specify a different `DESIGNER_DB` from your local transport, set `DESIGNER_LOGIN_RATE_MODE=global`, and run `.venv/bin/python community.py serve --transport streamable-http`.
6. Verify `/healthz` returns HTTP 200, `/mcp` requires authorization and `/studio` requires sign-in to access records. Connect a compatible remote client to the public MCP address. Test with separate accounts before inviting a team.

A local label and an OAuth identity have separate histories. Community does not import your Idemind Cloud account. Your organization manages sign-in, policies, access, retention and backup.

## Storage, upgrades and recovery

Use a fresh directory on a local disk. The primary SQLite database, `.studio` and `.usage` companions and any journal files belong together. Do not copy a Cloud database into Community. The local storage adapter rejects external media references.

Default permanent media allowances are 256 MiB per account and 512 MiB per service including storage overhead. You can set `DESIGNER_MEDIA_ACCOUNT_MIB` from 256 through 768 and `DESIGNER_MEDIA_SERVICE_MIB` from 512 through 768. The account limit cannot exceed the service limit. Daily, individual-file and free-space checks apply separately.

Stop all writes before upgrading or copying data. Back up the whole directory to a separate, protected location. Encrypt backups and retain recovery keys separately. Restore a copy to an isolated directory. Confirm the expected projects, previews and access decisions. Reconcile deleted accounts, revoked links and paused access against the latest independent records before allowing clients to reconnect. Keep the previous software and data until the upgrade passes these checks. Scheduling and testing backups are the operator's responsibility.

## Optional Penpot integration

Serve only the `penpot/` directory over trusted HTTPS. Register its `manifest.json` in Penpot. Export selected layers and inspect the file for sensitive layer names before moving it. In Studio, import the file into the correct project's design system, assign values, bind supported properties and save. Export the result to compare it with the same selection in Penpot. Work on a copy and inspect the result before applying changes. The plugin includes source and compiled JavaScript. Its permissions allow writing selected content and library items and downloading your export.

## Release scope

This candidate targets a single SQLite-backed deployment. Managed cloud recovery, profile synchronization between devices, payment processing and old hosted panel snapshots are outside this distribution. Check app-specific capabilities before promising automatic image capture. The companion Penpot integration, Docker deployment and your real OAuth provider need local verification in your environment.
