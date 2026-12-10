'''Open .rwshare connection files with RecipeWizard: a per-user file
type under HKCU\\Software\\Classes (no admin), registered by the
installed exe on each launch so it follows the exe if it moves.'''
import sys

EXTENSION = '.rwshare'
PROG_ID = 'RecipeWizard.Connection'
DESCRIPTION = 'RecipeWizard shared library connection'


def wanted(exe):
    '''{subkey: default value} under Software\\Classes.'''
    return {
        EXTENSION: PROG_ID,
        PROG_ID: DESCRIPTION,
        rf'{PROG_ID}\DefaultIcon': f'"{exe}",0',
        rf'{PROG_ID}\shell\open\command': f'"{exe}" "%1"',
    }


def register(exe, winreg=None, notify=None):
    '''Write whatever isn't already right. Returns True if anything
    changed (Explorer is told, so icons refresh).'''
    if winreg is None:
        if sys.platform != 'win32':
            return False
        import winreg
    changed = False
    for sub, value in wanted(exe).items():
        path = rf'Software\Classes\{sub}'
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                current, _ = winreg.QueryValueEx(key, '')
        except OSError:
            current = None
        if current != value:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, value)
            changed = True
    if changed:
        (notify or _notify_shell)()
    return changed


def _notify_shell():
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)   # SHCNE_ASSOCCHANGED
    except Exception:
        pass


def connection_arg(argv):
    '''The .rwshare path among the command-line arguments, or None.'''
    for arg in argv[1:]:
        if arg.lower().endswith(EXTENSION):
            return arg
    return None
