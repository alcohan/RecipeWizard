'''The shared library: publishing this library to a shared folder and
pulling what others published. No Qt here; the GUI runs these off the UI
thread and decides what to ask.

The library itself stays local. The shared root holds:

    current.json          the newest version (the only file overwritten, always with If-Match)
    editor.json           who is editing
    versions/<id>.rwbackup  data-only snapshots, never overwritten
    photos/ingredients/   photos, added when missing
    photos/recipes/
    photos/branding/      the print logo

Status, from two facts:
    dirty  = the library's content changed since the last pull or publish
             (content_sha: every row, not the file, since opening the
             app rewrites the file without changing any data)
    behind = current.json names a version other than the one we have

    clean, up to date   UP_TO_DATE      clean, behind   BEHIND (safe to pull)
    dirty, up to date   DIRTY           dirty, behind   DIVERGED (ask)

Publishing needs editing (this machine holds editor.json) and write
access; it never overwrites a newer version (merge it first), and the
pointer write is conditional, so two publishers can't both win.

Merging local changes with a newer version compares both with the
version they started from (the base, downloaded again from versions/):
an ingredient or recipe changed on one side only takes that side's;
changed on both, the user picks (conflicts). Items match by name, so a
rename is a delete plus an add; deletions here aren't merged (theirs
stays). Without the base (pruned), every item changed here that differs
from theirs is a conflict.

Known limits: a print logo replaced under the same filename isn't
re-uploaded; a migration that changes rows (after an app update) counts
as a local change once.

    lib = SharedLibrary(remote, state, state_file, user={'name': ..., 'upn': ...})
    lib.check()            -> Status
    lib.changes()          -> Changes
    lib.pull()             -> {'version', 'safety', 'photos'}
    lib.download_photos()  -> how many published photos were missing here

Long calls take `progress(done, total, text)` (total 0: no count).
    lib.publish()          -> the new current.json
    lib.plan_merge()       -> MergePlan (nothing changes yet)
    lib.merge(plan, use_mine) -> (MergeReport, path of my snapshot)
    lib.start_editing(takeover=False) / stop_editing() / heartbeat()
    lib.prune()            -> [deleted version files]
'''
import datetime
import hashlib
import json
import os
import pathlib
import re
import socket
import sqlite3
import tempfile
from dataclasses import dataclass, field

import config
import setup
from utilities import backup, updates
from utilities.cloud import connection as connection_file
from utilities.cloud.remote import (
    NOT_MODIFIED, AuthRequired, Forbidden, NotFound, Offline, PreconditionFailed, RemoteError,
)

POINTER = 'current.json'
EDITOR = 'editor.json'
VERSIONS = 'versions'
PHOTOS = 'photos'
EDITOR_STALE = datetime.timedelta(minutes=30)
KEEP_VERSIONS = 20
KEEP_DAYS = 30

UP_TO_DATE = 'up_to_date'
BEHIND = 'behind'
DIRTY = 'dirty'
DIVERGED = 'diverged'
EMPTY = 'empty'              # connected, nothing published yet
OFFLINE = 'offline'
SIGNED_OUT = 'signed_out'
NO_ACCESS = 'no_access'

_STAMP = '%Y%m%dT%H%M%SZ'


class SyncError(Exception):
    pass


class NotEditing(SyncError):
    def __init__(self):
        super().__init__('Start editing to publish.')


class Behind(SyncError):
    '''A newer version is published than the one this library came from.'''

    def __init__(self, published):
        self.published = published
        super().__init__(f'{published.get("published_by") or "Someone"} published a newer version.')


class Conflict(SyncError):
    '''Someone published while we were publishing.'''

    def __init__(self):
        super().__init__('Someone else published at the same time. Check again and retry.')


class NewerApp(SyncError):
    def __init__(self, version):
        self.version = version
        super().__init__(f'The shared library was published from RecipeWizard {version}. '
                         'Update the app to get it.')


class Damaged(SyncError):
    def __init__(self):
        super().__init__("The published version didn't download intact. Try again.")


