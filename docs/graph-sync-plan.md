# Shared library over Microsoft Graph — plan

Goal: people sign in with their work account, connect to one SharePoint library once, and the library stays in sync in the background. One person edits; everyone else reads. Publishing is always deliberate. Conflicts are rare and handled explicitly.

## Decisions

| Question | Decision |
|---|---|
| Viewers editing locally | Allowed. They can tinker freely; they just can't publish by accident. |
| Pull | **Automatic** when the library has no unpublished changes, since nothing can be lost (a safety backup is kept anyway). **Ask** when it has local changes. |
| Publish | **Always deliberate**: a confirmation that lists what changed. Never automatic, never by Enter alone. |
| Who can publish | Only someone who has **started editing** (holds `editor.json`) *and* has write access in SharePoint. |
| Tenant info | Nothing in the repo or the public release exe. A **connection file** distributed inside the org carries it. |
| Permissions | Least privilege: **one library** (`Lists.SelectedOperations.Selected`) if Graph supports it for our calls. Otherwise `Sites.Selected` on a **dedicated site** that holds only this library. |

Why publishing isn't automatic even though conflicts are safe: the If-Match check means nothing is ever overwritten silently, so automatic publishing would be technically safe. The risk is intent, not conflicts: tinkering would go out to everyone. If the deliberate flow feels heavy after use, add "Publish automatically when closing" later as an opt-in setting for the editor.

## Model

- **The library stays local.** `builder.db` and the photo folders don't move. SharePoint holds published snapshots, never a live database.
- **Publish** = data-only `.rwbackup` (`backup.create_backup`) uploaded as a new version, then the pointer file moved to it.
- **Pull** = download the version the pointer names and `backup.restore_overwrite` it.
- **Conflict detection** = the pointer is only written with `If-Match: <etag we last saw>`. A 412 means someone published since our last pull.
- **Two gates on publishing:**
  1. SharePoint permission: Read → can never publish (403); Contribute → may.
  2. **Start editing** in the app: claims `editor.json`. The claim persists on that machine across restarts until **Stop editing** or a takeover. Publish controls appear only while you hold it.

  The main editor starts editing once and stays that way. Others with write access stay in viewer mode unless they choose to edit.

## Remote layout (one SharePoint library, or a folder in it)

```
<shared root>/
  current.json            pointer: newest version (the only file ever overwritten, always with If-Match)
  editor.json             who is editing (If-Match too)
  versions/
    20261210T153012Z_acohan.rwbackup   data-only snapshots, created with conflictBehavior=fail
  photos/
    ingredients/<file>    added only when missing (same rule as restore_merge)
    recipes/<file>
    branding/logo.<ext>
```

`current.json`:
```json
{"version": "20261210T153012Z_acohan", "file": "versions/20261210T153012Z_acohan.rwbackup",
 "sha256": "…", "base": "20261208T091500Z_acohan",
 "published_at": "2026-12-10T15:30:12Z", "published_by": "Adrian Cohan",
 "summary": "3 recipes, 2 ingredients", "app_version": "0.2.0", "migrations": ["…"]}
```

`editor.json`: `{"name", "upn", "machine", "since", "last_seen"}`.
- The editor's app updates `last_seen` every 10 min while open. The claim is not released on close, because the editor stays the editor.
- Someone else can take over. They're shown the holder and when the holder was last active, and the previous holder sees "Editing was taken over by …" on their next check.

## Connection file (keeps tenant info out of the repo and the exe)

`RecipeWizard.rwshare`, a small JSON file. The editor or IT shares it once, through Teams or the SharePoint library itself:
```json
{"format": "RecipeWizard shared library", "version": 1,
 "tenant": "<tenant-id>", "client_id": "<app-client-id>",
 "site_id": "<host,site-guid,web-guid>", "drive_id": "<library drive id>", "root": "RecipeWizard",
 "label": "Culinary › RecipeWizard"}
```

