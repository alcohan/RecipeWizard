'''.rwshare file type registration (against a stand-in registry) and
handing a file to the running window.'''
import os
import uuid

import pytest

from utilities import file_association as fa


class FakeKey:
    def __init__(self, store, path):
        self.store, self.path = store, path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = 'HKCU'
    REG_SZ = 1

    def __init__(self):
        self.store = {}

    def OpenKey(self, root, path):
        if path not in self.store:
            raise OSError('missing')
        return FakeKey(self.store, path)

    def QueryValueEx(self, key, name):
        if self.store[key.path] is None:
            raise OSError('no value')
        return self.store[key.path], self.REG_SZ

    def CreateKey(self, root, path):
        self.store.setdefault(path, None)
        return FakeKey(self.store, path)

    def SetValueEx(self, key, name, _reserved, _type, value):
        self.store[key.path] = value


def test_register_writes_once_and_follows_the_exe():
    reg, told = FakeWinreg(), []
    assert fa.register(r'C:\Apps\RecipeWizard.exe', winreg=reg, notify=lambda: told.append(1))
    assert reg.store[r'Software\Classes\.rwshare'] == fa.PROG_ID
    assert reg.store[rf'Software\Classes\{fa.PROG_ID}\shell\open\command'] == \
        r'"C:\Apps\RecipeWizard.exe" "%1"'
    assert not fa.register(r'C:\Apps\RecipeWizard.exe', winreg=reg, notify=lambda: told.append(1))
    assert told == [1]
    assert fa.register(r'D:\RecipeWizard.exe', winreg=reg, notify=lambda: told.append(1))
    assert reg.store[rf'Software\Classes\{fa.PROG_ID}\DefaultIcon'] == r'"D:\RecipeWizard.exe",0'


def test_connection_arg():
    assert fa.connection_arg(['app.exe', r'C:\x\Lib.RWSHARE']) == r'C:\x\Lib.RWSHARE'
    assert fa.connection_arg(['app.exe']) is None
    assert fa.connection_arg(['app.exe', 'other.txt']) is None


@pytest.fixture
def qapp():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_a_later_launch_hands_over_the_file(qapp):
    import subprocess
    import sys
    import time
    from gui.services import single_instance
    name = f'RecipeWizardTest-{uuid.uuid4().hex}'
    assert not single_instance.send('nobody', name=name, timeout_ms=200)
    listener = single_instance.Listener(name=name)
    assert listener.listen()
    got = []
    listener.received.connect(got.append)
    # The later launch is its own process, as in real use.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ('import sys; sys.path.insert(0, sys.argv[1]); '
            'from gui.services import single_instance as s; '
            'sys.exit(0 if s.send(sys.argv[2], name=sys.argv[3]) else 1)')
    paths = [r'C:\x\Lib.rwshare', r'C:\y\Other.rwshare']
    try:
        for n, path in enumerate(paths, 1):        # every later launch, not just the first
            proc = subprocess.Popen([sys.executable, '-c', code, root, path, name])
            end = time.time() + 15
            while time.time() < end and (proc.poll() is None or len(got) < n):
                qapp.processEvents()
                time.sleep(0.01)
            assert proc.wait(5) == 0
        assert got == paths
    finally:
        listener.server.close()
        listener.deleteLater()
        qapp.processEvents()
