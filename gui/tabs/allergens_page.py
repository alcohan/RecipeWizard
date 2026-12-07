'''Configure › Allergens: the allergens ingredients are tagged with, and
the diet markers.

Allergens are printed (recipe sheets, Contains) and filtered on. Diet
markers (Honey, Gelatin…) are tagged on ingredients the same way but
only diet rules read them: a dressing with honey misses Vegan without
being called "Meat". Names are unique across both lists.

The order of each list is the order it appears everywhere (checkbox
grids, inspector, Free from); drag to reorder. Double-click or F2 to
rename. Each row says how many ingredients and recipes have it and
which diets exclude it. Deleting one clears it from ingredients and
diet rules, after asking. `changed` tells the main window to refresh.
'''
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QListWidget, QListWidgetItem, QMessageBox, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

import db
from gui.widgets import config_kit as kit


_USAGE = Qt.UserRole + 1

# kind -> (heading, note, noun for new rows and messages)
_KINDS = {
    'allergen': ('Allergens', 'Drag to reorder', 'allergen'),
    'marker': ('Diet markers', 'For diet rules only (Diets). Never printed as allergens.', 'diet marker'),
}


class _UsageDelegate(QStyledItemDelegate):
    '''Draws the usage line right-aligned on each row. (An item widget
    would block renaming: Qt treats it as an open editor.)'''

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        text = index.data(_USAGE)
        view = self.parent()
        if not text or (view.state() == view.State.EditingState and view.currentIndex() == index):
            return
        painter.save()
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(kit.MUTED))
        painter.drawText(option.rect.adjusted(0, 0, -22, 0), Qt.AlignRight | Qt.AlignVCenter, text)
        painter.restore()


