'''RecipeWizard's custom status bar.

Replaces Qt's default status bar with a fixed-content strip at the
bottom of the main window: library counts, latest supplier-price
date, last backup, and an update link on the right when one is out.

Each section is a QLabel so the main window can bump its text without
rebuilding anything. refresh() recomputes all three from the DB.

Shared library activity sits left of its chip: set_activity() shows a
small progress bar (busy when there's no count) with what's happening;
flash_shared() shows a result on the chip for a few seconds before the
latest status comes back.
'''

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar, QSizePolicy

import db
from utilities.backup import list_backups


class RecipeWizardStatusBar(QFrame):
    '''Thin band pinned at the bottom of the main window. Content is
    read-only except the update link, which emits updateClicked.'''

    updateClicked = Signal()
    sharedClicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('RecipeWizardStatusBar')
        self.setStyleSheet('''
            QFrame#RecipeWizardStatusBar {
                background: #fffaf2;
                border-top: 1px solid #ebe1cd;
            }
            QFrame#RecipeWizardStatusBar QLabel {
                color: #55624c;
                font-size: 12px;
            }
            QFrame#RecipeWizardStatusBar QLabel[role="shared"] {
                color: #55624c;
                padding: 2px 10px;
                border: 1px solid #ebe1cd;
                border-radius: 4px;
            }
            QFrame#RecipeWizardStatusBar QLabel[role="done"] {
                color: #347200;
                padding: 2px 10px;
                border: 1px solid #b9d39f;
                border-radius: 4px;
                font-weight: 600;
            }
            QFrame#RecipeWizardStatusBar QProgressBar {
                border: 1px solid #ebe1cd;
                border-radius: 3px;
                background: #ffffff;
                max-height: 6px;
                min-height: 6px;
            }
            QFrame#RecipeWizardStatusBar QProgressBar::chunk {
                background: #347200;
                border-radius: 2px;
            }
            QFrame#RecipeWizardStatusBar QLabel[role="link"] {
                color: #ffffff;
                background: #347200;
                padding: 2px 10px;
                border-radius: 4px;
                font-weight: 600;
            }
        ''')
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

        self._counts_label = QLabel('')
        self._prices_label = QLabel('')
        self._backup_label = QLabel('')
        self._unsaved_label = QLabel('')
        self._unsaved_label.setStyleSheet('color: #8a4a00; font-weight: 600;')
        self._unsaved_label.hide()
        # Update chip: hidden until a check finds a newer release.
        self._update_label = QLabel('')
        self._update_label.setProperty('role', 'link')
        self._update_label.setCursor(Qt.PointingHandCursor)
        self._update_label.mousePressEvent = lambda _e: self.updateClicked.emit()
        self._update_label.hide()
        # Shared library chip: hidden unless connected.
        self._shared_label = QLabel('')
        self._shared_label.setCursor(Qt.PointingHandCursor)
        self._shared_label.mousePressEvent = lambda _e: self.sharedClicked.emit()
        self._shared_label.hide()
        # Shared library activity: hidden unless something is moving.
        self._activity_label = QLabel('')
        self._activity_label.hide()
        self._activity_bar = QProgressBar()
        self._activity_bar.setTextVisible(False)
        self._activity_bar.setFixedWidth(90)
        self._activity_bar.hide()
        self._shared_text = None            # latest set_shared, shown again after a flash
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.timeout.connect(self._end_flash)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 6, 16, 6)
        layout.setSpacing(18)
        layout.addWidget(self._counts_label)
        layout.addWidget(self._prices_label)
        layout.addWidget(self._backup_label)
        layout.addWidget(self._unsaved_label)
        layout.addStretch()
        layout.addWidget(self._activity_label)
        layout.addWidget(self._activity_bar)
        layout.addWidget(self._shared_label)
        layout.addWidget(self._update_label)

    def refresh(self):
        '''Rebuild all three left-side sections. Called by the main
        window after any model reset.'''
        try:
            ing_n = db.query('SELECT COUNT(*) AS n FROM Ingredients', one=True)['n']
            rec_n = db.query('SELECT COUNT(*) AS n FROM Recipes', one=True)['n']
        except Exception:
            ing_n = rec_n = 0
        self._counts_label.setText(f'{rec_n} recipes · {ing_n} ingredients')

        prices_as_of = _latest_price_date()
        if prices_as_of:
            # Green dot (●) when the data looks fresh (<30 days old) and
            # amber otherwise. For now treat anything we have as fresh
            # — a staleness threshold can come later.
            dot = '●'
            self._prices_label.setText(
                f'<span style="color: #3E7D3A">{dot}</span> '
                f'Supplier prices as of {prices_as_of}'
            )
            self._prices_label.setTextFormat(Qt.RichText)
        else:
            self._prices_label.setText('No supplier prices yet')

        last_backup = _last_backup_label()
        self._backup_label.setText(last_backup)

    def set_unsaved_count(self, n):
        '''Unsaved edits in the current recipe tab; zero hides it.'''
        if n:
            self._unsaved_label.setText(
                f"Unsaved changes · {n} edit{'s' if n != 1 else ''}"
            )
        self._unsaved_label.setVisible(bool(n))

    def set_update(self, release):
        '''Show the "Update available" chip for a utilities.updates.Release;
        None hides it.'''
        if release is not None:
            self._update_label.setText(f'Update available · {release.tag}')
        self._update_label.setVisible(release is not None)

    def set_shared(self, text, attention=False):
        '''The shared library chip; None hides it. `attention` styles it
        like the update chip, for something to act on.'''
        self._shared_text = (text, attention)
        if self._flash_timer.isActive() and text is not None:
            return                          # shown when the flash ends
        self._show_shared(text, 'link' if attention else 'shared')

    def _show_shared(self, text, role):
        if text is None:
            self._shared_label.hide()
            return
        self._shared_label.setText(text)
        self._shared_label.setProperty('role', role)
        self._shared_label.style().unpolish(self._shared_label)
        self._shared_label.style().polish(self._shared_label)
        self._shared_label.show()

    def flash_shared(self, text, ms=3000):
        '''Show a result (say "Shared · Updated ✓") for `ms`, then the
        latest status again.'''
        self._show_shared(text, 'done')
        self._flash_timer.start(ms)

    def _end_flash(self):
        if self._shared_text is not None:
            text, attention = self._shared_text
            self._show_shared(text, 'link' if attention else 'shared')

    def set_activity(self, text, done=0, total=0):
        '''Shared library work in progress: `text` with a bar, counted
        when `total`, else busy. None hides it.'''
        if text is None:
            self._activity_label.hide()
            self._activity_bar.hide()
            return
        if total:
            self._activity_bar.setRange(0, total)
            self._activity_bar.setValue(done)
            text = f'{text} {done} of {total}'
        else:
            self._activity_bar.setRange(0, 0)       # busy
        self._activity_label.setText(text)
        self._activity_label.show()
        self._activity_bar.show()


def _latest_price_date():
    '''Return a human-readable date string ("Oct 14") for the most
    recent ingredient_prices.effective_date, or None when there are
    no prices stored.'''
    try:
        row = db.query(
            'SELECT MAX(effective_date) AS d FROM ingredient_prices',
            one=True,
        )
    except Exception:
        return None
    d = (row or {}).get('d')
    if not d:
        return None
    # effective_date is a sqlite DATE: 'YYYY-MM-DD'. Format compactly.
    from datetime import datetime
    try:
        return datetime.strptime(d, '%Y-%m-%d').strftime('%b %d')
    except ValueError:
        return str(d)


def _last_backup_label():
    '''Pull the most recent backup file timestamp from the user's data
    directory (utilities.backup.list_backups). If none, say so plainly rather than hiding the row.'''
    backups = list_backups()
    newest_mtime = backups[0][1] if backups else 0
    if newest_mtime == 0:
        return 'No backup yet'
    from datetime import datetime, date
    when = datetime.fromtimestamp(newest_mtime)
    if when.date() == date.today():
        return f'Last backup today, {when.strftime("%I:%M %p").lstrip("0")}'
    return f'Last backup {when.strftime("%b %d, %I:%M %p").replace(" 0", " ")}'