- **Setup for a user:** open the file (Configure › Shared library › Connect…, or double-click once the app registers the extension) → sign in → done.
- **Storage:** contents go to `sync.json` in the data folder. Nothing goes into QSettings, the repo or the build.
- **Making the file:** an editor-only "Create connection file…" action on the Configure page, available after the first connect. The very first file is made by hand from the IT checklist below, or by a small `tools/make_rwshare.py`. Both read IDs from local input, never from committed config.
- **Why a file instead of a pasted SharePoint link:** resolving a link needs `/shares`, which needs broader permissions than one library. With IDs in hand, every call goes straight to `/drives/{drive_id}/…`.

Client ID and tenant ID aren't secrets, but this keeps the public repo and the public release exe free of anything tenant-specific.

## Local state

`%APPDATA%\AdrianCohan\RecipeWizard\sync.json`: the connection fields above, plus
`{"base_version", "base_etag", "base_content_sha", "base_at", "editing": true|false}`.

- **Dirty** (unpublished local changes) = `content_sha()` ≠ `base_content_sha`. This hashes every table's rows, not the file, because `migrateDB` rewrites the file on every launch without changing any data. It skips `app_meta` and the recipe cost snapshot.
- **Behind** = the remote `current.json` version ≠ `base_version`.
- **Change summary** (for the publish confirmation and the pull prompt): Recipes and Ingredients with `updated_at > base_at`, by name. If the database is dirty but none have changed, show "Other library changes (prices, tags or settings)".

| dirty | behind | status |
|---|---|---|
| no | no | Up to date |
| no | yes | Newer version → pulled automatically |
| yes | no | Unpublished changes |
| yes | yes | Diverged → ask |

Plus: Not connected / Signed out / Offline / No access.

Known false positive: a migration that changes rows (the first launch after an app update) counts as a local change once. The change summary then says "Other library changes", and for a viewer the next pull asks instead of running silently.

## Modules

Everything below `gui/` is Qt-free, matching `utilities/updates.py` and `utilities/backup.py`.

| File | Role |
|---|---|
| `utilities/cloud/connection.py` | Read and validate `.rwshare` files, write them for "Create connection file…", load and save `sync.json`. |
| `utilities/cloud/auth.py` | MSAL `PublicClientApplication(client_id, authority=…/{tenant})`, `enable_broker_on_windows=True` (WAM). `token()` tries silent sign-in, then raises `AuthRequired`. `sign_in(parent_hwnd)` is interactive. `sign_out()`, `account()`. Without the broker, the token cache goes to `msal-extensions` (DPAPI) at `user_data_dir()/msal_cache.bin`. |
| `utilities/cloud/graph.py` | Thin `requests` client: bearer token, retry on 429/503/504 honoring `Retry-After`, timeouts, error mapping (`Offline`, `AuthRequired`, `Forbidden`, `NotFound`, `PreconditionFailed`). Upload sessions for files >4 MB use 5 MiB chunks (a multiple of 320 KiB). All paths are under `/drives/{drive_id}/root:/{root}/…`. |
| `utilities/cloud/remote.py` | Storage interface used by sync: `read(path, if_none_match=None) → (bytes, etag) \| NotModified`, `write(path, data, if_match=None, create_only=False) → etag`, `upload(path, local_file, create_only)`, `download(path, local_file)`, `list(folder)`, `delete(path)`. `GraphRemote` for production, `FolderRemote(path)` for tests (etag = content hash, If-Match emulated). |
| `utilities/sync.py` | The logic: `status()`, `changes()`, `pull()`, `publish()`, `resolve(choice)`, `start_editing(takeover=False)` / `stop_editing()` / `heartbeat()`, `prune(keep=20)`, `connect(remote)`, which handles first connect. Takes a `progress` callback like the backup functions. |
| `gui/services/shared_library.py` | `SharedLibraryService(QObject)`, shaped like `UpdateService`: polls every 5 min with a QTimer through `run_async`, and emits `statusChanged`. Owns the sign-in prompt, which needs the window handle. |
| `gui/tabs/shared_library_page.py` | Configure › **Shared library** card. |
| `gui/dialogs/sync_publish.py` | The publish confirmation, which is also the close reminder. |
| `gui/dialogs/sync_conflict.py` | Local changes vs a newer version. |

## Flows