class _KindList(QWidget):
    '''One list (allergens or diet markers) with its own + and Delete.'''
    changed = Signal()

    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        heading, note, self._noun = _KINDS[kind]
        self._rows = []
        self._all_names = {}    # id -> name across both kinds (names are unique)
        new_btn = kit.button(f'+ New {self._noun}')
        new_btn.clicked.connect(lambda: self.new_row())
        self.delete_btn = kit.button('Delete…', danger=True)
        self.delete_btn.clicked.connect(lambda: self.delete_current())
        head = QHBoxLayout()
        head.addWidget(kit.heading(heading))
        head.addStretch()
        head.addWidget(new_btn)

        self.list = QListWidget()
        self.list.setStyleSheet(kit.LIST_STYLE)
        self.list.setMaximumWidth(560)
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setItemDelegate(_UsageDelegate(self.list))
        self.list.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.list.itemChanged.connect(self._on_renamed)
        self.list.model().rowsMoved.connect(self._on_reordered)
        self.list.currentRowChanged.connect(lambda _r: self._sync_buttons())

        foot = QHBoxLayout()
        foot.addWidget(self.delete_btn)
        foot.addStretch()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addLayout(head)
        layout.addWidget(kit.note(note))
        layout.addWidget(self.list, stretch=1)
        layout.addLayout(foot)

    def refresh(self, select_id=None):
        current = self.current()
        select_id = select_id or (current['id'] if current else None)
        everything = db.get_allergen_usage()
        self._all_names = {r['id']: r['name'] for r in everything}
        self._rows = [r for r in everything if (r.get('kind') or 'allergen') == self.kind]
        excluded_by = {}
        for d in db.get_diets():
            for aid in d['allergen_ids']:
                excluded_by.setdefault(aid, []).append(d['name'])
        self.list.blockSignals(True)
        self.list.clear()
        for r in self._rows:
            item = QListWidgetItem(r['name'])
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            item.setData(Qt.UserRole, r['id'])
            bits = [f"{r['Ingredients']} ingredient{'s' if r['Ingredients'] != 1 else ''}"
                    + (f" · {r['Facility']} facility" if r.get('Facility') else ''),
                    f"{r['Recipes']} recipe{'s' if r['Recipes'] != 1 else ''}"]
            tip = ' · '.join(bits)
            if excluded_by.get(r['id']):
                tip += '\nExcluded from ' + ', '.join(excluded_by[r['id']])
            item.setToolTip(tip)
            item.setData(_USAGE, ' · '.join(bits))
            self.list.addItem(item)
        self.list.blockSignals(False)
        row = next((i for i, r in enumerate(self._rows) if r['id'] == select_id), 0 if self._rows else -1)
        self.list.setCurrentRow(row)
        self._sync_buttons()

    def current(self):
        row = self.list.currentRow()
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def _sync_buttons(self):
        self.delete_btn.setEnabled(self.current() is not None)

    def _taken(self, but=None):
        return {n.lower() for i, n in self._all_names.items() if i != but}

    def _on_renamed(self, item):
        aid = item.data(Qt.UserRole)
        row = next(r for r in self._rows if r['id'] == aid)
        name = item.text().strip()
        if not name or name.lower() in self._taken(but=aid):
            self.list.blockSignals(True)
            item.setText(row['name'])
            self.list.blockSignals(False)
            if name:
                QMessageBox.information(self, 'Name taken',
                                        f'There is already an allergen or diet marker called “{name}”.')
            return
        if name != row['name']:
            db.rename_allergen(aid, name)
            row['name'] = self._all_names[aid] = name
            self.changed.emit()

    def _on_reordered(self, *_args):
        ids = [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]
        db.reorder_allergens(ids)
        by_id = {r['id']: r for r in self._rows}
        self._rows = [by_id[i] for i in ids]
        self.changed.emit()

    def new_row(self, name=None):
        taken = self._taken()
        if name is None:
            base = f'New {self._noun}'
            name, n = base, 2
            while name.lower() in taken:
                name, n = f'{base} {n}', n + 1
        new_id = db.create_allergen(name, kind=self.kind)
        self.refresh(select_id=new_id)
        self.list.editItem(self.list.currentItem())
        self.changed.emit()
        return new_id

    def delete_current(self, confirm=True):
        r = self.current()
        if r is None:
            return
        used = []
        if r['Ingredients']:
            used.append(f"{r['Ingredients']} ingredient{'s' if r['Ingredients'] != 1 else ''}")
        diet_names = [d['name'] for d in db.get_diets() if r['id'] in d['allergen_ids']]
        if diet_names:
            used.append('the ' + ', '.join(diet_names) + ' diet rule' + ('s' if len(diet_names) > 1 else ''))
        msg = f'Delete “{r["name"]}”?'
        if used:
            msg += ' It will be removed from ' + ' and '.join(used) + '.'
        if confirm and QMessageBox.question(self, f'Delete {self._noun}', msg, QMessageBox.Yes | QMessageBox.No,
                                            QMessageBox.No) != QMessageBox.Yes:
            return
        db.delete_allergen(r['id'])
        self.refresh()
        self.changed.emit()


class AllergensPage(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.allergens = _KindList('allergen')
        self.markers = _KindList('marker')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 20, 28, 28)
        layout.setSpacing(28)
        layout.addWidget(self.allergens, stretch=3)
        layout.addWidget(self.markers, stretch=2)

        self._emit_timer = QTimer(self)
        self._emit_timer.setSingleShot(True)
        self._emit_timer.setInterval(300)
        self._emit_timer.timeout.connect(self.changed.emit)
        for section in (self.allergens, self.markers):
            section.changed.connect(self._on_section_changed)
        self.refresh()

    def _on_section_changed(self):
        # A rename in one list changes which names the other may take.
        other = self.markers if self.sender() is self.allergens else self.allergens
        other.refresh()
        self._emit_timer.start()

    def refresh(self, select_id=None):
        self.allergens.refresh(select_id)
        self.markers.refresh(select_id)

    # The allergens list, for callers and tests that drive the page.
    @property
    def list(self):
        return self.allergens.list

    def current(self):
        return self.allergens.current()

    def new_allergen(self, name=None):
        return self.allergens.new_row(name)

    def new_marker(self, name=None):
        return self.markers.new_row(name)

    def delete_current(self, confirm=True):
        self.allergens.delete_current(confirm)
