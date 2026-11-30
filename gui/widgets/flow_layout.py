'''Wrapping layout — items flow left to right and wrap to the next line
when the parent's width runs out. Qt doesn't ship one; this is the
canonical port of the Qt example. Used by the Recipes filter pane's
allergen chips and the Edit ingredient dialog's category pills.'''
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QLayout


class FlowLayout(QLayout):
    '''Wrapping layout — Qt doesn't ship a FlowLayout, so this is the
    canonical port of the Qt example. Items flow left-to-right and wrap
    to the next line when the parent's width is exceeded. The parent
    widget must opt into heightForWidth sizing (see
    `freefrom_container` setup above) so the layout can grow vertically
    as rows are added.'''

    def __init__(self, parent=None, spacing=6, center=False):
        super().__init__(parent)
        self._spacing = spacing
        self._center = center     # center items of different heights on their line
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations()

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        effective = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0
        line = []

        def place():
            for it, pos, size in line:
                dy = (line_height - size.height()) // 2 if self._center else 0
                it.setGeometry(QRect(QPoint(pos, y + dy), size))

        for item in self._items:
            if item.widget() is not None and item.widget().isHidden():
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > effective.right() and line_height > 0:
                if not test_only:
                    place()
                line = []
                x = effective.x()
                y += line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0
            line.append((item, x, hint))
            x = next_x
            line_height = max(line_height, hint.height())
        if not test_only:
            place()
        return y + line_height - rect.y() + m.bottom()
