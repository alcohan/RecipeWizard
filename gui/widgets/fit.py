'''Helpers for side panels that drop or shrink parts to avoid scrolling,
and for windows that must fit the screen.'''
from PySide6.QtCore import QEvent, QObject, QRect, QTimer
from PySide6.QtGui import QGuiApplication

# Room left for the title bar and taskbar slack around a sized window.
_FRAME_W, _FRAME_H = 24, 56


def fit_to_screen(window, width, height):
    '''Resize `window` to width x height, shrunk to fit the available
    screen area (its parent's screen, else the primary). At 200%
    scaling a 1440p screen is only ~1280x690 logical pixels.'''
    ref = window.parentWidget() or window
    screen = ref.screen() or QGuiApplication.primaryScreen()
    area = None
    if screen is not None:
        area = screen.availableGeometry()
        width = min(width, area.width() - _FRAME_W)
        height = min(height, area.height() - _FRAME_H)
    window.resize(width, height)
    if area is not None and not hasattr(window, '_screen_fit'):
        window._screen_fit = _RefitOnShow(window)
    if area is not None:
        window._screen_fit.target = (width, height)


class _RefitOnShow(QObject):
    '''Windows on mixed-scale setups (a 200% laptop beside 100%
    monitors) can blow a dialog up as it is first shown on the 200%
    screen. Re-apply the fitted size, centered on the parent, once it
    is up.'''

    def __init__(self, window):
        super().__init__(window)
        self.target = None
        window.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Show and self.target:
            obj.removeEventFilter(self)      # first show only
            QTimer.singleShot(0, self._refit)
        return False

    def _refit(self):
        window = self.parent()
        w, h = self.target
        if window.size().width() == w and window.size().height() == h:
            return
        window.resize(w, h)
        screen = window.screen()
        if screen is None:
            return
        area = screen.availableGeometry()
        ref = window.parentWidget().window() if window.parentWidget() else None
        center = ref.frameGeometry().center() if ref is not None else area.center()
        frame = window.frameGeometry()
        rect = QRect(0, 0, frame.width(), frame.height())
        rect.moveCenter(center)
        rect.moveLeft(max(area.left(), min(rect.left(), area.right() - rect.width())))
        rect.moveTop(max(area.top(), min(rect.top(), area.bottom() - rect.height())))
        window.move(rect.topLeft())


def content_height(scroll):
    '''How tall a scroll area's widget wants to be at the scroll area's
    full inner width. Measured as if there were no vertical scrollbar:
    the scrollbar coming and going changes the width (and so the
    wrapping), which would otherwise flip a fit back and forth.'''
    host = scroll.widget()
    host.layout().activate()
    w = scroll.width() - 2 * scroll.frameWidth()
    return host.heightForWidth(w) if host.hasHeightForWidth() else host.sizeHint().height()


def resized(scroll):
    '''True when the scroll area itself changed size since the last call.
    Its resizeEvent also fires when only the viewport changes (the
    scrollbar appearing), which must not trigger another fit.'''
    size = scroll.size()
    if getattr(scroll, '_fit_size', None) == size:
        return False
    scroll._fit_size = size
    return True


# The recipe photo in side panels (Library inspector, editor): 4:3, and
# a smaller 4:3 when the panel is short.
PANEL_PHOTO = (240, 180)
PANEL_PHOTO_SMALL = (160, 120)
