'''Configure › Shared library: connect to the SharePoint library, sign
in, start or stop editing, and refresh or publish by hand.

Refresh and Publish need the main window (open tabs close first, and
the views reload after), so they're signals; everything else happens
here through gui.services.shared_library.
'''
import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QVBoxLayout, QWidget,
)

from utilities import sync
from utilities.cloud import connection as cf
from utilities.cloud.remote import Forbidden
from gui.widgets import config_kit as kit

STATUS_TEXT = {
    sync.UP_TO_DATE: 'Up to date',
    sync.BEHIND: 'Newer version available',
    sync.DIRTY: 'Unpublished changes',
    sync.DIVERGED: 'Local changes · newer version available',
    sync.EMPTY: 'Nothing published yet',
    sync.OFFLINE: 'Offline',
    sync.SIGNED_OUT: 'Signed out',
    sync.NO_ACCESS: 'No access to this library',
}


def when(iso):
    '''"Dec 10, 3:30 PM" in local time, from a UTC ISO stamp.'''
    try:
        dt = datetime.datetime.strptime(iso, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return ''
    local = dt.astimezone()
    return f'{local:%b} {local.day}, {local:%I:%M %p}'.replace(' 0', ' ')


def status_text(status, editing):
    if status is None:
        return 'Checking…'
    if status.state == sync.DIRTY and not editing:
        return 'Local changes (not published)'
    return STATUS_TEXT.get(status.state, status.state)


class SharedLibraryPage(QWidget):
    pullRequested = Signal()
    publishRequested = Signal()

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 20, 28, 28)
        layout.setSpacing(12)
        layout.addWidget(kit.heading('Shared library'))

        # Not connected
        self.connect_card, cl = kit.card()
        self.connect_card.setMaximumWidth(720)
        cl.addWidget(kit.note('Share this library through SharePoint. Open the connection file you were given.'))
        self.open_btn = kit.button('Open connection file…', primary=True)
        self.open_btn.clicked.connect(self._on_open_file)
        cl.addLayout(self._row(self.open_btn))
        layout.addWidget(self.connect_card)

        # Connected
        self.card, cl = kit.card()
        self.card.setMaximumWidth(720)
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        self.values = {}
        for row, (key, label) in enumerate((('library', 'Library'), ('account', 'Account'),
                                            ('status', 'Status'), ('published', 'Published'),
                                            ('editing', 'Editing'))):
            grid.addWidget(kit.eyebrow(label), row, 0, Qt.AlignTop)
            value = QLabel('')
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setStyleSheet(f'color: {kit.KALE};')
            grid.addWidget(value, row, 1)
            self.values[key] = value
        grid.setColumnStretch(1, 1)
        cl.addLayout(grid)

        self.refresh_btn = kit.button('Refresh')
        self.refresh_btn.clicked.connect(self.pullRequested)
        self.publish_btn = kit.button('Publish…', primary=True)
        self.publish_btn.clicked.connect(self.publishRequested)
        self.edit_btn = kit.button('Start editing')
        self.edit_btn.clicked.connect(self._on_toggle_editing)
        cl.addLayout(self._row(self.refresh_btn, self.publish_btn, self.edit_btn))

        self.sign_btn = kit.button('Sign in')
        self.sign_btn.clicked.connect(self._on_sign)
        self.share_btn = kit.button('Create connection file…')
        self.share_btn.clicked.connect(self._on_create_file)
        self.check_btn = kit.button('Check now')
        self.check_btn.clicked.connect(lambda: self.service.check())
        self.change_btn = kit.button('Open connection file…')
        self.change_btn.clicked.connect(self._on_open_file)
        self.disconnect_btn = kit.button('Disconnect', danger=True)
        self.disconnect_btn.clicked.connect(self._on_disconnect)
        cl.addLayout(self._row(self.sign_btn, self.check_btn, self.share_btn, self.change_btn,
                               self.disconnect_btn))
        self.message = kit.note('')
        cl.addWidget(self.message)
        layout.addWidget(self.card)
        layout.addStretch()

        service.statusChanged.connect(lambda _s: self.render())
        service.busyChanged.connect(lambda _b: self.render())
        self.render()

    @staticmethod
    def _row(*widgets):
        row = QHBoxLayout()
        row.setSpacing(8)
        for w in widgets:
            row.addWidget(w)
        row.addStretch()
        return row

    def _hwnd(self):
        return int(self.window().winId())

    def _say(self, text, color=kit.MUTED):
        self.message.setText(text)
        self.message.setStyleSheet(f'color: {color}; font-size: 12px;')

    # --- view ------------------------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        if self.service.connected and not self.service.busy:
            self.service.check()

    def render(self):
        svc = self.service
        self.connect_card.setVisible(not svc.connected)
        self.card.setVisible(svc.connected)
        if not svc.connected:
            return
        status, editing, busy = svc.status, svc.editing, svc.busy
        account = svc.account()
        signed_in = account is not None and not (status and status.state == sync.SIGNED_OUT)
        conn = svc.connection
        v = self.values
        v['library'].setText(conn.display_name)
        v['account'].setText(f'{account["name"]} ({account["upn"]})' if account else 'Not signed in')
        v['status'].setText('Working…' if busy else status_text(status, editing))
        pub = status.published if status else None
        if pub:
            summary = f' · {pub["summary"]}' if pub.get('summary') else ''
            v['published'].setText(f'{when(pub.get("published_at"))} by {pub.get("published_by")}{summary}')
        else:
            v['published'].setText('—')
        if editing:
            v['editing'].setText('You')
        elif status and status.editor:
            fresh = svc.lib.is_fresh(status.editor)
            seen = when(status.editor.get('last_seen'))
            v['editing'].setText(f'{status.editor.get("name")}' + ('' if fresh else f' (last active {seen})'))
        else:
            v['editing'].setText('No one')

        online = signed_in and status is not None and status.state not in (sync.OFFLINE, sync.NO_ACCESS)
        self.refresh_btn.setEnabled(online and not busy and bool(pub))
        self.publish_btn.setVisible(editing)
        self.publish_btn.setEnabled(online and not busy)
        self.edit_btn.setText('Stop editing' if editing else 'Start editing')
        self.edit_btn.setEnabled(not busy and (editing or online))
        self.sign_btn.setText('Sign out' if account else 'Sign in')
        self.sign_btn.setEnabled(not busy)
        self.check_btn.setEnabled(not busy and signed_in)
        self.share_btn.setVisible(editing)
        for b in (self.change_btn, self.disconnect_btn):
            b.setEnabled(not busy)
        if status and status.error and status.state in (sync.OFFLINE, sync.NO_ACCESS):
            self._say(status.error, kit.WARN)

    # --- actions ---------------------------------------------------------

    def _on_open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, 'Open Connection File', '', f'RecipeWizard connection (*{cf.EXTENSION})')
        if path:
            self.open_path(path)

    def open_path(self, path):
        '''Connect with connection file `path` (also from a double-click).'''
        if self.service.connected and not self.service.busy:
            try:
                conn = cf.read_connection(path)
            except cf.ConnectionFileError:
                conn = None              # connect_file below says what's wrong
            if conn == self.service.connection and self.service.account():
                self._say('Already connected to this library.')
                return
            if conn is not None and conn != self.service.connection and not self.service.editing:
                if QMessageBox.question(
                        self, 'Shared library',
                        f'Switch from {self.service.connection.display_name} to {conn.display_name}?',
                        QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                    return
        if self.service.editing:
            QMessageBox.information(self, 'Shared library', 'Stop editing first.')
            return
        try:
            started = self.service.connect_file(path, self._hwnd(), self._signed_in)
        except cf.ConnectionFileError as exc:
            QMessageBox.warning(self, 'Shared library', str(exc))
            return
        if started is False:
            self._say('Busy. Try again in a moment.', kit.WARN)
            return
        self._say('Signing in…')
        self.render()

    def _signed_in(self, _user, error):
        self._say(str(error) if error else '', kit.WARN if error else kit.MUTED)
        self.render()

    def _on_sign(self):
        if self.service.account():
            if self.service.editing:
                QMessageBox.information(self, 'Shared library', 'Stop editing first.')
                return
            self.service.sign_out()
            self.render()
        else:
            self._say('Signing in…')
            self.service.sign_in(self._hwnd(), self._signed_in)

    def _on_toggle_editing(self):
        if self.service.editing:
            self.service.stop_editing(lambda _r, e: self._say(str(e) if e else ''))
        else:
            self._start_editing(False)

    def _start_editing(self, takeover):
        def done(_result, error):
            if error is None:
                self._say('')
            elif isinstance(error, sync.EditorTaken):
                holder = error.holder
                ask = QMessageBox.question(
                    self, 'Start Editing',
                    f'{holder.get("name")} is editing (last active {when(holder.get("last_seen"))}). '
                    'Take over?',
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
                if ask == QMessageBox.Yes:
                    self._start_editing(True)
            elif isinstance(error, Forbidden):
                self._say('You have view-only access to this library.', kit.WARN)
            else:
                self._say(str(error), kit.WARN)

        self.service.start_editing(done, takeover=takeover)

    def _on_create_file(self):
        name = cf.default_filename(self.service.connection)
        path, _ = QFileDialog.getSaveFileName(
            self, 'Create Connection File', name, f'RecipeWizard connection (*{cf.EXTENSION})')
        if not path:
            return
        if not path.lower().endswith(cf.EXTENSION):
            path += cf.EXTENSION
        self.service.write_connection_file(path)
        self._say(f'Saved {path}')

    def _on_disconnect(self):
        if self.service.editing:
            QMessageBox.information(self, 'Shared library', 'Stop editing first.')
            return
        if QMessageBox.question(
                self, 'Disconnect', 'Stop using the shared library on this computer? Your library stays as it is.',
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            self.service.disconnect()
            self._say('')
            self.render()
