'''Helpers for side panels that drop or shrink parts to avoid scrolling.'''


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
