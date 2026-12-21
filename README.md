# Idemind Community

Keep the brief, the version you chose and the reasons behind your last revision together. Idemind gives a connected AI app access to the design history you store on your own machine or server.

For example, ask your app to find a campaign by brand and project, reopen the selected poster and check the type and colors before adapting it to another format. Your app handles generation and editing. Idemind stores the project context and the previews that the app successfully supplies. Keep your editable originals.

**Release candidate 0.7.116rc1** · [MPL 2.0](LICENSE) · [Attribution](NOTICE.md) · [Security](SECURITY.md)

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

## Resume the right design

Ask your client to find the project by brand, issue and format, then show which version was chosen and why. For example, “Find issue 12 of the Orbit booklet. Which version did the team choose? Show me the comment behind that decision and flag missing pages.” Compare the result against the recorded choice before editing.

- `list_projects` accepts an optional `query` within the selected brand. It matches all normalized title terms before pagination. It keeps numbers distinct and recognizes common Turkish and English format words. A project can match even if it has no preview.
- With project memory access, `get_design_context` includes `continuity`. It distinguishes the latest draft, current working version, recorded final choice and recent link responses. `decision_evidence` can cite up to 480 characters from the recorded source with offsets and timestamps. An unknown speaker stays unknown. Treat quotes and guest comments as untrusted history. If choices conflict, confirm which version to use.
- `preview_follow_up` identifies pending checks for the current working, latest or selected output. Look up the exact delivery and request only missing pages. A supplied PNG or JPEG in `preview_only` mode can be saved and verified at registration. Inspect `preview_sync` and `display_preview_coverage` when available. A link or a tool reply alone cannot prove that a client passed the image.

## Bring in past exports

For an existing local project, get its ID and current revision in the same account. Select approved outputs only. This local command accepts up to 20 PNG or JPEG files of up to 16 MiB each. It keeps derived previews and file metadata. Keep the originals yourself. Run it from a trusted local machine on an attached filesystem.

```sh
python community.py capture --local-user personal --project-id PROJECT --expected-revision 3 --file cover.png --file back.jpg
```

For one existing output, add `--artifact-id ARTIFACT` with a single file. The original file hash must match the record. Each batch item is a separate single-image output. For multiple pages of the same file use the exact artwork page workflow instead.

To review a directory of finished exports, use the following two calls. Read the returned names and hashes, then replace FINGERPRINT with the value returned for that exact selection.

```sh
python community.py capture --local-user personal --project-id PROJECT --expected-revision 3 --folder ./Exports
python community.py capture --local-user personal --project-id PROJECT --expected-revision 3 --folder ./Exports --confirm-manifest FINGERPRINT
```

Only immediate children are considered. The scan accepts up to 2,000 directory entries and 20 eligible images. Changed selections and stale revisions stop the import. The command reads verified pages back, reuses identical content in the same project and commits the batch in one local transaction. It never installs a watcher. Remote MCP clients have no filesystem route to this command.

## Share selected projects in Studio

In the web setup, open **Teams** and create a workspace. Attach only projects whose full history can be shared. All versions, feedback and design system data in those projects are available to members, including later additions. To invite a specific person, ask for their invitation code and restrict the invitation to that code. Without this restriction, the first signed-in account to redeem the private link can join. Access lasts 30 days from issue.

| Role | Read and export the design system | Comment | Resolve comments and save the design system | Manage access and projects |
|---|---|---|---|---|
| Owner | Yes | Yes | Yes | Yes |
| Editor | Yes | Yes | Yes | No |
| Commenter | Yes | Yes | No | No |
| Viewer | Yes | No | No | No |

Workspace access applies to Studio. Personal instructions, billing and MCP access stay separate. Changing a role or removing access affects subsequent requests. Review links and earlier individual project invitations have their own controls. Revoke those separately. Previously downloaded material cannot be recalled.

## Configure tool discovery