class NothingPublished(SyncError):
    def __init__(self):
        super().__init__('Nothing has been published to the shared library yet.')


class ChangedHere(SyncError):
    '''A clean-only pull found local changes made since the check.'''

    def __init__(self):
        super().__init__('This library changed while refreshing, so it was left as it is.')


class MergeFailed(SyncError):
    '''The published version was pulled but adding mine back failed;
    `saved` is my library as it was.'''

    def __init__(self, saved, cause):
        self.saved = saved
        super().__init__(f"Couldn't add your changes back ({cause}). "
                         f'Your library before merging is saved as {os.path.basename(saved)}.')


class EditorTaken(SyncError):
    def __init__(self, holder):
        self.holder = holder
        who = holder.get('name') or holder.get('upn')
        super().__init__(f'{who} is editing the shared library.' if who
                         else 'Editing was stopped on another computer.')


@dataclass
class Status:
    state: str
    dirty: bool = False
    published: dict = None   # current.json, when it could be read
    editor: dict = None      # someone else holding editor.json (fresh or not)
    editing: bool = False
    error: str = ''
    newer_app: bool = False  # the published version needs a newer RecipeWizard

    @property
    def behind(self):
        return self.state in (BEHIND, DIVERGED)


@dataclass
class MergePlan:
    '''What merging the published version into this library will do,
    worked out before anything changes. Names are as shown; kinds are
    'ingredients' / 'recipes'.'''
    pointer: dict
    etag: str = None
    base_known: bool = True
    conflicts: list = field(default_factory=list)    # [(kind, name)] changed here and there
    deleted_there: set = field(default_factory=set)  # {(kind, name)} of conflicts they deleted
    mine: dict = field(default_factory=dict)         # {kind: [names]} changed only here: mine wins
    gone: dict = field(default_factory=dict)         # {kind: [names]} they deleted, unchanged here
    deleted_here: list = field(default_factory=list) # [(kind, name)] deleted here, still there: stays


def plan_merge(base, mine, theirs, changed_here=None):
    '''A MergePlan's choices from item_fingerprints() of the three
    libraries; `base` None when it's unknown, and then `changed_here`
    (Changes) says what changed here.'''
    plan = MergePlan(pointer=None, base_known=base is not None)
    here_all = changed_here is None or changed_here.everything or changed_here.other
    for kind in backup.ITEM_KINDS:
        b, m, t = (base or {}).get(kind, {}), mine.get(kind, {}), theirs.get(kind, {})
        plan.mine[kind], plan.gone[kind] = [], []
        if base is None and not here_all:
            named = list(getattr(changed_here, kind)) + list(changed_here.archived.get(kind) or []) \
                + list(changed_here.restored.get(kind) or [])
            here = {backup._norm(n) for n in named}
        for key in sorted(set(b) | set(m) | set(t)):
            bv, mv, tv = b.get(key), m.get(key), t.get(key)
            digest = {'b': bv and bv[1], 'm': mv and mv[1], 't': tv and tv[1]}
            name = (mv or tv or bv)[0]
            if mv is None:
                if bv is not None and tv is not None:
                    plan.deleted_here.append((kind, name))
                continue
            if base is not None:
                mine_changed = digest['m'] != digest['b']
                theirs_changed = digest['t'] != digest['b']
            else:
                mine_changed = (here_all or key in here) and digest['m'] != digest['t']
                theirs_changed = True
            if not mine_changed:
                if tv is None and bv is not None:
                    plan.gone[kind].append(name)
                continue
            if tv is None:
                if bv is not None:             # changed here, deleted there
                    plan.conflicts.append((kind, name))
                    plan.deleted_there.add((kind, name))
                continue                        # new here: added
            if digest['m'] == digest['t']:
                continue
            if theirs_changed:
                plan.conflicts.append((kind, name))
            else:
                plan.mine[kind].append(name)
    return plan


def _report(progress, done, total, text):
    if progress:
        progress(done, total, text)


