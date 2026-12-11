'''The shared library for the running window, on top of utilities.sync.

Holds the connection (sync.json), the sign-in and the SharedLibrary, and
runs every network call on the worker pool, one at a time. Results come
back as `done(result, error)` on the UI thread, with the exception
itself so callers can tell Behind from EditorTaken from Offline.

`statusChanged` carries the latest sync.Status (None when not
connected); `busyChanged` is true while a call is in flight;
`progress(done, total, text)` reports long calls (total 0: no count).

Pulls and merges replace the library without its photos; missing
photos then come in their own background call (fetch_photos), so the
window isn't held while a large photo library downloads. Offline, they
wait for a later check; `photosArrived(n)` says when some came.

In the background (start_background), it checks every 5 minutes and,
while editing, keeps the editing claim fresh; `editingLost` says when
someone else took it over. startup_pull() runs before the window
exists, from the splash.
'''
import os
import threading

from PySide6.QtCore import QObject, QTimer, Signal

import config
from gui.workers import run_async
from utilities import sync
from utilities.cloud import connection as cf
from utilities.cloud.auth import Auth
from utilities.cloud.graph import GraphClient, GraphRemote

CACHE_FILE = 'msal_cache.bin'
POLL_MS = 5 * 60 * 1000
FIRST_POLL_MS = 2000
STARTUP_BUDGET = 4.0      # seconds the splash waits for the shared library


def _make_auth(conn, extra, data_dir):
    return Auth(conn, os.path.join(data_dir, CACHE_FILE), username=extra.get('account'),
                display_name=extra.get('account_name'), broker=extra.get('broker', True))


def startup_pull(data_dir=None, budget=STARTUP_BUDGET, remote_factory=None, auth_factory=None):
    '''Before the window opens: when connected and signed in, and a
    newer version is published while nothing here is unpublished, pull
    it. Returns the version pulled (current.json) or None. Never raises
    and never asks; waits at most `budget` seconds for the check, so an
    offline start isn't slowed down.'''
    data_dir = data_dir or config.user_data_dir()
    state_file = cf.state_path(data_dir)
    state = cf.load_state(state_file)
    if state is None:
        return None
    try:
        auth = (auth_factory or (lambda c, e: _make_auth(c, e, data_dir)))(state.connection, state.extra)
        user = auth.user()
        if user is None:
            return None
        remote = (remote_factory or (lambda a, c: GraphRemote(GraphClient(a.token, timeout=budget),
                                                                 c.drive_id, c.root)))(auth, state.connection)
        lib = sync.SharedLibrary(remote, state, state_file, user)
    except Exception:
        return None
    found = {}

    def check():
        try:
            found['status'] = lib.check()
        except Exception:
            pass

    worker = threading.Thread(target=check, daemon=True)
    worker.start()
    worker.join(budget)
    status = found.get('status')
    if worker.is_alive() or status is None or status.state != sync.BEHIND:
        return None
    try:
        return lib.pull(clean_only=True, photos=False)['version']
    except Exception:
        return None


def _capture(fn):
    try:
        return fn(), None
    except Exception as exc:     # handed to the UI as the exception
        return None, exc


