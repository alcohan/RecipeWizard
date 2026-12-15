'''A recipe's Print view: live previews of its printed pages, the
Nutrition Sheet, the Recipe Spec and Flash Cards, each with Print and
Export PDF.

Settings kept with the recipe (as undoable edits; the editor pushes
them) are the Nutrition Sheet's: the main Nutrition Facts title, and
which components get a panel of their own.
'''
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

import db
from gui.printing import card_page, recipe_page, spec_page
from gui.printing.print_dialog import CARDS, NUTRITION, SPEC, TITLES
from gui.services import print_branding
from gui.widgets.text_fit import literal
from utilities import recipe_print

# kind: (render_images, sheet width in inches)
_PAGES = {NUTRITION: (recipe_page.render_images, 8.5), SPEC: (spec_page.render_images, 11.0),
          CARDS: (card_page.render_images, 8.5)}

_KALE = '#082c00'
_ROMAINE = '#347200'
_ROMAINE_HOVER = '#285900'
_MUTED = '#55624c'
_BORDER = '#ebe1cd'
_FIELD_BORDER = '#7d8771'

_CONTROLS_W = 280
_PAGE_MAX_W = 720

_BUTTON = f'''
    QPushButton {{ height: 32px; padding: 0 12px; border: 1px solid {_FIELD_BORDER};
        border-radius: 8px; background: #ffffff; color: {_KALE}; }}
    QPushButton:hover {{ background: #f3ece0; }}
'''
_PRIMARY = f'''
    QPushButton {{ height: 32px; padding: 0 16px; border: 0; border-radius: 8px;
        background: {_ROMAINE}; color: #ffffff; font-weight: 600; }}
    QPushButton:hover {{ background: {_ROMAINE_HOVER}; }}
'''


def _eyebrow(text):
    lbl = QLabel(text.upper())
    lbl.setStyleSheet(f'color: {_MUTED}; font-size: 11px; font-weight: 600; letter-spacing: 1px;')
    return lbl


def _note(text):
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setStyleSheet(f'color: {_MUTED}; font-size: 12px;')
    return lbl