def _count(items, word):
    return f'{len(items)} {word}{"s" if len(items) != 1 else ""}'


@dataclass
class Changes:
    recipes: list = field(default_factory=list)       # edited (or added), by name
    ingredients: list = field(default_factory=list)
    other: bool = False
    everything: bool = False     # never pulled or published here: the whole library
    archived: dict = field(default_factory=dict)      # {'recipes'/'ingredients': [names]}
    restored: dict = field(default_factory=dict)

    def __bool__(self):
        return bool(self.recipes or self.ingredients or self.other or self.everything
                    or any(self.archived.values()) or any(self.restored.values()))

    def summary(self):
        '''"3 recipes edited, 1 recipe archived", or "Other library changes".'''
        if self.everything:
            return 'Whole library'
        parts = []
        for verb, groups in (('edited', {'recipes': self.recipes, 'ingredients': self.ingredients}),
                             ('archived', self.archived), ('restored', self.restored)):
            for kind, word in (('recipes', 'recipe'), ('ingredients', 'ingredient')):
                if groups.get(kind):
                    parts.append(f'{_count(groups[kind], word)} {verb}')
        if parts:
            return ', '.join(parts)
        return 'Other library changes' if self.other else ''

    def details(self):
        '''The names behind the summary, one group per line block.'''
        lines = []
        for verb, groups in (('Edited', {'recipes': self.recipes, 'ingredients': self.ingredients}),
                             ('Archived', self.archived), ('Restored', self.restored)):
            for kind in ('recipes', 'ingredients'):
                names = groups.get(kind) or []
                if names:
                    lines.append(f'{verb} {kind}:')
                    lines.extend(f'    {n}' for n in names)
        return '\n'.join(lines)


