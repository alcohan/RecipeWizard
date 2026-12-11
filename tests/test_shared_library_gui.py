'''The shared library service and Configure page, with a local-folder
remote and a stand-in for sign-in.'''
import os

import pytest

from utilities import sync
from utilities.cloud import connection as cf
from utilities.cloud.remote import FolderRemote

CONN = cf.Connection(tenant='example.onmicrosoft.com', client_id='00000000-0000-0000-0000-000000000001',
                     drive_id='D1', root='RecipeWizard', label='Test library')


@pytest.fixture
def qapp():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    QCoreApplication.setOrganizationName('RecipeWizardTests')
    QCoreApplication.setApplicationName('RecipeWizardTests')
    return app


class FakeAuth:
    def __init__(self):
        self.signed_in = None

    def user(self):
        return self.signed_in

    def sign_in(self, hwnd=None):
        self.signed_in = {'name': 'Adrian', 'upn': 'adrian@example.com'}
        return self.signed_in

    def sign_out(self):
        self.signed_in = None


def wait(qapp, service, timeout=10.0):
    import time
    from PySide6.QtCore import QThreadPool
    end = time.time() + timeout
    while time.time() < end:
        QThreadPool.globalInstance().waitForDone(10)
        qapp.processEvents()
        if not service.busy:
            qapp.processEvents()
            if not service.busy:
                return
    raise AssertionError('service stayed busy')


@pytest.fixture
def service(qapp, lib, tmp_path, monkeypatch):
    from gui.services.shared_library import SharedLibraryService
    from utilities import backup
    monkeypatch.setattr(backup, 'default_backup_dir', lambda: str(tmp_path / 'backups'))
    remote = FolderRemote(str(tmp_path / 'share'))
    auth = FakeAuth()
    svc = SharedLibraryService(data_dir=str(tmp_path / 'data'),
                               remote_factory=lambda _auth, _conn: remote,
                               auth_factory=lambda _conn, _extra: auth)
    (tmp_path / 'data').mkdir()
    svc.remote, svc.fake_auth = remote, auth
    return svc


def test_connect_sign_in_edit_publish(qapp, service, tmp_path):
    from gui.tabs.shared_library_page import SharedLibraryPage
    page = SharedLibraryPage(service)
    assert page.connect_card.isVisibleTo(page) and not page.card.isVisibleTo(page)

    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    results = []
    service.connect_file(path, 0, lambda user, error: results.append((user, error)))
    wait(qapp, service)
    assert results == [({'name': 'Adrian', 'upn': 'adrian@example.com'}, None)]
    assert cf.load_state(service.state_file).extra['account'] == 'adrian@example.com'
    assert service.status.state == sync.EMPTY
    assert page.card.isVisibleTo(page) and page.values['account'].text().startswith('Adrian')
    assert not page.publish_btn.isVisibleTo(page)        # not editing yet

    service.start_editing(lambda r, e: results.append(e))
    wait(qapp, service)
    assert results[-1] is None and service.editing
    assert page.publish_btn.isVisibleTo(page) and page.share_btn.isVisibleTo(page)

    service.prepare_publish(lambda pair, e: results.append((pair, e)))
    wait(qapp, service)
    (status, changes), error = results[-1]
    assert error is None and status.state == sync.EMPTY and changes

    service.publish(lambda p, e: results.append((p, e)))
    wait(qapp, service)
    pointer, error = results[-1]
    assert error is None and pointer['published_by'] == 'Adrian'
    assert service.status.state == sync.UP_TO_DATE
    assert page.values['status'].text() == 'Up to date'

    share = str(tmp_path / 'again.rwshare')
    service.write_connection_file(share)
    assert cf.read_connection(share) == CONN


def test_errors_come_back_typed(qapp, service, tmp_path):
    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    service.connect_file(path, 0, None)
    wait(qapp, service)
    got = []
    service.publish(lambda p, e: got.append(e))
    wait(qapp, service)
    assert isinstance(got[0], sync.NotEditing)


def test_offline_status_and_disconnect(qapp, service, tmp_path):
    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    service.connect_file(path, 0, None)
    wait(qapp, service)
    service.remote.offline = True
    service.check()
    wait(qapp, service)
    assert service.status.state == sync.OFFLINE
    service.disconnect()
    assert not service.connected and not os.path.exists(service.state_file)


def test_bad_connection_file_is_refused(qapp, service, tmp_path):
    path = tmp_path / 'bad.rwshare'
    path.write_text('{"format": "nope"}', encoding='utf-8')
    with pytest.raises(cf.ConnectionFileError):
        service.connect_file(str(path), 0, None)
    assert not service.connected


