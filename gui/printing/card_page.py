'''Paint Flash Cards: 3 × 5 in recipe cards on Avery 5388 sheets (three
perforated index cards on a Letter page), with QPainter onto a QPrinter
or any paint device.

Each recipe fills one sheet with three copies of its card. A card:
  photo panel   the recipe photo down the left third, cropped to fill;
                the wedge on parmesan when there's no photo
  text          name, the format pill (salad, bowl, wrap…), then the
                ingredient names in two columns
No amounts, portion tools, nutrition, weights, tags or cost. A long list
steps its type down (LIST_STEPS) to stay on the card.

The perforations are on the stock, so nothing marks the card edges.
Data comes from db.recipe_print_data(); branding gives the accent.
Units and helpers are recipe_page's: points, painted in tenths of a point.
'''
import math

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPageLayout, QPainter

from utilities.wedge_renderer import render_recipe
from gui.widgets.wedge_view import photo_image
from gui.printing.recipe_page import _U, _Page, _font, _mix, INK, RULE

PAGE_SIZE = (612.0, 792.0)          # Letter, portrait
CARD_W, CARD_H = 360.0, 216.0       # 5 × 3 in
CARD_X = 126.0                      # 1.75 in from the left
CARD_TOPS = (72.0, 288.0, 504.0)    # 1 in down, then stacked
PHOTO_W = 132.0
PARMESAN = QColor('#fff1da')
BULLET = QColor('#8aa06f')
PAD_TOP, PAD_RIGHT, PAD_BOTTOM, PAD_LEFT = 13.5, 15.0, 12.0, 13.5
COL_GAP = 10.5
INDENT = 7.0                        # bullet, then the name's hanging indent
# Ingredient point sizes, tried in order until the list fits the card.
LIST_STEPS = (8.6, 8.0, 7.5, 7.0, 6.5)


def _title_font(pt):
    f = _font(pt, QFont.Bold)
    f.setFamilies(['Gooper Semicondensed', 'Fraunces', 'Georgia', 'serif'])
    return f


F_TITLE = _title_font(17.0)
F_PILL = _font(7.5, QFont.DemiBold)
F_LABEL = _font(6.75, QFont.Bold)


class CardLayout:
    '''Where a card's text goes, measured without painting.'''

    def __init__(self, data):
        self.data = data
        self.items = [r['name'] for r in data['rows']]
        self.text_w = CARD_W - PHOTO_W - PAD_LEFT - PAD_RIGHT
        self.col_w = (self.text_w - COL_GAP) / 2
        m = _Page()
        self.title_h = m.wrapped_height(F_TITLE, data['name'], self.text_w)
        fmt = data.get('format')
        self.pill = (fmt['name'], QColor(fmt['color'] or '#64748b')) if fmt else None
        self.pill_w = m.text_width(F_PILL, self.pill[0]) + 14.0 if self.pill else 0.0
        self.list_top = PAD_TOP + self.title_h + 6.0 + (13.0 + 6.0 if self.pill else 0.0) \
            + m.line_height(F_LABEL) + 3.0 + 5.0
        room = CARD_H - PAD_BOTTOM - self.list_top
        for pt in LIST_STEPS:
            self.font = _font(pt)
            self.heights = [m.wrapped_height(self.font, it, self.col_w - INDENT) + 1.5 for it in self.items]
            self.split = self._split()
            if self.list_height() <= room:
                break

    def _split(self):
        '''How many items go in the first column: half, rounded up, as
        CSS columns would balance them.'''
        return math.ceil(len(self.items) / 2)

    def list_height(self):
        left = sum(self.heights[:self.split])
        right = sum(self.heights[self.split:])
        return max(left, right, 0.0)


