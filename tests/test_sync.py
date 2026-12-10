'''Shared library sync against a local-folder remote: two people,
Adrian (editing) and Bea (viewing), each with their own library.'''
import contextlib
import datetime
import io
import json
import os
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

import setup
from utilities import backup
from utilities import sync
from utilities.cloud import connection as cf
from utilities.cloud.remote import (
    NOT_MODIFIED, FolderRemote, Forbidden, NotFound, Offline, PreconditionFailed,
)

CONN = cf.Connection(tenant='example.onmicrosoft.com', client_id='00000000-0000-0000-0000-000000000001',
                     drive_id='b!test', root='RecipeWizard', label='Test library')


class Clock:
    def __init__(self):
        self.t = datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += datetime.timedelta(**kw)


def _sql(path, statement, params=()):
    con = sqlite3.connect(path)
    try:
        rows = con.execute(statement, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def add_recipe(member, name):
    '''A recipe edited "now" by the member's clock (updated_at is UTC).'''
    _sql(member.db_path, "INSERT INTO Recipes (Name, Unit, OutputQty, updated_at) VALUES (?, 'ea', 1, ?);",
         (name, member._now().strftime('%Y-%m-%d %H:%M:%S')))


def recipe_names(path):
    return {r[0] for r in _sql(path, 'SELECT Name FROM Recipes;')}


def _png(path):
    from PIL import Image
    Image.new('RGB', (8, 8), (10, 200, 10)).save(path)


def _member(tmp_path, name, db_path, remote, clock):
    base = tmp_path / name
    dirs = {k: base / k for k in ('ing', 'rec', 'brand', 'backups')}
    for d in dirs.values():
        d.mkdir(parents=True)
    return sync.SharedLibrary(
        remote, cf.SyncState(connection=CONN), str(base / 'sync.json'),
        {'name': name, 'upn': f'{name.lower()}@example.com'},
        db_path=db_path, images_dir=str(dirs['ing']), recipe_images_dir=str(dirs['rec']),
        branding_dir=str(dirs['brand']), backup_dir=str(dirs['backups']),
        machine=f'{name}-PC', now=clock)


@pytest.fixture
def world(lib, tmp_path):
    remote = FolderRemote(str(tmp_path / 'share'))
    clock = Clock()
    bea_db = str(tmp_path / 'bea.db')
    shutil.copyfile(lib.path, bea_db)
    adrian = _member(tmp_path, 'Adrian', lib.path, remote, clock)
    bea = _member(tmp_path, 'Bea', bea_db, remote, clock)
    return SimpleNamespace(remote=remote, clock=clock, a=adrian, b=bea, tmp=tmp_path)


def _published(world):
    '''Adrian starts editing and publishes his library with one recipe.'''
    add_recipe(world.a, 'Cobb')
    world.a.start_editing()
    return world.a.publish()


# --- connection file and state --------------------------------------------

def test_connection_round_trip(tmp_path):
    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    assert cf.read_connection(path) == CONN
    assert cf.read_connection(path).scope == cf.DEFAULT_SCOPE


@pytest.mark.parametrize('change, message', [
    ({'format': 'something else'}, "isn't a RecipeWizard"),
    ({'client_id': 'not-a-guid'}, 'client ID'),
    ({'tenant': 'bad tenant!'}, 'tenant'),
    ({'drive_id': ''}, 'missing drive_id'),
    ({'root': 'a/../b'}, 'folder'),
    ({'scope': 'Files.ReadWrite.All'}, 'Unknown permission'),
    ({'version': 99}, 'newer RecipeWizard'),
])
def test_connection_rejects(change, message):
    data = dict(cf.connection_json(CONN), **change)
    with pytest.raises(cf.ConnectionFileError, match=message):
        cf.parse_connection(data)


def test_state_round_trip_keeps_unknown_keys(tmp_path):
    path = str(tmp_path / 'sync.json')
    assert cf.load_state(path) is None
    state = cf.SyncState(connection=CONN, base_version='v1', editing=True, extra={'future': 1})
    cf.save_state(state, path)
    loaded = cf.load_state(path)
    assert loaded == state


# --- folder remote ----------------------------------------------------------

def test_folder_remote_concurrency(tmp_path):
    r = FolderRemote(str(tmp_path / 'r'))
    etag = r.write('a/b.json', b'1', create_only=True)
    with pytest.raises(PreconditionFailed):
        r.write('a/b.json', b'2', create_only=True)
    assert r.read('a/b.json', if_none_match=etag) is NOT_MODIFIED
    etag2 = r.write('a/b.json', b'2', if_match=etag)
    with pytest.raises(PreconditionFailed):
        r.write('a/b.json', b'3', if_match=etag)        # stale etag
    assert r.read('a/b.json') == (b'2', etag2)
    assert r.list('a') == ['b.json'] and r.list('missing') == []
    with pytest.raises(NotFound):
        r.read('nope.json')
    with pytest.raises(ValueError):
        r.read('../escape')
    r.readonly = True
    with pytest.raises(Forbidden):
        r.write('a/c.json', b'x')
    r.offline = True
    with pytest.raises(Offline):
        r.read('a/b.json')


# --- content hash -------------------------------------------------------------

def test_content_sha_ignores_rewrites_and_cost_snapshots(lib):
    before = sync.content_sha(lib.path)
    with contextlib.redirect_stdout(io.StringIO()):
        setup.migrateDB(lib.path)          # rewrites the file on every start
    assert sync.content_sha(lib.path) == before
    rid = lib.recipe('Cobb')
    after_add = sync.content_sha(lib.path)
    assert after_add != before
    lib.sql("UPDATE Recipes SET cost_snapshot = 1.23, cost_snapshot_at = '2030-01-01' WHERE Id = ?;", (rid,))
    assert sync.content_sha(lib.path) == after_add


# --- publishing and pulling -------------------------------------------------

def test_publish_needs_editing(world):
    with pytest.raises(sync.NotEditing):
        world.a.publish()
    assert world.a.check().state == sync.EMPTY


def test_first_publish_and_viewer_pull(world):
    pointer = _published(world)
    assert pointer['published_by'] == 'Adrian' and pointer['summary']
    assert world.a.check().state == sync.UP_TO_DATE

    # Bea's own library was never pulled: local and behind.
    assert world.b.check().state == sync.DIVERGED
    result = world.b.pull()
    assert result['safety'] and os.path.isfile(result['safety'])
    assert 'Cobb' in recipe_names(world.b.db_path)
    assert world.b.check().state == sync.UP_TO_DATE
    assert cf.load_state(world.b.state_file).base_version == pointer['version']


def test_clean_viewer_is_behind_then_pulls_without_safety(world):
    _published(world)
    world.b.pull()
    world.clock.advance(minutes=5)
    add_recipe(world.a, 'Greek')
    status = world.a.check()
    assert status.state == sync.DIRTY
    assert world.a.changes().recipes == ['Greek']
    assert world.b.check().state == sync.UP_TO_DATE
    world.a.publish()
    assert world.b.check().state == sync.BEHIND
    result = world.b.pull()
    assert result['safety'] is None
    assert {'Cobb', 'Greek'} <= recipe_names(world.b.db_path)


def test_clean_only_pull_leaves_local_changes(world):
    _published(world)
    world.b.pull()
    world.clock.advance(minutes=5)
    add_recipe(world.a, 'Greek')
    world.a.publish()
    add_recipe(world.b, 'Bea test')          # saved after the check said behind
    with pytest.raises(sync.ChangedHere):
        world.b.pull(clean_only=True)
    assert 'Bea test' in recipe_names(world.b.db_path)
    assert world.b.check().state == sync.DIVERGED


def test_archiving_and_restoring_are_named(world):
    _published(world)
    _sql(world.a.db_path, "UPDATE Recipes SET status = 'archived' WHERE Name = 'Cobb';")
    changes = world.a.changes()
    assert changes.archived['recipes'] == ['Cobb'] and not changes.recipes
    assert changes.summary() == '1 recipe archived'
    assert 'Archived recipes:\n    Cobb' in changes.details()
    world.a.publish()
    assert world.a.changes().summary() == ''
    _sql(world.a.db_path, "UPDATE Recipes SET status = 'active' WHERE Name = 'Cobb';")
    world.clock.advance(minutes=5)
    add_recipe(world.a, 'Greek')
    assert world.a.changes().summary() == '1 recipe edited, 1 recipe restored'


def test_pull_survives_restart_migration(world):
    _published(world)
    world.b.pull()
    with contextlib.redirect_stdout(io.StringIO()):
        setup.migrateDB(world.b.db_path)
    assert world.b.check().state == sync.UP_TO_DATE


def test_viewer_changes_make_it_diverged(world):
    _published(world)
    world.b.pull()
    add_recipe(world.b, 'Bea test')
    assert world.b.check().state == sync.DIRTY
    world.clock.advance(minutes=1)
    add_recipe(world.a, 'Greek')
    world.a.publish()
    assert world.b.check().state == sync.DIVERGED
    result = world.b.pull()
    assert os.path.isfile(result['safety'])
    assert 'Bea test' not in recipe_names(world.b.db_path)


def test_viewer_without_write_access_cant_start_editing(world):
    _published(world)
    world.remote.readonly = True
    with pytest.raises(Forbidden):
        world.b.start_editing(takeover=True)
    assert not world.b.state.editing


def test_publish_refuses_when_behind_and_force_keeps_mine(world):
    _published(world)
    world.b.pull()
    world.clock.advance(hours=1)                 # Adrian's claim goes stale
    world.b.start_editing()
    add_recipe(world.b, 'Bea special')
    world.b.publish()

    add_recipe(world.a, 'Adrian special')
    with pytest.raises(sync.EditorTaken):
        world.a.publish()                        # Bea took over editing
    assert not world.a.state.editing
    world.a.start_editing(takeover=True)
    with pytest.raises(sync.Behind):
        world.a.publish()
    pointer = world.a.publish(force=True)        # Keep mine
    assert pointer['upn'] == 'adrian@example.com'
    assert len(world.remote.list(sync.VERSIONS)) == 3   # Bea's version is still there


def test_conflicting_pointer_write_is_refused(world, monkeypatch):
    _published(world)
    add_recipe(world.a, 'Greek')
    real_upload = world.remote.upload

    def racing_upload(path, local_file, create_only=False):
        etag = real_upload(path, local_file, create_only)
        if path.startswith(sync.VERSIONS + '/'):
            world.remote.write(sync.POINTER, b'{"version": "someone-else"}')
        return etag

    monkeypatch.setattr(world.remote, 'upload', racing_upload)
    with pytest.raises(sync.Conflict):
        world.a.publish()
    assert world.a.check().state == sync.DIVERGED


def test_combine_keeps_both(world):
    _published(world)
    world.b.pull()
    add_recipe(world.b, 'Bea special')
    world.clock.advance(minutes=1)
    add_recipe(world.a, 'Adrian special')
    world.a.publish()

    world.b.start_editing(takeover=True)
    report, mine = world.b.combine()
    assert os.path.isfile(mine)
    assert {'Cobb', 'Bea special', 'Adrian special'} <= recipe_names(world.b.db_path)
    assert 'Bea special' in report.added['recipes']
    assert world.b.check().state == sync.DIRTY
    world.b.publish()
    assert world.a.check().state == sync.BEHIND


# --- editing claims ---------------------------------------------------------

def test_editing_claim_and_takeover(world):
    world.a.start_editing()
    with pytest.raises(sync.EditorTaken) as taken:
        world.b.start_editing()
    assert taken.value.holder['name'] == 'Adrian'
    assert world.b.check().editor['name'] == 'Adrian'

    world.clock.advance(minutes=20)
    assert world.a.heartbeat() is None           # keeps it fresh
    world.clock.advance(minutes=20)
    with pytest.raises(sync.EditorTaken):
        world.b.start_editing()                  # still fresh thanks to the beat

    world.b.start_editing(takeover=True)
    holder = world.a.heartbeat()
    assert holder['name'] == 'Bea' and not world.a.state.editing

    world.b.stop_editing()
    world.a.start_editing()                      # free again, no takeover needed
    assert world.a.state.editing


def test_stale_claim_needs_no_takeover(world):
    world.a.start_editing()
    world.clock.advance(minutes=31)
    world.b.start_editing()
    assert world.b.state.editing


# --- photos -------------------------------------------------------------------

def test_photos_travel_once(world):
    _png(os.path.join(world.a.images_dir, 'kale.png'))
    _png(os.path.join(world.a.recipe_images_dir, 'cobb.png'))
    _png(os.path.join(world.a.branding_dir, 'logo.png'))
    _published(world)
    assert world.remote.list('photos/ingredients') == ['kale.png']
    assert world.a._upload_photos() == 0          # nothing new to send

    result = world.b.pull()
    assert result['photos'] == 3
    assert os.path.isfile(os.path.join(world.b.images_dir, 'kale.png'))
    assert os.path.isfile(os.path.join(world.b.recipe_images_dir, 'cobb.png'))
    assert backup.logo_file(world.b.branding_dir) == 'logo.png'


# --- safety -------------------------------------------------------------------

def test_damaged_download_leaves_library_alone(world):
    pointer = _published(world)
    before = sync.content_sha(world.b.db_path)
    with open(os.path.join(world.remote.root, *pointer['file'].split('/')), 'ab') as fh:
        fh.write(b'garbage')
    with pytest.raises(sync.Damaged):
        world.b.pull()
    assert sync.content_sha(world.b.db_path) == before


def _rewrite_pointer(world, **changes):
    pointer, _ = world.a.published()
    world.remote.write(sync.POINTER, json.dumps(dict(pointer, **changes)).encode())


def test_newer_app_with_unknown_schema_is_blocked(world):
    pointer = _published(world)
    schema = dict(pointer['schema'], tables=pointer['schema']['tables'] + ['future_table'])
    _rewrite_pointer(world, app_version='99.0.0', schema=schema)
    assert world.b.check().newer_app
    with pytest.raises(sync.NewerApp):
        world.b.pull()


def test_newer_app_with_same_schema_pulls(world):
    _published(world)
    _rewrite_pointer(world, app_version='99.0.0')
    assert not world.b.check().newer_app
    world.b.pull()
    assert 'Cobb' in recipe_names(world.b.db_path)


def test_offline_and_signed_out_status(world):
    world.remote.offline = True
    assert world.a.check().state == sync.OFFLINE


# --- housekeeping -------------------------------------------------------------

def test_prune_keeps_recent_newest_and_current(world):
    pointer = _published(world)
    old = world.clock() - datetime.timedelta(days=90)
    for i in range(25):
        stamp = (old - datetime.timedelta(hours=i)).strftime('%Y%m%dT%H%M%SZ')
        world.remote.write(f'{sync.VERSIONS}/{stamp}_old{backup.EXTENSION}', b'x')
    world.remote.write(f'{sync.VERSIONS}/notes.txt', b'leave me')
    deleted = world.a.prune(keep=5)
    left = world.remote.list(sync.VERSIONS)
    assert len(deleted) == 21                    # 26 versions, newest 5 kept
    assert os.path.basename(pointer['file']) in left and 'notes.txt' in left


# --- review follow-ups ----------------------------------------------------------

@pytest.mark.parametrize('pointer', [
    {},
    {'version': 'v', 'sha256': 'x', 'file': '../builder.db'},
    {'version': 'v', 'sha256': 'x', 'file': 'versions/../../x.rwbackup'},
])
def test_malformed_pointer_is_damaged(world, pointer):
    _published(world)
    world.remote.write(sync.POINTER, json.dumps(pointer).encode())
    with pytest.raises(sync.Damaged):
        world.b.pull()


def test_new_logo_replaces_old_one(world):
    _png(os.path.join(world.a.branding_dir, 'logo.png'))
    _published(world)
    os.remove(os.path.join(world.a.branding_dir, 'logo.png'))
    _png(os.path.join(world.a.branding_dir, 'logo.jpg'))
    world.a._upload_photos()
    assert world.remote.list('photos/branding') == ['logo.jpg']


def test_claim_released_elsewhere_ends_editing(world):
    world.a.start_editing()
    world.b.start_editing(takeover=True)
    world.b.stop_editing()                      # editor.json now says "released by Bea"
    assert world.a.heartbeat()['released_by'] == 'Bea'
    assert not world.a.state.editing


def test_combine_failure_says_where_mine_went(world, monkeypatch):
    _published(world)
    add_recipe(world.a, 'Mine only')
    world.clock.advance(minutes=1)
    monkeypatch.setattr(backup, 'restore_merge', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    with pytest.raises(sync.CombineFailed) as failed:
        world.a.combine()
    assert os.path.isfile(failed.value.saved)


@pytest.mark.parametrize('label, name', [
    ('HomeOffice > RecipeWizard', 'RecipeWizard.rwshare'),
    ('Culinary › Recipes: 2027?', 'Recipes 2027.rwshare'),
    ('', 'RecipeWizard.rwshare'),
    ('...', 'RecipeWizard.rwshare'),
])
def test_default_filename_is_safe(label, name):
    import dataclasses
    assert cf.default_filename(dataclasses.replace(CONN, label=label, root='RecipeWizard')) == name


# --- release review follow-ups ----------------------------------------------

def test_pull_is_recorded_even_when_photos_fail(world, monkeypatch):
    from utilities.cloud.remote import Offline
    _png(os.path.join(world.a.images_dir, 'kale.png'))
    pointer = _published(world)
    real = world.remote.download

    def download(path, local):
        if path.startswith('photos/'):
            raise Offline('dropped')
        return real(path, local)

    monkeypatch.setattr(world.remote, 'download', download)
    result = world.b.pull()
    assert result['photos_done'] is False
    assert 'Cobb' in recipe_names(world.b.db_path)
    assert cf.load_state(world.b.state_file).base_version == pointer['version']
    assert world.b.check().state == sync.UP_TO_DATE
    monkeypatch.setattr(world.remote, 'download', real)
    world.clock.advance(minutes=5)
    add_recipe(world.a, 'Greek')
    world.a.publish()
    assert world.b.pull()['photos'] == 1                 # the missed photo comes next time


def test_keep_mine_replaces_only_the_version_agreed_to(world):
    first = _published(world)
    world.b.pull()
    world.b.start_editing(takeover=True)
    world.clock.advance(minutes=5)
    add_recipe(world.b, 'Greek')
    second = world.b.publish()
    world.a.start_editing(takeover=True)
    add_recipe(world.a, 'Mine')
    with pytest.raises(sync.Behind):
        world.a.publish(force=True, replacing=first['version'])     # it moved on to Bea's
    assert world.a.publish(force=True, replacing=second['version'])['published_by'] == 'Adrian'