def test_connection_changes_wait_while_busy(qapp, service, tmp_path):
    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    service.busy = True
    assert service.connect_file(path, 0, None) is False
    assert not service.connected and not os.path.exists(service.state_file)
    service.busy = False
    service.connect_file(path, 0, None)
    wait(qapp, service)
    service.busy = True
    assert service.disconnect() is False and service.sign_out() is False
    assert service.connected
    service.busy = False


# --- background (slice 3) -------------------------------------------------------

def _connected(qapp, service, tmp_path, editing=False):
    path = str(tmp_path / 'lib.rwshare')
    cf.write_connection(CONN, path)
    service.connect_file(path, 0, None)
    wait(qapp, service)
    if editing:
        service.start_editing(lambda r, e: None)
        wait(qapp, service)
    return service


def _other(service, tmp_path, lib_path, name='Bea'):
    '''Someone else on the same remote, with their own library copy.'''
    import shutil
    base = tmp_path / name
    base.mkdir()
    db_path = str(base / 'builder.db')
    shutil.copyfile(lib_path, db_path)
    return sync.SharedLibrary(
        service.remote, cf.SyncState(connection=CONN), str(base / 'sync.json'),
        {'name': name, 'upn': f'{name.lower()}@example.com'}, db_path=db_path,
        images_dir=str(base / 'ing'), recipe_images_dir=str(base / 'rec'),
        branding_dir=str(base / 'brand'), backup_dir=str(base / 'backups'), machine=f'{name}-PC')


def test_poll_keeps_the_claim_fresh_and_reports_a_takeover(qapp, service, tmp_path, lib):
    _connected(qapp, service, tmp_path, editing=True)
    lost = []
    service.editingLost.connect(lost.append)
    service.poll()
    wait(qapp, service)
    assert service.editing and not lost and service.status.state == sync.EMPTY

    bea = _other(service, tmp_path, lib.path)
    bea.start_editing(takeover=True)
    service.poll()
    wait(qapp, service)
    assert not service.editing
    assert lost and lost[0]['name'] == 'Bea'


def test_poll_skips_when_signed_out_or_busy(qapp, service, tmp_path):
    _connected(qapp, service, tmp_path)
    service.busy = True
    assert service.poll() is False
    service.busy = False
    service.fake_auth.sign_out()
    assert service.poll() is False


def _startup(tmp_path, service, **kw):
    from gui.services.shared_library import startup_pull
    return startup_pull(data_dir=service.data_dir, remote_factory=lambda _a, _c: service.remote,
                        auth_factory=lambda _c, _e: service.fake_auth, **kw)


def test_startup_pulls_a_newer_version_when_clean(qapp, service, tmp_path, lib):
    _connected(qapp, service, tmp_path)
    bea = _other(service, tmp_path, lib.path)
    bea.start_editing()
    bea.publish()
    service.check()
    wait(qapp, service)
    # Never pulled here, so local counts as changed: startup leaves it.
    assert _startup(tmp_path, service) is None
    service.pull(lambda r, e: None)
    wait(qapp, service)
    assert service.status.state == sync.UP_TO_DATE

    import sqlite3
    con = sqlite3.connect(bea.db_path)
    con.execute("INSERT INTO Recipes (Name, Unit, OutputQty) VALUES ('Greek', 'ea', 1);")
    con.commit()
    con.close()
    bea.publish()
    pulled = _startup(tmp_path, service)
    assert pulled and pulled['published_by'] == 'Bea'
    names = {r[0] for r in sqlite3.connect(lib.path).execute('SELECT Name FROM Recipes')}
    assert 'Greek' in names


def test_startup_gives_up_quickly(qapp, service, tmp_path, monkeypatch):
    import time
    _connected(qapp, service, tmp_path)
    monkeypatch.setattr(service.remote, 'read', lambda *a, **k: time.sleep(3))
    started = time.time()
    assert _startup(tmp_path, service, budget=0.3) is None
    assert time.time() - started < 2


def test_startup_does_nothing_when_signed_out(qapp, service, tmp_path):
    _connected(qapp, service, tmp_path)
    service.fake_auth.sign_out()
    assert _startup(tmp_path, service) is None


# --- conflicts and polish (slice 4) ----------------------------------------------

def _add_recipe(path, name):
    import sqlite3
    con = sqlite3.connect(path)
    con.execute("INSERT INTO Recipes (Name, Unit, OutputQty) VALUES (?, 'ea', 1);", (name,))
    con.commit()
    con.close()