class CardPainter:
    '''Paint one recipe's sheet: three copies of its card.'''

    def __init__(self, painter, data, branding):
        self.p = painter
        self.g = _Page(painter)
        self.data = data
        self.accent = QColor(branding.get('accent') or '#082c00')
        self.layout = CardLayout(data)
        self._picture = self._picture_image()

    def paint(self):
        for top in CARD_TOPS:
            self._card(CARD_X, top)

    def _picture_image(self):
        '''(image, is_photo) for the panel, or (None, False).'''
        d = self.data
        if d.get('photo'):
            img = photo_image(d['photo'], round(PHOTO_W * 4), round(CARD_H * 4), radius=0)
            if not img.isNull():
                return img, True
        shape = d['format']['shape'] if d['format'] else None
        color = d['format']['color'] if d['format'] else None
        try:
            png = render_recipe(d['wedge'], size=400, shape=shape, shape_color=color)
        except Exception as exc:   # a broken picture shouldn't stop printing
            print(f'wedge render failed: {exc}')
            png = None
        if png:
            img = QImage()
            img.loadFromData(png)
            if not img.isNull():
                return img, False
        return None, False

    def _card(self, x, y):
        g, L = self.g, self.layout
        g.rounded(x, y, PHOTO_W, CARD_H, 0, PARMESAN, None)
        img, is_photo = self._picture
        if img is not None:
            if is_photo:
                g.image(x, y, PHOTO_W, CARD_H, img)
            else:
                side = PHOTO_W - 22.0
                g.image(x + 11.0, y + (CARD_H - side) / 2, side, side, img)
        tx = x + PHOTO_W + PAD_LEFT
        ty = y + PAD_TOP
        ty += g.wrapped(tx, ty, L.text_w, F_TITLE, INK, self.data['name']) + 6.0
        if L.pill:
            name, color = L.pill
            g.rounded(tx, ty, L.pill_w, 13.0, 6.5, _mix(color, '#ffffff', 0.9), color, 0.8)
            g.text(tx, ty, L.pill_w, 13.0, F_PILL, _mix(color, '#000000', 0.25), name, Qt.AlignCenter)
            ty += 13.0 + 6.0
        g.text(tx, ty, L.text_w, 10, F_LABEL, self.accent, 'INGREDIENTS')
        ty += g.line_height(F_LABEL) + 3.0
        g.line(tx, ty, tx + L.text_w, ty, RULE, 0.75)
        top = y + L.list_top
        bottom = y + CARD_H - PAD_BOTTOM
        for col, (start, end) in enumerate(((0, L.split), (L.split, len(L.items)))):
            cx = tx + col * (L.col_w + COL_GAP)
            cy = top
            for i in range(start, end):
                if cy + L.heights[i] > bottom + 0.5:
                    break    # past the smallest step: the rest don't fit
                g.text(cx, cy, INDENT, 12, L.font, BULLET, '·')
                g.wrapped(cx + INDENT, cy, L.col_w - INDENT, L.font, INK, L.items[i])
                cy += L.heights[i]


# --- entry points -------------------------------------------------------------

def paint_cards(printer_or_device, recipes, branding, new_page=None, printed=None):
    '''Paint one sheet per recipe onto a QPrinter (or QPdfWriter) set up
    by page_layout_for(). `printed` is accepted for a common signature.'''
    device = printer_or_device
    layout = device.pageLayout()
    painter = QPainter(device)
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        paint_rect = layout.paintRectPixels(device.resolution())
        scale = device.resolution() / 72.0
        painter.translate(-paint_rect.x(), -paint_rect.y())
        painter.scale(scale / _U, scale / _U)
        advance = new_page or device.newPage
        for i, data in enumerate(recipes):
            if i:
                advance()
            CardPainter(painter, data, branding).paint()
    finally:
        painter.end()


def render_images(recipes, branding, dpi=110, page_size=PAGE_SIZE, printed=None):
    '''Each sheet as a QImage: for previews and tests.'''
    page_w, page_h = page_size
    scale = dpi / 72.0
    images = []
    for data in recipes:
        img = QImage(round(page_w * scale), round(page_h * scale), QImage.Format_ARGB32)
        img.fill(QColor('#ffffff'))
        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setRenderHint(QPainter.TextAntialiasing)
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.scale(scale / _U, scale / _U)
            CardPainter(painter, data, branding).paint()
        finally:
            painter.end()
        images.append(img)
    return images


def page_layout_for(printer):
    '''Sheets are laid out on the full page, portrait; margins are ours.'''
    printer.setFullPage(True)
    printer.setPageOrientation(QPageLayout.Portrait)