def file_sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for block in iter(lambda: fh.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


# Not library content: migration markers and UI flags, and the cost
# snapshot the app stamps when a recipe tab closes.
_CONTENT_SKIP_TABLES = {'app_meta'}
_CONTENT_SKIP_COLUMNS = {('Recipes', 'cost_snapshot'), ('Recipes', 'cost_snapshot_at')}


def content_sha(db_path):
    '''sha256 over every table's rows (columns by name, rows sorted), so
    it changes only when the data does.'''
    uri = pathlib.Path(db_path).resolve().as_uri() + '?mode=ro'
    con = sqlite3.connect(uri, uri=True)
    h = hashlib.sha256()
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ' ORDER BY name;') if r[0] not in _CONTENT_SKIP_TABLES]
        for table in tables:
            cols = sorted(r[1] for r in con.execute(f'PRAGMA table_info("{table}");')
                          if (table, r[1]) not in _CONTENT_SKIP_COLUMNS)
            if not cols:
                continue
            h.update(f'\0{table}\0{",".join(cols)}\0'.encode('utf-8'))
            select = ', '.join(f'"{c}"' for c in cols)
            order = ', '.join(str(i) for i in range(1, len(cols) + 1))
            for row in con.execute(f'SELECT {select} FROM "{table}" ORDER BY {order};'):
                h.update(repr(row).encode('utf-8'))
    finally:
        con.close()
    return h.hexdigest()


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_iso(text):
    try:
        return datetime.datetime.strptime(str(text), '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


def _slug(upn):
    local = str(upn or '').split('@')[0].lower()
    return re.sub(r'[^a-z0-9-]+', '-', local).strip('-') or 'user'


def _valid_pointer(pointer):
    '''A current.json we can act on: a version, its file under
    versions/ and a checksum.'''
    file = pointer.get('file')
    return (isinstance(pointer.get('version'), str) and isinstance(pointer.get('sha256'), str)
            and isinstance(file, str) and file.startswith(VERSIONS + '/')
            and _safe_name(file[len(VERSIONS) + 1:]))


def _safe_name(name):
    return bool(name) and name == os.path.basename(name) and name not in ('.', '..') \
        and '/' not in name and '\\' not in name


class SharedLibrary:
    def __init__(self, remote, state, state_file, user, *, db_path=None, images_dir=None,
                 recipe_images_dir=None, branding_dir=None, backup_dir=None, machine=None, now=None):
        self.remote = remote
        self.state = state
        self.state_file = state_file
        self.user = {'name': user.get('name') or user.get('upn') or '', 'upn': user.get('upn') or ''}
        self.db_path = db_path or config.DATABASE
        self.images_dir = images_dir or config.INGREDIENTS_PATH
        self.recipe_images_dir = recipe_images_dir or config.RECIPE_IMAGES_PATH
        self.branding_dir = branding_dir or config.BRANDING_PATH
        self.backup_dir = backup_dir or backup.default_backup_dir()
        self.machine = machine or socket.gethostname()
        self._now = now or _utcnow
        self._pointer = None      # (etag, current.json) last read, for If-None-Match

    # --- reading the remote ------------------------------------------------

    def _read_json(self, path, if_none_match=None):
        '''(dict, etag), NOT_MODIFIED, or (None, None) when missing.'''
        try:
            got = self.remote.read(path, if_none_match=if_none_match)
        except NotFound:
            return None, None
        if got is NOT_MODIFIED:
            return NOT_MODIFIED
        data, etag = got
        try:
            value = json.loads(data.decode('utf-8'))
        except ValueError:
            value = {}
        return (value if isinstance(value, dict) else {}), etag

    def published(self):
        '''(current.json, etag), or (None, None) before anything is
        published. Asks with If-None-Match, so an unchanged pointer
        costs almost nothing.'''
        cached = self._pointer
        got = self._read_json(POINTER, if_none_match=cached[0] if cached else None)
        if got is NOT_MODIFIED:
            return cached[1], cached[0]
        pointer, etag = got
        self._pointer = (etag, pointer) if pointer is not None else None
        return pointer, etag

    def _editor(self):
        got = self._read_json(EDITOR)
        return got

    def _is_mine(self, record):
        return (record.get('upn') or '').lower() == self.user['upn'].lower() \
            and record.get('machine') == self.machine

    def _lost_claim(self, record):
        '''While editing: the record if editor.json no longer names this
        machine (taken over, or released by someone else), else None. A
        missing editor.json isn't lost; the next write claims it again.'''
        if record is not None and not self._is_mine(record):
            return record
        return None

    def _other_holder(self, record):
        '''The record if someone else holds editing, else None.'''
        if record and record.get('upn') and not self._is_mine(record):
            return record
        return None

    def is_fresh(self, record):
        seen = _parse_iso(record.get('last_seen'))
        return seen is not None and self._now() - seen < EDITOR_STALE

    # --- local -------------------------------------------------------------

    def is_dirty(self):
        return content_sha(self.db_path) != self.state.base_content_sha

    def changes(self):
        '''What changed here since the last pull or publish, by name.'''
        if not self.is_dirty():
            return Changes()
        if not self.state.base_version:
            return Changes(everything=True)
        since = self.state.base_at or ''
        uri = pathlib.Path(self.db_path).resolve().as_uri() + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        try:
            names = {}
            for table in ('Recipes', 'Ingredients'):
                names[table] = [r[0] for r in con.execute(
                    f'SELECT Name FROM {table} WHERE updated_at > ? ORDER BY Name COLLATE NOCASE;',
                    (since,))]
            # Archiving and restoring don't touch updated_at: compare
            # with what was archived at the last pull or publish.
            archived, restored = {}, {}
            if self.state.base_archived:
                for table in ('Recipes', 'Ingredients'):
                    was = set(self.state.base_archived.get(table) or [])
                    kind = table.lower()
                    archived[kind], restored[kind] = [], []
                    for rid, name, status in con.execute(
                            f"SELECT Id, Name, COALESCE(status, 'active') FROM {table}"
                            ' ORDER BY Name COLLATE NOCASE;'):
                        if status == 'archived' and rid not in was:
                            archived[kind].append(name)
                        elif status != 'archived' and rid in was:
                            restored[kind].append(name)
        finally:
            con.close()
        recipes, ingredients = names['Recipes'], names['Ingredients']
        changes = Changes(recipes, ingredients, archived=archived, restored=restored)
        changes.other = not changes
        return changes

    def _archived_ids(self):
        uri = pathlib.Path(self.db_path).resolve().as_uri() + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        try:
            return {table: [r[0] for r in con.execute(
                f"SELECT Id FROM {table} WHERE status = 'archived' ORDER BY Id;")]
                for table in ('Recipes', 'Ingredients')}
        finally:
            con.close()

    def _save(self):
        connection_file.save_state(self.state, self.state_file)

    def _set_base(self, version, etag, content=None, at=None):
        self.state.base_version = version
        self.state.base_etag = etag
        self.state.base_content_sha = content or content_sha(self.db_path)
        self.state.base_at = (at or self._now()).strftime('%Y-%m-%d %H:%M:%S')
        self.state.base_archived = self._archived_ids()
        self._save()

    def _safety_backup(self, prefix):
        os.makedirs(self.backup_dir, exist_ok=True)
        path = os.path.join(self.backup_dir, backup.timestamped_name(prefix))
        backup.create_backup(path, include_images=False, db_path=self.db_path)
        return path

    # --- status ------------------------------------------------------------

    def check(self):
        dirty = self.is_dirty()
        editing = self.state.editing
        try:
            pointer, _etag = self.published()
            editor, _ = self._editor()
        except AuthRequired as exc:
            return Status(SIGNED_OUT, dirty, editing=editing, error=str(exc))
        except Forbidden as exc:
            return Status(NO_ACCESS, dirty, editing=editing, error=str(exc))
        except (Offline, RemoteError) as exc:
            return Status(OFFLINE, dirty, editing=editing, error=str(exc))
        holder = self._other_holder(editor)
        if pointer is None:
            state = EMPTY
        else:
            behind = pointer.get('version') != self.state.base_version
            state = {(False, False): UP_TO_DATE, (False, True): BEHIND,
                     (True, False): DIRTY, (True, True): DIVERGED}[(dirty, behind)]
        newer = False
        if pointer is not None and state in (BEHIND, DIVERGED):
            try:
                self._check_app(pointer)
            except NewerApp:
                newer = True
        return Status(state, dirty, pointer, holder, editing, newer_app=newer)

    # --- pull --------------------------------------------------------------

    def _check_app(self, pointer):
        '''Refuse a version from a newer app whose schema this build
        doesn't know.'''
        version = pointer.get('app_version')
        if not updates.is_newer(version, config.__version__):
            return
        here = backup._schema(self.db_path)
        theirs = pointer.get('schema') or {}
        if not (set(theirs.get('tables') or []) <= set(here['tables'])
                and set(theirs.get('migrations') or []) <= set(here['migrations'])):
            raise NewerApp(version)

    def pull(self, progress=None, safety=True, clean_only=False, photos=True):
        '''Replace this library with the published version. When there
        are local changes (and `safety`), they go to a safety backup
        first; with `clean_only` they stop the pull (ChangedHere)
        instead. Photos missing here are downloaded unless `photos` is
        off (then download_photos() later).'''
        pointer, etag = self.published()
        if pointer is None:
            raise NothingPublished()
        if not _valid_pointer(pointer):
            raise Damaged()
        self._check_app(pointer)
        saved = []

        def before():
            if clean_only and self.is_dirty():
                raise ChangedHere()
            if safety and self.is_dirty():
                saved.append(self._safety_backup('RecipeWizard_before-pull'))

        got, photos_done = self._install(pointer, etag, progress, before, photos=photos)
        return {'version': pointer, 'safety': saved[0] if saved else None, 'photos': got,
                'photos_done': photos_done}

    def _download_version(self, pointer, folder):
        local = os.path.join(folder, 'version' + backup.EXTENSION)
        self.remote.download(pointer['file'], local)
        if file_sha(local) != pointer.get('sha256'):
            raise Damaged()
        return local

    def _install(self, pointer, etag, progress=None, before=None, at=None, photos=True):
        '''Replace this library with the version `pointer` names; then
        (photos, photos_done). `before()` runs once it's downloaded.'''
        _report(progress, 0, 0, 'Downloading')
        with tempfile.TemporaryDirectory(prefix='rwpull-') as tmp:
            local = self._download_version(pointer, tmp)
            if before:
                before()
            backup.restore_overwrite(local, db_path=self.db_path, images_dir=self.images_dir,
                                     recipe_images_dir=self.recipe_images_dir,
                                     branding_dir=self.branding_dir, progress=progress, safety=False)
        # The library is theirs now: record that before anything else can
        # fail. Photos are best-effort; missing ones come with the next pull.
        self._set_base(pointer['version'], etag, at=at)
        if not photos:
            return 0, False
        try:
            return self.download_photos(progress), True
        except RemoteError:
            return 0, False

    # --- photos ------------------------------------------------------------

    def _photo_folders(self):
        return (('ingredients', self.images_dir), ('recipes', self.recipe_images_dir))

    def _upload_photos(self, progress=None):
        todo = []
        for kind, folder in self._photo_folders():
            there = set(self.remote.list(f'{PHOTOS}/{kind}'))
            todo += [(kind, folder, name) for name in backup.image_files(folder) if name not in there]
        sent = 0
        for i, (kind, folder, name) in enumerate(todo):
            _report(progress, i, len(todo), 'Uploading photos')
            try:
                self.remote.upload(f'{PHOTOS}/{kind}/{name}', os.path.join(folder, name), create_only=True)
                sent += 1
            except PreconditionFailed:
                pass     # someone else just sent it
        logo = backup.logo_file(self.branding_dir)
        there = set(self.remote.list(f'{PHOTOS}/branding'))
        if logo and logo not in there:
            self.remote.upload(f'{PHOTOS}/branding/{logo}', os.path.join(self.branding_dir, logo))
            for old in there:
                self.remote.delete(f'{PHOTOS}/branding/{old}')
            sent += 1
        return sent

    def _fetch(self, remote_path, folder, name):
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, name)
        self.remote.download(remote_path, target + '.part')
        os.replace(target + '.part', target)

    def _missing_photos(self):
        '''[(remote path, folder, name)] of published photos not here.'''
        todo = []
        for kind, folder in self._photo_folders():
            here = set(backup.image_files(folder))
            for name in self.remote.list(f'{PHOTOS}/{kind}'):
                ext = os.path.splitext(name)[1].lower()
                if _safe_name(name) and ext in setup.IMAGE_EXTENSIONS and name not in here:
                    todo.append((f'{PHOTOS}/{kind}/{name}', folder, name))
        if backup.logo_file(self.branding_dir) is None:
            logos = [n for n in self.remote.list(f'{PHOTOS}/branding')
                     if os.path.splitext(n)[0] == backup.LOGO_STEM
                     and os.path.splitext(n)[1].lower() in backup.LOGO_EXTENSIONS]
            if logos:
                todo.append((f'{PHOTOS}/branding/{logos[0]}', self.branding_dir, logos[0]))
        return todo

    def download_photos(self, progress=None):
        '''Fetch published photos missing here; how many came.'''
        todo = self._missing_photos()
        for i, (path, folder, name) in enumerate(todo):
            _report(progress, i, len(todo), 'Downloading photos')
            self._fetch(path, folder, name)
        return len(todo)

    # --- publish -----------------------------------------------------------

    def _require_editor(self):
        if not self.state.editing:
            raise NotEditing()
        record, _ = self._editor()
        lost = self._lost_claim(record)
        if lost is not None:
            self.state.editing = False
            self._save()
            raise EditorTaken(lost)

    def publish(self, progress=None):
        '''Publish this library as a new version. Refuses when a newer
        version is published (Behind): merge it first.'''
        self._require_editor()
        pointer, etag = self.published()
        if pointer is not None and pointer.get('version') != self.state.base_version:
            raise Behind(pointer)
        changes = self.changes()
        now = self._now()
        stem = f'{now.strftime(_STAMP)}_{_slug(self.user["upn"])}'
        with tempfile.TemporaryDirectory(prefix='rwpublish-') as tmp:
            snap = os.path.join(tmp, stem + backup.EXTENSION)
            content = content_sha(self.db_path)
            manifest = backup.create_backup(snap, include_images=False, db_path=self.db_path,
                                            progress=progress)
            sha = file_sha(snap)
            self._upload_photos(progress)
            _report(progress, 0, 0, 'Uploading')
            version = stem
            for n in range(2, 10):
                try:
                    self.remote.upload(f'{VERSIONS}/{version}{backup.EXTENSION}', snap, create_only=True)
                    break
                except PreconditionFailed:
                    version = f'{stem}-{n}'
            else:
                raise Conflict()
        new = {
            'version': version,
            'file': f'{VERSIONS}/{version}{backup.EXTENSION}',
            'sha256': sha,
            'base': self.state.base_version,
            'published_at': _iso(now),
            'published_by': self.user['name'],
            'upn': self.user['upn'],
            'summary': changes.summary(),
            'app_version': config.__version__,
            'schema': manifest.get('schema') or {},
            'counts': manifest.get('counts') or {},
        }
        data = json.dumps(new, indent=2).encode('utf-8')
        try:
            if pointer is None:
                new_etag = self.remote.write(POINTER, data, create_only=True)
            else:
                new_etag = self.remote.write(POINTER, data, if_match=etag)
        except PreconditionFailed:
            self._pointer = None
            raise Conflict()
        self._pointer = (new_etag, new)
        self._set_base(version, new_etag, content, at=now)
        try:
            self.prune()
        except RemoteError:
            pass
        return new

    def plan_merge(self, progress=None):
        '''What merging the published version into this library would
        do (MergePlan). Changes nothing.'''
        pointer, etag = self.published()
        if pointer is None:
            raise NothingPublished()
        if not _valid_pointer(pointer):
            raise Damaged()
        self._check_app(pointer)
        base = None
        _report(progress, 0, 0, 'Checking for conflicts')
        with tempfile.TemporaryDirectory(prefix='rwplan-') as tmp:
            theirs = backup.backup_fingerprints(self._download_version(pointer, tmp))
            if self.state.base_version:
                local = os.path.join(tmp, 'base' + backup.EXTENSION)
                try:
                    self.remote.download(f'{VERSIONS}/{self.state.base_version}{backup.EXTENSION}', local)
                    base = backup.backup_fingerprints(local)
                except NotFound:
                    base = None              # pruned: compare with theirs only
        mine = backup.item_fingerprints(self.db_path)
        plan = plan_merge(base, mine, theirs, None if base is not None else self.changes())
        plan.pointer, plan.etag = pointer, etag
        return plan

    def merge(self, plan, use_mine=(), progress=None, photos=True):
        '''Take the planned version, then add back what's only here and
        what changed only here; for conflicts, mine where (kind, name)
        is in `use_mine`, else theirs. The result is unpublished. Returns
        (MergeReport, snapshot of my library before).'''
        norm = backup._norm
        use = {(kind, norm(name)) for kind, name in use_mine}
        prefer = {k: {norm(n) for n in plan.mine.get(k, ())} for k in backup.ITEM_KINDS}
        skip = {k: {norm(n) for n in plan.gone.get(k, ())} for k in backup.ITEM_KINDS}
        for kind, name in plan.conflicts:
            key = norm(name)
            if (kind, name) in plan.deleted_there:
                if (kind, key) not in use:
                    skip[kind].add(key)
            elif (kind, key) in use:
                prefer[kind].add(key)
        mine = self._safety_backup('RecipeWizard_before-merge')
        now = self._now()
        # The base is a second older than what's merged in, so the
        # publish summary names what came from mine.
        self._install(plan.pointer, plan.etag, progress, at=now - datetime.timedelta(seconds=1), photos=photos)
        try:
            report = backup.restore_merge(mine, db_path=self.db_path, images_dir=self.images_dir,
                                          recipe_images_dir=self.recipe_images_dir,
                                          branding_dir=self.branding_dir, progress=progress, safety=False,
                                          prefer=prefer, skip=skip)
            self._touch(report, now)
        except Exception as exc:
            raise MergeFailed(mine, exc) from exc
        return report, mine

    def _touch(self, report, now):
        '''Mark what came from mine as changed now.'''
        stamp = now.strftime('%Y-%m-%d %H:%M:%S')
        con = sqlite3.connect(self.db_path)
        try:
            for kind, table in (('ingredients', 'Ingredients'), ('recipes', 'Recipes')):
                for name in report.added[kind] + report.replaced[kind]:
                    con.execute(f'UPDATE {table} SET updated_at = ? WHERE Name = ?;', (stamp, name))
            con.commit()
        finally:
            con.close()

    # --- editing -----------------------------------------------------------

    def _record(self, since=None):
        now = _iso(self._now())
        return {'name': self.user['name'], 'upn': self.user['upn'], 'machine': self.machine,
                'since': since or now, 'last_seen': now}

    def _write_editor(self, record, etag):
        data = json.dumps(record, indent=2).encode('utf-8')
        if etag is None:
            return self.remote.write(EDITOR, data, create_only=True)
        return self.remote.write(EDITOR, data, if_match=etag)

    def start_editing(self, takeover=False):
        '''Claim editing. Raises EditorTaken when someone else is
        editing (and was active in the last 30 minutes) unless
        `takeover`; Forbidden without write access.'''
        record, etag = self._editor()
        holder = self._other_holder(record)
        if holder and self.is_fresh(holder) and not takeover:
            raise EditorTaken(holder)
        try:
            self._write_editor(self._record(), etag)
        except PreconditionFailed:
            record, _ = self._editor()
            raise EditorTaken(self._other_holder(record) or {'name': 'Someone'})
        self.state.editing = True
        self._save()

    def stop_editing(self):
        '''Stop editing here. Local first, so it holds even offline
        (the claim then just goes stale).'''
        self.state.editing = False
        self._save()
        record, etag = self._editor()
        if record and self._is_mine(record):
            released = {'released_by': self.user['name'], 'released_at': _iso(self._now())}
            try:
                self._write_editor(released, etag)
            except PreconditionFailed:
                pass

    def heartbeat(self):
        '''While editing, keep the claim fresh. Returns editor.json's
        record if the claim was lost (taken over, or released elsewhere;
        editing stops here), else None.'''
        if not self.state.editing:
            return None
        record, etag = self._editor()
        lost = self._lost_claim(record)
        if lost is not None:
            self.state.editing = False
            self._save()
            return lost
        since = record.get('since') if record else None
        try:
            self._write_editor(self._record(since), etag)
        except PreconditionFailed:
            pass     # changed under us; the next beat looks again
        return None

    # --- housekeeping ------------------------------------------------------

    def prune(self, keep=KEEP_VERSIONS, keep_days=KEEP_DAYS):
        '''Delete old version files: keeps the newest `keep`, any from
        the last `keep_days`, and the one current.json names.'''
        pointer, _ = self.published()
        current = os.path.basename(pointer['file']) if pointer else None
        names = sorted((n for n in self.remote.list(VERSIONS) if n.endswith(backup.EXTENSION)),
                       reverse=True)
        cutoff = self._now() - datetime.timedelta(days=keep_days)
        deleted = []
        for name in names[keep:]:
            if name == current:
                continue
            try:
                stamp = datetime.datetime.strptime(name[:16], _STAMP).replace(
                    tzinfo=datetime.timezone.utc)
            except ValueError:
                continue     # not ours; leave it
            if stamp >= cutoff:
                continue
            self.remote.delete(f'{VERSIONS}/{name}')
            deleted.append(name)
        return deleted
