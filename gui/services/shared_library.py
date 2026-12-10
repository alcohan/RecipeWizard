'''The shared library for the running window, on top of utilities.sync.

Holds the connection (sync.json), the sign-in and the SharedLibrary, and
runs every network call on the worker pool, one at a time. Results come
back as `done(result, error)` on the UI thread, with the exception
itself so callers can tell Behind from EditorTaken from Offline.

`statusChanged` carries the latest sync.Status (None when not
connected); `busyChanged` is true while a call is in flight.
'''
import os

from PySide6.QtCore import QObject, Signal

import config
from gui.workers import run_async
from utilities import sync
from utilities.cloud import connection as cf
from utilities.cloud.auth import Auth
from utilities.cloud.graph import GraphClient, GraphRemote

CACHE_FILE = 'msal_cache.bin'


def _capture(fn):
    try:
        return fn(), None
    except Exception as exc:     # handed to the UI as the exception
        return None, exc


class SharedLibraryService(QObject):
    statusChanged = Signal(object)    # sync.Status | None
    busyChanged = Signal(bool)

    def __init__(self, parent=None, data_dir=None, remote_factory=None, auth_factory=None):
        super().__init__(parent)
        self.data_dir = data_dir or config.user_data_dir()
        self.state_file = cf.state_path(self.data_dir)
        self._remote_factory = remote_factory or (
            lambda auth, conn: GraphRemote(GraphClient(auth.token), conn.drive_id, conn.root))
        self._auth_factory = auth_factory or (
            lambda conn, extra: Auth(conn, os.path.join(self.data_dir, CACHE_FILE),
                                     username=extra.get('account'), display_name=extra.get('account_name'),
                                     broker=extra.get('broker', True)))
        self.state = cf.load_state(self.state_file)
        self.status = None
        self.busy = False
        self.auth = None
        self.lib = None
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

    def _set_busy(self, busy):
        self.busy = busy
        self.busyChanged.emit(busy)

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

    def publish(self, done, force=False):
        return self._run(lambda: self.lib.publish(force=force), done)

    def pull(self, done):
        return self._run(self.lib.pull, done)

    def start_editing(self, done, takeover=False):
        return self._run(lambda: self.lib.start_editing(takeover=takeover), done)

    def stop_editing(self, done=None):
        return self._run(self.lib.stop_editing, done)