**Connect (Configure › Shared library)**
1. Connect… → pick a `.rwshare` file → sign in. The account name shows on the card.
2. Probe access: read `current.json`; a write probe (`editor.json` with If-Match, unchanged content) tells Viewer from can-edit.
3. Then one of:
   - Remote empty: offer "Publish this library" (can-edit only).
   - Remote has a library: offer "Use the shared library" (pull, with a safety backup of the local one).
   - Both exist: same two buttons, with dates. Never auto-pick.
4. The card shows: account, library label, role, last published (by whom and when), a **Start editing / Stop editing** button, and "Create connection file…".

**Startup (splash, before the window builds, so no tabs are open)**
- `splash.step('Checking shared library…')`, with a hard 4-second budget. On timeout or offline, open the local copy and let the poller catch up.
- Behind and clean → pull silently. A status message afterwards: "Updated to Adrian's version from 3:30 PM".
- Behind and dirty → open locally, then show the conflict prompt once the window is up.

**While running**
- Poll `current.json` with `If-None-Match` every 5 min. A 304 is nearly free.
- Behind and clean:
  - No recipe tabs open → pull automatically, the same as at startup.
  - Tabs open → badge "Newer version · Refresh". A click closes the tabs (with save prompts) and pulls.

  Never yank open tabs.
- After a pull, run the same reload sequence as `_on_restore_database` (`refresh`, `scenarios_page.library_replaced`, `status_bar.refresh`, `library_health_tab.mark_stale`). Factor that sequence into `MainWindow.library_replaced()`.
- Status bar badge: `Shared · Up to date` / `Newer version · Refresh` / `Unpublished changes · Publish` (editing only; viewers see `Local changes`) / `Offline` / `Conflict`.

**Publish** (editing only: Tools menu, badge, close reminder)
1. Confirmation dialog: "Publish to Culinary › RecipeWizard?" plus the change summary. Buttons Publish / Cancel, **Cancel is the default button**.
2. Refuse if behind → conflict prompt.
3. `create_backup(tmp, include_images=False)` → sha256.
4. Upload new photos: list the remote `photos/*` and upload the missing names. Photos go **before** the pointer, so readers never see a version pointing at photos that aren't there yet.
5. Upload `versions/<id>.rwbackup` with `create_only`.
6. `write('current.json', …, if_match=base_etag)`. On 412 → conflict prompt. The orphan version file is removed by prune.
7. Update `sync.json`, then `prune()` in the background (keep 20 versions plus everything from the last 30 days; delete files no pointer names).

**Closing**
- Editing and dirty → the publish dialog as a reminder: Publish / Not now / Cancel (Cancel keeps the app open). **Not now is the default button.**
- Not editing → nothing to ask; local changes simply stay local.
- Offline → say so and close. The badge shows Unpublished changes next time.

**Conflict prompt** (local changes + a newer version), the same for editors and viewers:
- **Merge**: a three-way merge against the base (the version last pulled or published, downloaded again from `versions/`). Items are ingredients and recipes, matched by name and compared with their tags, allergens and components:
  - changed only here: mine; changed only there: theirs; changed the same way: either.
  - changed on both sides differently, or changed here and deleted there: a conflict. The user checks the ones to keep mine; the rest keep theirs.
  - deleted there and untouched here: stays deleted. Deleted here: not merged (theirs stays), and listed.
  - everything else only here (tags, prices, …) is added as `restore_merge` does.
  - Without the base (pruned), every item changed here that differs from theirs is a conflict.
  - Steps: snapshot mine → pull theirs → `restore_merge(my snapshot, prefer=…, skip=…)`. The editor is then offered to publish; a viewer's merged changes stay local.
- **Replace mine**: pull; mine goes to a safety backup.
- **Not now**: stay local; the badge keeps offering it.

**Migrations across versions**
- A pull runs `setup.migrateDB()` through `restore_overwrite`.
- If the published `migrations` include markers this build doesn't know, the publisher is on a newer app: block the pull and point to Help › Check for Updates.

## Permissions (least privilege)

Delegated only, so access is always the *intersection* of what the app is granted and what the signed-in user can do in SharePoint.

