'''Hand a file to the RecipeWizard window that's already open, so
double-clicking a .rwshare doesn't start a second copy on the same
library. Only used when there's a file to hand over.'''
import getpass
import sys

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket


def server_name():
    try:
        user = getpass.getuser()
    except Exception:
        user = 'user'
    return f'RecipeWizard-{user}'


def send(path, name=None, timeout_ms=1000):
    '''True if a running RecipeWizard took `path`.'''
    sock = QLocalSocket()
    sock.connectToServer(name or server_name())
    if not sock.waitForConnected(timeout_ms):
        return False
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(-1)   # let it come to the front
        except Exception:
            pass
    sock.write(path.encode('utf-8'))
    ok = sock.waitForBytesWritten(timeout_ms)
    sock.disconnectFromServer()
    return ok


class Listener(QObject):
    '''Receives paths from later launches.'''
    received = Signal(str)

    def __init__(self, parent=None, name=None):
        super().__init__(parent)
        self.name = name or server_name()
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)    # this Windows user only
        self.server.newConnection.connect(self._on_connection)

    def listen(self):
        if self.server.listen(self.name):
            return True
        QLocalServer.removeServer(self.name)       # left over from a crash
        return self.server.listen(self.name)

    def _on_connection(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            sock.setParent(self)
            sock.chunks = []
            sock.readyRead.connect(lambda s=sock: s.chunks.append(bytes(s.readAll())))
            sock.disconnected.connect(lambda s=sock: self._finish(s))
            if sock.state() != QLocalSocket.ConnectedState:     # already gone
                self._finish(sock)

    def _finish(self, sock):
        if getattr(sock, 'finished', False):
            return
        sock.finished = True
        sock.chunks.append(bytes(sock.readAll()))
        sock.readyRead.disconnect()
        sock.disconnected.disconnect()
        sock.deleteLater()
        path = b''.join(sock.chunks).decode('utf-8', 'replace').strip()
        if path:
            self.received.emit(path)
