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
