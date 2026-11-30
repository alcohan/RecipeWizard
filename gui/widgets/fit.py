'''Helpers for side panels that drop or shrink parts to avoid scrolling.'''


def content_height(scroll):
    '''How tall a scroll area's widget wants to be at the viewport's width.'''
    host = scroll.widget()
    host.layout().activate()
    w = scroll.viewport().width()
    return host.heightForWidth(w) if host.hasHeightForWidth() else host.sizeHint().height()


# The recipe photo in side panels (Library inspector, editor): 4:3, and
# a smaller 4:3 when the panel is short.
PANEL_PHOTO = (240, 180)
PANEL_PHOTO_SMALL = (160, 120)