class RecipePrintView(QWidget):
    titleEdited = Signal(object, object)          # before, after (None: automatic)
    cardToggled = Signal(object, object, object)  # key, before, after (None: default)

    def __init__(self, recipe_id, parent=None):
        super().__init__(parent)
        self.recipe_id = recipe_id
        self._data = None
        self._card_boxes = []

        card = QFrame()
        card.setObjectName('PrintControls')
        card.setFixedWidth(_CONTROLS_W)
        card.setStyleSheet(f'QFrame#PrintControls {{ background: #ffffff; border: 1px solid {_BORDER};'
                           ' border-radius: 8px; }')
        controls = QVBoxLayout(card)
        controls.setContentsMargins(16, 14, 16, 16)
        controls.setSpacing(8)

        controls.addWidget(_eyebrow('Nutrition title'))
        self.title_edit = QLineEdit()
        self.title_edit.setClearButtonEnabled(True)
        self.title_edit.editingFinished.connect(self._on_title_edited)
        controls.addWidget(self.title_edit)
        self.title_note = _note('')
        controls.addWidget(self.title_note)

        controls.addSpacing(8)
        controls.addWidget(_eyebrow('Nutrition cards'))
        controls.addWidget(_note('Components with their own panel'))
        self.cards_box = QVBoxLayout()
        self.cards_box.setSpacing(4)
        controls.addLayout(self.cards_box)

        left = QVBoxLayout()
        left.addWidget(card)
        left.addStretch()

        # One section per printed page: heading, buttons, its pages.
        preview = QVBoxLayout()
        preview.setSpacing(8)
        self.sections = {}
        self.print_btns, self.pdf_btns = {}, {}
        for i, kind in enumerate(_PAGES):
            if i:
                preview.addSpacing(16)
            heading = QLabel(TITLES[kind])
            heading.setStyleSheet(f'color: {_KALE}; font-size: 15px; font-weight: 600;')
            count = _note('')
            print_btn = QPushButton('Print…')
            print_btn.setStyleSheet(_PRIMARY)
            print_btn.clicked.connect(lambda _c=False, k=kind: self._print(k))
            pdf_btn = QPushButton('Export PDF…')
            pdf_btn.setStyleSheet(_BUTTON)
            pdf_btn.clicked.connect(lambda _c=False, k=kind: self._export_pdf(k))
            head = QHBoxLayout()
            head.setSpacing(8)
            head.addWidget(heading)
            head.addWidget(count)
            head.addStretch()
            head.addWidget(print_btn)
            head.addWidget(pdf_btn)
            pages = QVBoxLayout()
            pages.setSpacing(16)
            preview.addLayout(head)
            preview.addLayout(pages)
            self.sections[kind] = (count, pages)
            self.print_btns[kind], self.pdf_btns[kind] = print_btn, pdf_btn
        preview.addStretch()
        self._preview_host = QWidget()
        self._preview_host.setLayout(preview)
        self._preview_host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        preview.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(20)
        row.addLayout(left)
        row.addWidget(self._preview_host, stretch=1)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(120)
        self._render_timer.timeout.connect(self._render)
        self._last_width = None

    # --- data ----------------------------------------------------------

    def refresh(self):
        '''Re-read the recipe and redraw. Called when shown and after
        every edit or undo.'''
        self._data = db.recipe_print_data(self.recipe_id)
        if self._data is None:
            return
        d = self._data
        if not self.title_edit.hasFocus():
            self.title_edit.setText(d['title_override'] or '')
        automatic = recipe_print.nutrition_title(d['name'], bool(d['cards']))
        self.title_edit.setPlaceholderText(automatic or 'None')
        self.title_note.setText('Blank for automatic')
        self._rebuild_cards()
        self._render_later()

    def _rebuild_cards(self):
        for box in self._card_boxes:
            box.hide()
            box.deleteLater()
        self._card_boxes = []
        options = self._data['card_options']
        if not options:
            box = _note('No components yet')
            self.cards_box.addWidget(box)
            self._card_boxes.append(box)
            return
        for opt in options:
            box = QCheckBox(literal(f"{opt['name']}"))
            box.setToolTip(f"Per {opt['serving']}")
            box.setChecked(opt['shown'])
            box.toggled.connect(lambda on, o=opt: self._on_card_toggled(o, on))
            self.cards_box.addWidget(box)
            self._card_boxes.append(box)

    def _on_title_edited(self):
        if self._data is None:
            return
        before = self._data['title_override']
        after = self.title_edit.text().strip() or None
        if after != before:
            self.titleEdited.emit(before, after)

    def _on_card_toggled(self, opt, on):
        before = opt['shown'] if opt['shown'] != opt['default'] else None
        after = on if on != opt['default'] else None
        if after != before:
            self.cardToggled.emit(opt['key'], before, after)

    # --- preview -------------------------------------------------------

    def _render_later(self):
        self._render_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._data is not None and self._preview_width() != self._last_width:
            self._render_later()

    def _preview_width(self):
        return max(240, min(_PAGE_MAX_W, self._preview_host.width() - 4))

    def _render(self):
        if self._data is None or not self.isVisible():
            return
        width = self._preview_width()
        self._last_width = width
        branding = print_branding.current()
        for kind, (render, sheet_w) in _PAGES.items():
            count, box = self.sections[kind]
            images = render([self._data], branding, dpi=width * self.devicePixelRatioF() / sheet_w)
            self._show_pages(box, images)
            n = len(images)
            count.setText('1 page' if n == 1 else f'{n} pages')

    def _show_pages(self, box, images):
        ratio = self.devicePixelRatioF()
        while box.count():
            item = box.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        for img in images:
            pm = QPixmap.fromImage(img)
            pm.setDevicePixelRatio(ratio)
            page = QLabel()
            page.setPixmap(pm)
            # Height fixed, width free to shrink: a narrower window
            # re-renders rather than scrolling sideways.
            page.setFixedHeight(round(pm.height() / ratio) + 2)
            page.setMaximumWidth(round(pm.width() / ratio) + 2)
            page.setMinimumWidth(1)
            page.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            page.setStyleSheet(f'background: #ffffff; border: 1px solid {_BORDER};')
            box.addWidget(page, alignment=Qt.AlignLeft)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    # --- output --------------------------------------------------------

    def _print(self, kind):
        from gui.printing.print_dialog import print_recipes
        print_recipes(self, [self.recipe_id], kind)

    def _export_pdf(self, kind):
        from gui.printing.print_dialog import export_pdf
        export_pdf(self, [self.recipe_id], kind)