| Option | Scope | Grant |
|---|---|---|
| **A (preferred)** | `Lists.SelectedOperations.Selected`: the app reaches only libraries it's explicitly granted | `POST /sites/{site-id}/lists/{list-id}/permissions` with `{"roles":["write"],"grantedTo":{"application":{"id":"<client-id>"}}}` |
| **B (fallback)** | `Sites.Selected` on a **dedicated site** that holds only this library | `Grant-PnPAzureADAppSitePermission -AppId <client-id> -DisplayName RecipeWizard -Site <site-url> -Permissions Write` |

Plus `User.Read` and `offline_access`. **No** `Files.ReadWrite.All` or `Sites.ReadWrite.All`.

Verify in slice 2, before anything else: with option A, do the `/drives/{drive_id}/root:/…` driveItem calls we need (read with If-None-Match, write with If-Match, upload session, list children, delete) work? The granular "SelectedOperations" permissions are newer and their delegated coverage of drive endpoints needs a test against the tenant. If any call fails, use option B. The app doesn't care which, because the requested scope is a field in the connection file (`"scope"`, default A).

## Dependencies and packaging

- `requirements.txt`: `msal`, `msal[broker]` (installs `pymsalruntime`, Windows), `msal-extensions`.
- `RecipeWizard.spec`: `collect_dynamic_libs('pymsalruntime')` and `collect_data_files('pymsalruntime')`, plus hidden imports as needed. Test the one-file exe early; WAM in a frozen app is the most likely packaging snag.
- The release workflow needs no secrets and no tenant info.
- Broker interactive sign-in needs `parent_window_handle=int(window.winId())`.
- Optional: register `.rwshare` with the app so double-clicking it connects. This is per-user (HKCU), set the first time the app runs.

## Tests

The suite stays offline:
- `FolderRemote` tests: status table, automatic pull only when clean, publish→pull round trip, 412 → conflict, replace-mine / merge (conflicts, deletions, no base), publishing refused when not editing, photos uploaded only when missing, photos before pointer, prune keeps the pointed version, sha mismatch on download → error and library untouched, newer migrations → blocked, editor takeover.
- `connection.py`: `.rwshare` validation and the round trip.
- `graph.py` with a monkeypatched `requests.Session`: Retry-After handling, upload-session chunk boundaries, error mapping.
- Auth stays mostly manual (needs the tenant). Unit-test only the "silent fails → AuthRequired" path with a fake MSAL app.
- Test fixtures never contain real tenant or library IDs.

## Slices (one PR each)

1. **Sync core**: `connection.py`, `remote.py` (`FolderRemote`), `sync.py`, tests. No network, no UI.
2. **Graph + sign-in**: first the permissions spike (option A vs B against the tenant). Then `auth.py`, `graph.py`, `GraphRemote`, spec and requirements changes, the Configure › Shared library page (Connect, Start/Stop editing, manual Publish / Refresh, Create connection file). Verify a packaged build.
3. **Behind the scenes**: automatic pull at startup and while running, poller, status badge, close reminder, editor heartbeat and takeover.
4. **Conflicts and polish**: conflict prompt with Merge, prune, newer-migration block, `.rwshare` file association, Library health card ("Shared: published 2 h ago by …").

## Tenant setup (IT checklist)

1. SharePoint:
   - a document library for RecipeWizard (on a dedicated site if option B)
   - Contribute for the editor(s), Read for everyone else
2. Entra ID → App registrations → New:
   - single tenant
   - platform: Mobile and desktop applications
   - redirect URIs `http://localhost` and `ms-appx-web://microsoft.aad.brokerplugin/<client-id>`
   - no secret
3. API permissions (delegated): `User.Read`, `offline_access`, `Lists.SelectedOperations.Selected` (or `Sites.Selected`) → **Grant admin consent**.
4. Grant the app write on that one library (option A) or site (option B), with the call in the Permissions section. This needs an admin.
5. Collect for the connection file: tenant ID, client ID, site ID, drive ID of the library, and the folder name inside it. Then `python tools/make_rwshare.py` writes the file (to Documents, never the repo; `*.rwshare` is git-ignored).
6. Check the permission: `python tools/graph_probe.py path/to/library.rwshare`. If anything fails, run it again with `--scope Sites.Selected`.