class SharedLibraryService(QObject):
    statusChanged = Signal(object)    # sync.Status | None
    busyChanged = Signal(bool)
    editingLost = Signal(object)      # editor.json's record when someone else took over
    progress = Signal(int, int, str)  # done, total (0: unknown), what; from the worker thread
    photosArrived = Signal(int)

    def __init__(self, parent=None, data_dir=None, remote_factory=None, auth_factory=None):
        super().__init__(parent)
        self.data_dir = data_dir or config.user_data_dir()
        self.state_file = cf.state_path(self.data_dir)
        self._remote_factory = remote_factory or (
            lambda auth, conn: GraphRemote(GraphClient(auth.token), conn.drive_id, conn.root))
        self._auth_factory = auth_factory or (lambda conn, extra: _make_auth(conn, extra, self.data_dir))
        self.state = cf.load_state(self.state_file)
        self.status = None
        self.busy = False
        self.auth = None
        self.lib = None
        self._timer = None
        self.photos_pending = True     # once a session, and after each pull: fetch what's missing
        self._build()

    # --- setup -----------------------------------------------------------

    def _build(self):
        if self.state is None:
            self.auth = self.lib = None
            return
        conn = self.state.connection
        self.auth = self._auth_factory(conn, self.state.extra)
        self.lib = sync.SharedLibrary(self._remote_factory(self.auth, conn), self.state, self.state_file,
                                      self._user())

    def _user(self):
        try:
            return self.auth.user() or {'name': '', 'upn': ''}
        except Exception:
            return {'name': '', 'upn': ''}

    def _remember_user(self, user):
        self.state.extra['account'] = user.get('upn') or ''
        self.state.extra['account_name'] = user.get('name') or ''
        # Windows sign-in can refuse what the browser accepts; once it
        # has, keep using the browser here.
        if getattr(self.auth, 'broker', True) is False:
            self.state.extra['broker'] = False
        cf.save_state(self.state, self.state_file)
        self.lib.user = {'name': user.get('name') or user.get('upn') or '', 'upn': user.get('upn') or ''}

    @property
    def connected(self):
        return self.state is not None

    @property
    def connection(self):
        return self.state.connection if self.state else None

    @property
    def editing(self):
        return bool(self.state and self.state.editing)

    def account(self):
        '''{'name', 'upn'} of the signed-in account, or None.'''
        if not self.connected:
            return None
        user = self._user()
        return user if user.get('upn') else None

    # --- running ---------------------------------------------------------

    def _run(self, fn, done=None, refresh=True):
        '''Run fn() on a worker unless something is already running
        (returns False then). done(result, error) runs on the UI thread;
        afterwards the status is checked again unless `refresh` is off.'''
        if self.busy:
            return False
        self._set_busy(True)

        def finish(pair):
            result, error = pair
            self._set_busy(False)
            if done:
                done(result, error)
            if refresh and self.connected:
                self.check()

        run_async(lambda: _capture(fn), finish)
        return True

    def _progress(self, done, total, text):
        self.progress.emit(done, total, text)    # queued to the UI thread's receivers

    def _after_check(self, status):
        '''Photos still to fetch, and online: fetch them now.'''
        if self.photos_pending and status is not None and status.state not in (
                sync.OFFLINE, sync.SIGNED_OUT, sync.NO_ACCESS, sync.EMPTY):
            QTimer.singleShot(0, self.fetch_photos)

    def fetch_photos(self, done=None):
        '''Download published photos missing here, in the background.'''
        if not self.connected or self.busy:
            return False

        def fetched(n, error):
            if error is None:
                self.photos_pending = False
                if n:
                    self.photosArrived.emit(n)
            if done:
                done(n, error)

        return self._run(lambda: self.lib.download_photos(self._progress), fetched, refresh=False)

    def _set_busy(self, busy):
        self.busy = busy
        self.busyChanged.emit(busy)

    # --- background ------------------------------------------------------

    def start_background(self, interval_ms=POLL_MS, first_ms=FIRST_POLL_MS):
        '''Poll now-ish and then every `interval_ms`.'''
        if self._timer is None:
            self._timer = QTimer(self)
            self._timer.timeout.connect(self.poll)
        self._timer.start(interval_ms)
        QTimer.singleShot(first_ms, self.poll)

    def poll(self):
        '''One background round: keep the editing claim fresh, then
        check. Skipped while anything else is running.'''
        if not self.connected or self.busy or self.account() is None:
            return False
        lib = self.lib

        def round_():
            lost = None
            if lib.state.editing:
                try:
                    lost = lib.heartbeat()
                except Exception:
                    lost = None      # offline or signed out: check() says which
            return lib.check(), lost

        def done(pair, error):
            if error is not None or pair is None:
                return
            status, lost = pair
            self.status = status
            self.statusChanged.emit(status)
            if lost is not None:
                self.editingLost.emit(lost)
            self._after_check(status)

        return self._run(round_, done, refresh=False)

    def check(self, done=None):
        if not self.connected:
            self.status = None
            self.statusChanged.emit(None)
            return False

        def checked(status, error):
            if error is None:
                self.status = status
                self.statusChanged.emit(status)
            if done:
                done(status, error)
            if error is None:
                self._after_check(status)

        return self._run(self.lib.check, checked, refresh=False)

    # --- connection and sign-in ------------------------------------------

    def connect_file(self, path, hwnd, done):
        '''Use the library in connection file `path`, then sign in.
        Raises ConnectionFileError at once for a bad file; returns
        False (and changes nothing) while another call is running.'''
        if self.busy:
            return False
        conn = cf.read_connection(path)
        old = self.state
        same = old is not None and (old.connection.drive_id, old.connection.root) == (conn.drive_id, conn.root)
        self.state = cf.SyncState(connection=conn) if not same else old
        if same:
            self.state.connection = conn
        cf.save_state(self.state, self.state_file)
        self._build()
        return self.sign_in(hwnd, done)

    def disconnect(self):
        if self.busy:
            return False
        try:
            os.remove(self.state_file)
        except OSError:
            pass
        self.state = None
        self._build()
        self.check()
        return True

    def sign_in(self, hwnd, done=None):
        def signed_in(user, error):
            if error is None:
                self._remember_user(user)
            if done:
                done(user, error)

        return self._run(lambda: self.auth.sign_in(hwnd), signed_in)

    def sign_out(self):
        if self.busy:
            return False
        if self.auth:
            self.auth.sign_out()
            self.state.extra.pop('account', None)
            self.state.extra.pop('account_name', None)
            cf.save_state(self.state, self.state_file)
            self.lib.user = {'name': '', 'upn': ''}
        self.check()
        return True

    def write_connection_file(self, path):
        cf.write_connection(self.state.connection, path)

    # --- library ---------------------------------------------------------

    def prepare_publish(self, done):
        '''done((status, changes), error): what a publish would send.'''
        return self._run(lambda: (self.lib.check(), self.lib.changes()), done, refresh=False)

    def publish(self, done):
        return self._run(lambda: self.lib.publish(self._progress), done)

    def _replacing(self, fn):
        '''A call that replaces the library: its photos follow after.'''
        def run():
            result = fn()
            self.photos_pending = True
            return result
        return run

    def pull(self, done, clean_only=False):
        return self._run(self._replacing(
            lambda: self.lib.pull(self._progress, clean_only=clean_only, photos=False)), done)

    def plan_merge(self, done):
        '''done(MergePlan, error): what a merge would do.'''
        return self._run(lambda: self.lib.plan_merge(self._progress), done, refresh=False)

    def merge(self, plan, use_mine, done):
        '''done((MergeReport, my snapshot), error).'''
        return self._run(self._replacing(
            lambda: self.lib.merge(plan, use_mine, self._progress, photos=False)), done)

    def start_editing(self, done, takeover=False):
        return self._run(lambda: self.lib.start_editing(takeover=takeover), done)

    def stop_editing(self, done=None):
        return self._run(self.lib.stop_editing, done)