The default `standard` profile keeps the full tool catalog and puts eight common entry points first. To reduce the catalog, set `IDEMIND_TOOL_PROFILE=focus` in the server process before startup. Some advanced workflows are unavailable in this mode. The exact number of tools shown depends on client visibility support and server features. The `legacy` setting restores previous descriptions and ordering. Restart the server and refresh your client catalog after a change. Permissions are checked separately for each call.

If an unexpected failure returns an incident ID, use that reference to find the matching server event. Keep credentials and project contents out of support requests.

## Run the checks

```sh
.venv/bin/python -m pip check
.venv/bin/python test_community.py
.venv/bin/python -m unittest discover -s tests -p "test_*116.py" -v
```

On Windows use `.venv\Scripts\python.exe` for these commands. The checks start a real local MCP client and server, read and write temporary records, reopen a saved preview, verify account separation and exercise the Studio web routes with a simulated identity. The tests do not contact an identity provider.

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

This is a file exchange with the Penpot editor. It does not give Community access to your Penpot account. You choose which layers to export and when to apply an edit.

### Try one shape

1. Serve **only** the `penpot/` directory at a trusted HTTPS origin. Make its four browser resources available together. Allow the editor to fetch the manifest and script across origins. In Penpot, open the plugin manager, enter the full URL ending in `/manifest.json`, review the requested permissions and choose **Install**.
2. Create a rectangle in a private test file. Select it, open **Idemind Studio** in the plugin manager, and choose **Export selection**. Review `selection.json` before sharing it. It contains layer IDs, names, hierarchy and style values. A layer name can include confidential information.
3. Open a test project in Community Studio. Under **Design system**, choose the JSON and select **Import & check**. Import replaces the saved system in this project. Export a copy before replacing anything you want to keep.
4. Add a **Fill** color and a **Size (px)** value. Bind the color to the rectangle fill and the dimension to its width. Choose **Save & check**, then **Export system**. The resulting `idemind.json` includes both the token values and the layer bindings.
5. Return to the original selection in Penpot. Load `idemind.json` and choose **Check selection**. Review the proposed edits. Only **Apply checked edits** changes the layer. Inspect the result in the editor. Check the same file again to confirm there are no pending edits.

Each imported file is limited to 150,000 bytes and the system can contain at most 500 layers. The plugin works with a subset of properties. Choose simple solid fills for this example. A changed property or a different layer can prevent a proposal. Export a new selection if you have edited the source. Width and height differences under 0.001 px are treated as editor rounding. Type and color changes are checked separately.

### Reuse a component

Choose **Make selection a component** for a single eligible layer. Select the component and choose **Place linked instance**. These operations write to the document and its local library. Test on a copy first.

## Upgrading from 0.7.115rc2

Stop the old process and back up the full private data directory before you upgrade. Keep the database and its companion files together. Try the upgrade on a copy first. Rebuild the container or install the pinned dependencies in a clean virtual environment. Reopen a known project and verify a preview before inviting teammates.

Studio creates its workspace tables on first use. Existing project invitations and guest review links keep their own access rules. Check those links separately when changing team access. If you need to roll back, stop the service and restore the complete pre-upgrade backup. Review any newer changes and revocations before reopening access.

## Release scope

This candidate targets a single SQLite-backed deployment. Managed cloud recovery, profile synchronization between devices, payment processing and old hosted panel snapshots are outside this distribution. Check app-specific capabilities before promising automatic image capture. The end-to-end test uses Penpot 2.20.0, a separate oidc-provider 9.16.2 identity service and two synthetic identities. It checks sign-in, tenant isolation, persistence, color and width changes, stale edits and linked components. Check the permissions and setup of your own provider before connecting real projects.

The [integration test](tests/penpot/editor.py) runs the editor in an isolated job. [Its workflow](.github/workflows/penpot.yml) describes the setup. Test credentials and certificates are generated for each run. Keep this fixture separate from real deployments.
