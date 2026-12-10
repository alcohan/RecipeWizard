'''Where the shared library lives, and what this machine knows about it.

A connection file (.rwshare) is how a shared library is handed out
inside the organization. It carries the tenant, the app registration and
the SharePoint library, so none of that is in the repo or the release
build:

    {"format": "RecipeWizard shared library", "version": 1,
     "tenant": "<tenant id or domain>", "client_id": "<app client id>",
     "site_id": "<host,site-guid,web-guid>", "drive_id": "<library drive id>",
     "root": "RecipeWizard", "label": "Culinary › RecipeWizard",
     "scope": "Lists.SelectedOperations.Selected"}

SyncState is the local side, kept in sync.json in the data folder: the
connection plus the version this library was last pulled from or
published as (its "base").

    read_connection(path)           -> Connection   (ConnectionFileError if unusable)
    write_connection(conn, path)
    load_state(path)                -> SyncState | None
    save_state(state, path)
'''
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields

FORMAT = 'RecipeWizard shared library'
FORMAT_VERSION = 1
EXTENSION = '.rwshare'
STATE_FILE = 'sync.json'
DEFAULT_SCOPE = 'Lists.SelectedOperations.Selected'
SCOPES = (DEFAULT_SCOPE, 'Sites.Selected')

_GUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)
_DOMAIN = re.compile(r'^[a-z0-9-]+(\.[a-z0-9-]+)+$', re.IGNORECASE)


class ConnectionFileError(Exception):
    '''A connection file that can't be used, with a message for the user.'''


@dataclass
class Connection:
    tenant: str
    client_id: str
    drive_id: str
    root: str
    site_id: str = ''
    label: str = ''
    scope: str = DEFAULT_SCOPE

    @property
    def display_name(self):
        return self.label or self.root


def _clean_root(root):
    parts = [p for p in str(root or '').replace('\\', '/').split('/') if p]
    if any(p in ('.', '..') for p in parts):
        raise ConnectionFileError('The folder in this connection file is not valid.')
    return '/'.join(parts)


def parse_connection(data):
    '''A Connection from the decoded JSON of a connection file.'''
    if not isinstance(data, dict) or data.get('format') != FORMAT:
        raise ConnectionFileError("This isn't a RecipeWizard connection file.")
    if int(data.get('version') or 0) > FORMAT_VERSION:
        raise ConnectionFileError('This connection file is from a newer RecipeWizard. Update the app first.')
    values = {k: str(data.get(k) or '').strip() for k in
              ('tenant', 'client_id', 'drive_id', 'root', 'site_id', 'label', 'scope')}
    missing = [k for k in ('tenant', 'client_id', 'drive_id') if not values[k]]
    if missing:
        raise ConnectionFileError(f'This connection file is missing {", ".join(missing)}.')
    if not (_GUID.match(values['tenant']) or _DOMAIN.match(values['tenant'])):
        raise ConnectionFileError('The tenant in this connection file is not valid.')
    if not _GUID.match(values['client_id']):
        raise ConnectionFileError('The client ID in this connection file is not valid.')
    values['root'] = _clean_root(values['root'])
    values['scope'] = values['scope'] or DEFAULT_SCOPE
    if values['scope'] not in SCOPES:
        raise ConnectionFileError(f'Unknown permission in this connection file: {values["scope"]}.')
    return Connection(**values)


def read_connection(path):
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConnectionFileError(f"Couldn't read this connection file ({exc}).") from exc
    return parse_connection(data)


def connection_json(conn):
    return dict({'format': FORMAT, 'version': FORMAT_VERSION}, **asdict(conn))


def write_connection(conn, path):
    _write_json(path, connection_json(conn))


def default_filename(conn):
    '''"RecipeWizard.rwshare" from a label like "Culinary › RecipeWizard"
    (or "Culinary > RecipeWizard"): its last part, safe as a filename.'''
    last = re.split(r'[›>/\\|]', conn.display_name)[-1]
    name = ' '.join(re.sub(r'[<>:"/\\|?*\x00-\x1f]+', ' ', last).split()).strip(' .') or 'RecipeWizard'
    return name + EXTENSION


# --- local state ----------------------------------------------------------

@dataclass
class SyncState:
    connection: Connection
    base_version: str = ''    # the published version this library came from or was published as
    base_etag: str = ''       # current.json's etag at that version
    base_content_sha: str = ''  # content_sha() of the library right after that pull/publish
    base_at: str = ''         # UTC, 'YYYY-MM-DD HH:MM:SS' (SQLite datetime('now') form)
    editing: bool = False     # this machine holds editor.json
    base_archived: dict = field(default_factory=dict)  # {'Recipes'/'Ingredients': [ids archived then]}
    extra: dict = field(default_factory=dict)   # keys from a newer app, kept as they were


def state_path(data_dir):
    return os.path.join(data_dir, STATE_FILE)


def load_state(path):
    '''The saved SyncState, or None when not connected (or the file is
    unreadable, which is treated the same: connect again).'''
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
        conn = parse_connection(dict(data.get('connection') or {}, format=FORMAT))
    except (OSError, ValueError, ConnectionFileError, AttributeError, TypeError):
        return None
    known = {f.name for f in fields(SyncState)} - {'connection', 'extra'}
    values = {k: data[k] for k in known if k in data}
    values['editing'] = bool(values.get('editing'))
    extra = {k: v for k, v in data.items() if k not in known and k != 'connection'}
    return SyncState(connection=conn, extra=extra, **values)


def save_state(state, path):
    data = dict(state.extra)
    data.update({k: v for k, v in asdict(state).items() if k not in ('connection', 'extra')})
    data['connection'] = asdict(state.connection)
    _write_json(path, data)


def _write_json(path, data):
    part = path + '.part'
    with open(part, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, indent=2)
    os.replace(part, path)