def _diverged(qapp, service, tmp_path, lib):
    '''Published by me, then by Bea; meanwhile a recipe of mine here.'''
    _connected(qapp, service, tmp_path, editing=True)
    service.publish(lambda p, e: None)
    wait(qapp, service)
    service.stop_editing()
    wait(qapp, service)
    bea = _other(service, tmp_path, lib.path)
    bea.pull()
    bea.start_editing()
    _add_recipe(bea.db_path, 'Greek')
    bea.publish()
    bea.stop_editing()
    _add_recipe(lib.path, 'Mine')
    return bea


def test_merge_keeps_theirs_and_adds_mine(qapp, service, tmp_path, lib):
    import sqlite3
    _diverged(qapp, service, tmp_path, lib)
    service.start_editing(lambda r, e: None)
    wait(qapp, service)
    assert service.status.state == sync.DIVERGED
    got = []
    service.plan_merge(lambda p, e: got.append((p, e)))
    wait(qapp, service)
    plan, error = got[0]
    assert error is None and not plan.conflicts
    service.merge(plan, [], lambda r, e: got.append((r, e)))
    wait(qapp, service)
    (report, saved), error = got[1]
    assert error is None and os.path.isfile(saved)
    assert 'Mine' in report.added['recipes']
    names = {r[0] for r in sqlite3.connect(lib.path).execute('SELECT Name FROM Recipes')}
    assert {'Greek', 'Mine'} <= names
    assert service.status.state == sync.DIRTY          # merged, not yet published
    service.publish(lambda p, e: got.append(e))
    wait(qapp, service)
    assert got[-1] is None and service.status.state == sync.UP_TO_DATE


def _clicking(monkeypatch, label, seen):
    from PySide6.QtWidgets import QMessageBox

    def exec_(box):
        seen.append([b.text() for b in box.buttons()])
        seen.append(box.defaultButton().text())
        next(b for b in box.buttons() if b.text() == label).click()
        return 0

    monkeypatch.setattr(QMessageBox, 'exec', exec_)


def test_conflict_choices(qapp, monkeypatch):
    from gui.dialogs import sync_conflict
    status = sync.Status(sync.DIVERGED, True, {'published_by': 'Bea', 'published_at': '2026-12-10T15:30:00Z'})
    changes = sync.Changes(recipes=['Mine'])
    seen = []
    _clicking(monkeypatch, 'Merge', seen)
    assert sync_conflict.ask(None, status, changes) == sync_conflict.MERGE
    assert set(seen[0]) == {'Merge', 'Replace mine', 'Not now'} and seen[1] == 'Not now'
    _clicking(monkeypatch, 'Replace mine', [])
    assert sync_conflict.ask(None, status, changes) == sync_conflict.THEIRS
    _clicking(monkeypatch, 'Not now', [])
    assert sync_conflict.ask(None, status, changes) is None


def _plan():
    plan = sync.MergePlan({'published_by': 'Bea'})
    plan.conflicts = [('recipes', 'Cobb'), ('ingredients', 'Kale'), ('recipes', 'Salad')]
    plan.deleted_there = {('recipes', 'Salad')}
    plan.deleted_here = [('recipes', 'Soup')]
    return plan


def test_conflict_dialog_checks_the_ones_to_keep_mine(qapp):
    from PySide6.QtCore import Qt
    from gui.dialogs import sync_conflict
    dialog = sync_conflict.ConflictDialog(_plan())
    labels = [dialog.list.item(i).text() for i in range(dialog.list.count())]
    assert labels == ['Recipe: Cobb', 'Ingredient: Kale', 'Recipe: Salad (deleted in theirs)']
    assert dialog.mine() == []
    dialog.list.item(1).setCheckState(Qt.Checked)
    assert dialog.mine() == [('ingredients', 'Kale')]
    assert sync_conflict.pick_conflicts(None, sync.MergePlan({})) == []


def test_merge_details_say_where_each_item_came_from():
    from gui.dialogs import sync_conflict
    from utilities import backup
    report = backup.MergeReport()
    report.added['recipes'] = ['Mine']
    report.replaced['ingredients'] = ['Kale']
    details = sync_conflict.merge_details(_plan(), report, [('ingredients', 'Kale')], 'before.rwbackup')
    assert 'Added from yours, recipes (1):\n    Mine' in details
    assert 'Yours kept, ingredients (1):\n    Kale' in details
    assert 'Theirs kept, recipes (2):\n    Cobb\n    Salad' in details
    assert 'Deleted here, still in theirs, recipes (1):\n    Soup' in details
    assert sync_conflict.merge_summary(_plan(), report, [('ingredients', 'Kale')]).startswith(
        'Your changes kept: 2 items.')


