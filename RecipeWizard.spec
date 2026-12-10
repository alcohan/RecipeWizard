# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs


block_cipher = None


a = Analysis(
    ['app.py'],
    pathex=[],
    # Shared-library sign-in: MSAL loads the Windows broker
    # (pymsalruntime, with its native DLL) lazily, so PyInstaller's
    # static analysis can't see it.
    binaries=collect_dynamic_libs('pymsalruntime'),
    datas=[
        # icon= below only sets the .exe file's icon; the app loads this
        # copy at runtime for its window, taskbar and dialog icons.
        ('icon.ico', '.'),
        ('sql/*', 'sql'),
        ('sql/setup/sampledata.sql', 'sql/setup'),
        ('sql/setup/tables.sql', 'sql/setup'),
        ('sql/setup/views.sql', 'sql/setup'),
    ] + collect_data_files('pymsalruntime'),
    # matplotlib.backends.backend_qtagg is loaded via the FigureCanvasQTAgg
    # import in price_history.py; PyInstaller's static analysis misses
    # backend modules, so list it explicitly.
    hiddenimports=['matplotlib.backends.backend_qtagg', 'pymsalruntime', 'msal_extensions'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='RecipeWizard',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=['msalruntime.dll'],     # Microsoft-signed sign-in broker: keep it as shipped
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='icon.ico',
)