def test_health_card_follows_the_shared_library(qapp, service, tmp_path):
    from gui.tabs.library_health_tab import LibraryHealthTab
    tab = LibraryHealthTab(shared=service)
    _connected(qapp, service, tmp_path)                  # before the page is ever built
    qapp.processEvents()
    assert not tab.shared_card.isWindow() and not tab.shared_card.isVisible()
    tab.refresh()
    assert tab.shared_card.isVisibleTo(tab)
    assert 'Test library' in tab.shared_card.lines.text()
    tab.refresh()                                        # survives a rebuild
    assert tab.shared_card.isVisibleTo(tab) and 'Nothing published' in tab.shared_card.lines.text()


def test_opening_another_library_asks_first(qapp, service, tmp_path, monkeypatch):
    import dataclasses
    from PySide6.QtWidgets import QMessageBox
    from gui.tabs.shared_library_page import SharedLibraryPage
    _connected(qapp, service, tmp_path)
    page = SharedLibraryPage(service)
    other = str(tmp_path / 'other.rwshare')
    cf.write_connection(dataclasses.replace(CONN, drive_id='D2', label='Other'), other)
    asked = []
    monkeypatch.setattr(QMessageBox, 'question', lambda *a, **k: asked.append(a[2]) or QMessageBox.Cancel)
    page.open_path(other)
    assert asked == ['Switch from Test library to Other?'] and service.connection == CONN
    page.open_path(str(tmp_path / 'lib.rwshare'))          # the same library: nothing to ask
    assert len(asked) == 1 and 'Already connected' in page.message.text()


def _settle(qapp, service, rounds=5):
    for _ in range(rounds):
        wait(qapp, service)
        qapp.processEvents()


def test_photos_come_after_the_pull_in_the_background(qapp, service, tmp_path, lib):
    from PIL import Image
    _connected(qapp, service, tmp_path)
    _settle(qapp, service)
    bea = _other(service, tmp_path, lib.path)
    os.makedirs(bea.images_dir)
    for n in range(2):
        Image.new('RGB', (8, 8)).save(os.path.join(bea.images_dir, f'p{n}.png'))
    bea.start_editing()
    _add_recipe(bea.db_path, 'Greek')
    bea.publish()
    here = tmp_path / 'here'
    for name in ('images_dir', 'recipe_images_dir', 'branding_dir'):
        (here / name).mkdir(parents=True)
        setattr(service.lib, name, str(here / name))
    progress, arrived, pulled = [], [], []
    service.progress.connect(lambda d, t, text: progress.append((d, t, text)))
    service.photosArrived.connect(arrived.append)
    service.pull(lambda r, e: pulled.append((r, e)))
    wait(qapp, service)
    (result, error), = pulled
    assert error is None and result['photos'] == 0          # not inside the pull
    _settle(qapp, service)
    assert arrived == [2]
    assert sorted(os.listdir(here / 'images_dir')) == ['p0.png', 'p1.png']
    assert any(text == 'Downloading' for _, _, text in progress)
    assert (1, 2, 'Downloading photos') in progress
    assert not service.photos_pending


def test_offline_photos_wait_quietly(qapp, service, tmp_path):
    _connected(qapp, service, tmp_path)
    _settle(qapp, service)
    service.photos_pending = True
    progress = []
    service.progress.connect(lambda *a: progress.append(a))
    service._after_check(sync.Status(sync.OFFLINE))
    _settle(qapp, service)
    assert service.photos_pending and progress == []


def test_status_bar_activity_and_flash(qapp):
    import time
    from gui.widgets.status_bar import RecipeWizardStatusBar
    bar = RecipeWizardStatusBar()
    bar.set_activity('Downloading photos', 3, 40)
    assert bar._activity_label.text() == 'Downloading photos 3 of 40'
    assert (bar._activity_bar.minimum(), bar._activity_bar.maximum(), bar._activity_bar.value()) == (0, 40, 3)
    bar.set_activity('Downloading')
    assert bar._activity_bar.maximum() == 0                  # busy, no count
    bar.set_activity(None)
    assert not bar._activity_label.isVisibleTo(bar) and not bar._activity_bar.isVisibleTo(bar)

    bar.set_shared('Shared · Up to date')
    bar.flash_shared('Shared · Updated ✓', ms=50)
    bar.set_shared('Shared · Local changes')                 # arrives during the flash
    assert bar._shared_label.text() == 'Shared · Updated ✓'
    end = time.time() + 2
    while time.time() < end and bar._shared_label.text() != 'Shared · Local changes':
        qapp.processEvents()
        time.sleep(0.01)
    assert bar._shared_label.text() == 'Shared · Local changes'
