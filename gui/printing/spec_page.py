'''Paint the Recipe Spec: an internal, landscape recipe card for the
kitchen and partners, with QPainter onto a QPrinter or any paint device.

Layout (Letter landscape), left to right:
  brand bar     logo · "RECIPE SPEC" + printed date · accent rule
  build column  photo (or wedge), name, format/tag/diet pills, yield and
                serving; the allergen box; the build table (#, ingredient,
                amount, portion tool); the scoop key and what it's packed
                with
  reference     a tinted panel: each component's allergens, ingredient
                statement and facility warnings, numbered like the table
  footer        "Internal use…" · "name · Page 1 of 2"
No nutrition panels and no cost. A page that would spill over first
tightens the table's rows (ROW_STEPS) and, on its own, shrinks the
reference text (REF_STEPS); only then do they continue on more pages.

Data comes from db.recipe_print_data(); branding (logo, accent) from
gui.services.print_branding. Units and helpers are recipe_page's: points,
painted in tenths of a point.
'''
from datetime import date

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPageLayout, QPainter

from utilities import recipe_print
from utilities.wedge_renderer import render_recipe
from gui.widgets.wedge_view import photo_image
from gui.printing.recipe_page import (
    _U, _Page, _font, _mix, logo_drawer,
    INK, MUTED, RULE, DANGER, DANGER_BG, FACILITY, DIET_FG, DIET_BG,
)

PAGE_SIZE = (792.0, 612.0)     # Letter, landscape
MARGIN_X = 33.0
MARGIN_TOP = 30.0
MARGIN_BOTTOM = 24.0
PANEL_W = 279.0                # the reference panel
PANEL_PAD = 13.0
GUTTER = 18.0
PIC_W, PIC_H = 88.0, 66.0      # photo at 4:3; a wedge is PIC_H square
TEXT = QColor('#3b4634')       # reference body text
FOOTER_TEXT = 'Internal use and approved partners only. Not for customer display.'

# Build table columns: (key, header, width or None for the flexible one)
_COLUMNS = (
    ('n', '#', 18.0),
    ('name', 'Ingredient', None),
    ('amount', 'Amount', 74.0),
    ('tool', 'Portion tool', 100.0),
)
_CELL_PAD = 4.0
# Tried in order until that side fits one page; the first is the normal
# look. The table and the reference panel are fitted separately.
ROW_STEPS = (5.0, 4.0, 3.0, 2.5)        # table row padding
REF_STEPS = (7.5, 7.0, 6.5, 6.0)        # reference point size

F_LABEL = _font(7.0, QFont.DemiBold)
F_SMALL = _font(7.5)
F_META = _font(9.0)
F_META_BOLD = _font(9.0, QFont.DemiBold)
F_TITLE = _font(22.0, QFont.Bold)
F_PILL = _font(8.0, QFont.DemiBold)
F_ALLERGENS = _font(11.0, QFont.Bold)
F_FACILITY = _font(8.5, QFont.DemiBold)
F_SECTION = _font(7.5, QFont.Bold)
F_HEAD = _font(7.0, QFont.DemiBold)
F_NUM = _font(8.5)
F_NAME = _font(10.5, QFont.DemiBold)
F_AMOUNT = _font(11.0, QFont.Bold)
F_TOOL = _font(10.0, QFont.DemiBold)
F_TOOL_PLAIN = _font(10.0)
F_KEY = _font(8.0)
F_PACKED = _font(8.0)


class SpecLayout:
    '''Where one recipe's Recipe Spec pages break. Measures without
    painting, so the footer can say "Page 1 of 2" before anything is
    drawn.'''

    def __init__(self, data, page_w, page_h, row_pad=ROW_STEPS[0], ref_pt=REF_STEPS[0]):
        self.data = data
        self.row_pad, self.ref_pt = row_pad, ref_pt
        self.page_w, self.page_h = page_w, page_h
        self.content_w = page_w - 2 * MARGIN_X
        self.left_w = self.content_w - PANEL_W - GUTTER
        flex = self.left_w - sum(w for _k, _h, w in _COLUMNS if w)
        self.widths = {k: (w if w else flex) for k, _h, w in _COLUMNS}
        self.f_ref = _font(self.ref_pt)
        self.f_ref_name = _font(self.ref_pt + 1.0, QFont.DemiBold)
        self.f_ref_alg = _font(self.ref_pt, QFont.DemiBold)
        m = _Page()
        self.row_heights = [self._row_height(m, r) for r in data['rows']]
        self.refs = [(i + 1, r) for i, r in enumerate(data['rows'])
                     if r.get('statement') or r.get('allergens') or r.get('facility')]
        self.ref_heights = [self._ref_height(m, n, r) for n, r in self.refs]
        self.left_pages = self._paginate_left(m)
        self.right_pages = self._paginate_right(m)
        self.page_count = max(len(self.left_pages), len(self.right_pages))

    # --- fixed bands -------------------------------------------------------

    def body_top(self):
        return MARGIN_TOP + 24.0 + 12.0

    def footer_top(self):
        return self.page_h - MARGIN_BOTTOM - 12.0

    def body_bottom(self):
        return self.footer_top() - 10.0

    def continued_h(self, m):
        return m.line_height(F_META_BOLD) + 8.0

    # --- title block -------------------------------------------------------

    def title_text_w(self):
        return self.left_w - PIC_W - 12.0

    def _meta_items(self):
        d = self.data
        items = []
        if d['format']:
            items.append(('pill', d['format']['name'], d['format']['color'] or '#64748b'))
        for t in d['tags']:
            items.append(('tag', t['name'], t['color'] or '#64748b'))
        for name in d.get('diets') or ():
            items.append(('diet', name, DIET_FG))
        items.append(('bold', f"Yield {recipe_print.fraction_text(d['output_qty'])} {d['unit']}".strip()))
        if d['weight']:
            grams = float(d['weight'])
            items.append(('muted', f'Serving {grams:.0f} g ({grams / 28.3495:.1f} oz)'))
        return items

    def meta_flow(self, m, width):
        '''[(item, x, line, width)], wrapping as needed.'''
        out, line, x = [], 0, 0.0
        for item in self._meta_items():
            kind, text = item[0], item[1]
            if kind in ('pill', 'tag', 'diet'):
                w = m.text_width(F_PILL, text) + 14.0
            else:
                w = m.text_width(F_META_BOLD if kind == 'bold' else F_META, text)
            if x and x + w > width:
                line, x = line + 1, 0.0
            out.append((item, x, line, w))
            x += w + 8.0
        return out

    def meta_height(self, m):
        flow = self.meta_flow(m, self.title_text_w())
        return (max(line for _i, _x, line, _w in flow) + 1) * 16.0 if flow else 0.0

    def title_height(self, m):
        h = m.wrapped_height(F_TITLE, self.data['name'], self.title_text_w()) + 4.0 + self.meta_height(m)
        return max(PIC_H, h)

    # --- allergen box --------------------------------------------------------

    def allergen_lines(self):
        d = self.data
        main = ' · '.join(d['allergens']) if d['allergens'] else 'None of the tracked allergens'
        fac = ('Facility also handles: ' + ', '.join(d['facility'])) if d.get('facility') else ''
        return main, fac

    def allergen_label_w(self, m):
        return m.text_width(F_LABEL, 'CONTAINS') + 10.0

    def allergen_height(self, m):
        main, fac = self.allergen_lines()
        inner = self.left_w - 20.0
        h = m.wrapped_height(F_ALLERGENS, main, inner - self.allergen_label_w(m))
        if fac:
            h += 2.0 + m.wrapped_height(F_FACILITY, fac, inner)
        return h + 12.0

    # --- table -----------------------------------------------------------------

    def header_height(self, m):
        return m.line_height(F_HEAD) + 3.0 + 4.0

    def _row_height(self, m, row):
        name_h = m.wrapped_height(F_NAME, row['name'], self.widths['name'] - 2 * _CELL_PAD)
        tool = row.get('tool')
        tool_h = m.wrapped_height(F_TOOL, tool.text, self.widths['tool'] - 2 * _CELL_PAD - 14.0) if tool else 0
        amount_h = m.wrapped_height(F_AMOUNT, row['amount'], self.widths['amount'] - 2 * _CELL_PAD)
        return max(name_h, tool_h, amount_h, m.line_height(F_AMOUNT)) + 2 * self.row_pad

    # --- under the table -------------------------------------------------------

    def key_flow(self, m):
        '''[(tool, x, line)] for the scoop key strip.'''
        out, line = [], 0
        x = m.text_width(F_SECTION, 'SCOOPS') + 12.0
        limit = self.left_w - 20.0
        for tool in self.data.get('tools_used') or ():
            w = 12.0 + m.text_width(F_KEY, self.key_text(tool)) + 12.0
            if x + w > limit and out:
                line, x = line + 1, 0.0
            out.append((tool, x, line))
            x += w
        return out

    @staticmethod
    def key_text(tool):
        return f'{tool.name}  {recipe_print.fraction_text(tool.size_floz)} fl oz'

    def key_height(self, m):
        flow = self.key_flow(m)
        if not flow:
            return 0.0
        return (max(line for _t, _x, line in flow) + 1) * 13.0 + 8.0

    def packed_text(self):
        return ' · '.join(self.data.get('packaging') or [])

    def packed_label_w(self, m):
        return m.text_width(F_SECTION, 'PACKED WITH') + 8.0

    def packed_height(self, m):
        text = self.packed_text()
        if not text:
            return 0.0
        return m.wrapped_height(F_PACKED, text, self.left_w - 20.0 - self.packed_label_w(m)) + 10.0

    def extras_height(self, m):
        parts = [h for h in (self.key_height(m), self.packed_height(m)) if h]
        return sum(parts) + 6.0 * (len(parts) - 1) + (10.0 if parts else 0.0)

    # --- reference panel ---------------------------------------------------------

    def ref_inner_w(self):
        return PANEL_W - 2 * PANEL_PAD

    def ref_name(self, n, row):
        return f'{n} · {row["name"]}'

    def ref_head(self, m, n, row):
        '''(name width, allergens on their own line?)'''
        w = self.ref_inner_w()
        alg = row.get('allergens') or ''
        alg_w = m.text_width(self.f_ref_alg, alg) if alg else 0.0
        if alg and alg_w > w * 0.45:
            return w, True
        return w - (alg_w + 8.0 if alg else 0.0), False

    def _ref_height(self, m, n, row):
        name_w, alg_below = self.ref_head(m, n, row)
        h = m.wrapped_height(self.f_ref_name, self.ref_name(n, row), name_w) + 1.0
        if alg_below:
            h += m.wrapped_height(self.f_ref_alg, row['allergens'], self.ref_inner_w())
        if row.get('statement'):
            h += m.wrapped_height(self.f_ref, row['statement'], self.ref_inner_w())
        if row.get('facility'):
            h += m.wrapped_height(self.f_ref_alg, 'Facility: ' + row['facility'], self.ref_inner_w())
        return h + 9.0       # padding, rule, gap

    def ref_header_height(self, m):
        return m.line_height(F_SECTION) + 6.0

    # --- pagination -------------------------------------------------------------

    def table_top(self, m, page):
        if page == 0:
            return self.body_top() + self.title_height(m) + 9.0 + self.allergen_height(m) + 10.0
        return self.body_top() + self.continued_h(m)

    def _paginate_left(self, m):
        '''[(first row, end row, extras here)] per page.'''
        pages, start, page = [], 0, 0
        rows, bottom = self.row_heights, self.body_bottom()
        extras = self.extras_height(m)
        while True:
            y = self.table_top(m, page) + self.header_height(m)
            end = start
            while end < len(rows) and y + rows[end] <= bottom:
                y += rows[end]
                end += 1
            if end == start and end < len(rows):
                end += 1     # a row taller than a page still gets printed
                y += rows[start]
            if end >= len(rows):
                if y + extras <= bottom or not extras:
                    pages.append((start, end, True))
                else:
                    pages.append((start, end, False))
                    pages.append((end, end, True))
                return pages
            pages.append((start, end, False))
            start, page = end, page + 1

    def _paginate_right(self, m):
        '''[(first ref, end ref)] per page.'''
        pages, start = [], 0
        bottom = self.body_bottom() - PANEL_PAD
        top = self.body_top() + PANEL_PAD + self.ref_header_height(m)
        hs = self.ref_heights
        while True:
            y, end = top, start
            while end < len(hs) and y + hs[end] <= bottom:
                y += hs[end]
                end += 1
            if end == start and end < len(hs):
                end += 1
            pages.append((start, end))
            if end >= len(hs):
                return pages
            start = end


def fitted_layout(data, page_w=PAGE_SIZE[0], page_h=PAGE_SIZE[1]):
    '''The layout with the first row padding whose table fits one page
    and the first reference size whose panel does; the normal one for a
    side that fits at none (it then continues on more pages).'''
    def first_fit(steps, pages_of):
        for step in steps:
            if len(pages_of(step)) == 1:
                return step
        return steps[0]
    row_pad = first_fit(ROW_STEPS, lambda rp: SpecLayout(data, page_w, page_h, row_pad=rp).left_pages)
    ref_pt = first_fit(REF_STEPS, lambda pt: SpecLayout(data, page_w, page_h, ref_pt=pt).right_pages)
    return SpecLayout(data, page_w, page_h, row_pad, ref_pt)


class SpecPagePainter:
    '''Paint one recipe's Recipe Spec pages. `new_page()` is called
    between pages.'''

    def __init__(self, painter, data, branding, page_w, page_h, logo=None, printed=None):
        self.p = painter
        self.g = _Page(painter)
        self.data = data
        self.accent = QColor(branding.get('accent') or '#082c00')
        self.logo = logo
        self.printed = printed or date.today()
        self.layout = fitted_layout(data, page_w, page_h)

    @property
    def page_count(self):
        return self.layout.page_count

    def paint(self, new_page):
        L = self.layout
        for i in range(L.page_count):
            if i:
                new_page()
            self._brand_bar()
            if i == 0:
                self._title_block()
                self._allergen_box()
            else:
                self.g.text(MARGIN_X, L.body_top(), L.left_w, 16, F_META_BOLD, self.accent,
                            f"{self.data['name']} (continued)")
            if i < len(L.left_pages):
                start, end, extras = L.left_pages[i]
                y = L.table_top(self.g, i)
                if start < end or i == 0:
                    y = self._table(y, start, end)
                if extras:
                    self._extras(y + 10.0)
            if i < len(L.right_pages):
                self._panel(i, *L.right_pages[i])
            self._footer(i + 1)

    # --- sections ----------------------------------------------------------

    def _brand_bar(self):
        g, x, y = self.g, MARGIN_X, MARGIN_TOP
        w = self.layout.content_w
        if self.logo is not None:
            self.logo(self.p, QRectF(x * _U, y * _U, 220 * _U, 20 * _U))
        g.text(x, y, w, 10, F_LABEL, self.accent, 'RECIPE SPEC', Qt.AlignRight | Qt.AlignTop)
        g.text(x, y + 10.0, w, 10, F_SMALL, MUTED,
               f"Printed {self.printed.strftime('%b')} {self.printed.day}, {self.printed.year}",
               Qt.AlignRight | Qt.AlignTop)
        g.line(x, y + 24.0, x + w, y + 24.0, self.accent, 2.0)

    def _picture(self, x, y):
        d = self.data
        if d.get('photo'):
            img = photo_image(d['photo'], 400, 300, radius=32)
            if not img.isNull():
                self.g.image(x, y, PIC_W, PIC_H, img)
                return
        shape = d['format']['shape'] if d['format'] else None
        color = d['format']['color'] if d['format'] else None
        try:
            png = render_recipe(d['wedge'], size=320, shape=shape, shape_color=color)
        except Exception as exc:   # a broken picture shouldn't stop printing
            print(f'wedge render failed: {exc}')
            png = None
        if png:
            img = QImage()
            img.loadFromData(png)
            if not img.isNull():
                self.g.image(x + (PIC_W - PIC_H) / 2, y, PIC_H, PIC_H, img)

    def _title_block(self):
        g, L = self.g, self.layout
        x, y = MARGIN_X, L.body_top()
        self._picture(x, y)
        tx, tw = x + PIC_W + 12.0, L.title_text_w()
        text_h = g.wrapped_height(F_TITLE, self.data['name'], tw) + 4.0 + L.meta_height(g)
        ty = y + max(0.0, (PIC_H - text_h) / 2)
        ty += g.wrapped(tx, ty, tw, F_TITLE, self.accent, self.data['name']) + 4.0
        for item, cx, line, w in L.meta_flow(g, tw):
            ly = ty + line * 16.0
            kind, text = item[0], item[1]
            if kind in ('pill', 'tag', 'diet'):
                color = QColor(item[2])
                if kind == 'pill':
                    fill, border, fg = _mix(color, '#ffffff', 0.88), color, color
                elif kind == 'diet':
                    fill, border, fg = DIET_BG, DIET_BG, DIET_FG
                else:
                    fill, border, fg = QColor('#f5f5f4'), QColor('#d6d3d1'), INK
                g.rounded(tx + cx, ly + 1, w, 13.0, 6.5, fill, border, 0.8)
                g.text(tx + cx, ly + 1, w, 13.0, F_PILL, fg, text, Qt.AlignCenter)
            else:
                font = F_META_BOLD if kind == 'bold' else F_META
                g.text(tx + cx, ly + 1, w + 2, 14, font, INK if kind == 'bold' else MUTED, text,
                       Qt.AlignLeft | Qt.AlignVCenter)

    def _allergen_box(self):
        g, L = self.g, self.layout
        x = MARGIN_X
        y = L.body_top() + L.title_height(g) + 9.0
        w, h = L.left_w, L.allergen_height(g)
        main, fac = L.allergen_lines()
        has = bool(self.data['allergens'])
        g.rounded(x, y, w, h, 6.0, DANGER_BG if has else QColor('#f5f5f4'),
                  DANGER if has else QColor('#d6d3d1'), 1.2 if has else 0.8)
        lw = L.allergen_label_w(g)
        g.text(x + 10, y + 8.5, lw, 10, F_LABEL, DANGER if has else MUTED, 'CONTAINS')
        cy = y + 6.0 + g.wrapped(x + 10 + lw, y + 6.0, w - 20.0 - lw, F_ALLERGENS,
                                 INK if has else MUTED, main)
        if fac:
            g.wrapped(x + 10, cy + 2.0, w - 20.0, F_FACILITY, FACILITY, fac)

    def _table(self, top, start, end):
        '''Header and rows [start, end); returns the bottom edge.'''
        g, L = self.g, self.layout
        x0 = MARGIN_X
        cx = x0
        for key, head, _w in _COLUMNS:
            w = L.widths[key]
            align = Qt.AlignRight if key == 'n' else Qt.AlignLeft
            g.text(cx + _CELL_PAD, top, w - 2 * _CELL_PAD, 10, F_HEAD, MUTED, head.upper(), align | Qt.AlignTop)
            cx += w
        y = top + g.line_height(F_HEAD) + 3.0
        g.line(x0, y, x0 + L.left_w, y, self.accent, 1.2)
        y += 4.0
        for i in range(start, end):
            h = L.row_heights[i]
            self._row(x0, y, i + 1, self.data['rows'][i])
            y += h
            g.line(x0, y, x0 + L.left_w, y, RULE, 0.75)
        if not self.data['rows']:
            g.text(x0 + _CELL_PAD, y + 4, L.left_w, 14, F_META, MUTED, 'No components yet.')
            y += 20.0
        return y

    def _row(self, x, y, number, row):
        g, W = self.g, self.layout.widths
        cy = y + self.layout.row_pad
        top = Qt.AlignLeft | Qt.AlignTop
        g.text(x + _CELL_PAD, cy + 1.5, W['n'] - 2 * _CELL_PAD, 12, F_NUM, MUTED, str(number),
               Qt.AlignRight | Qt.AlignTop)
        x += W['n']
        name_w = W['name'] - 2 * _CELL_PAD
        g.wrapped(x + _CELL_PAD, cy, name_w, F_NAME, INK, row['name'])
        tag = 'format' if row['from_template'] else ('sub-recipe' if row['type'] == 'recipe' else '')
        if tag:
            used = g.text_width(F_NAME, row['name'])
            if used + 6 + g.text_width(F_SMALL, tag) <= name_w:
                g.text(x + _CELL_PAD + used + 5, cy + 2.5, 60, 12, F_SMALL, MUTED, tag, top)
        x += W['name']
        g.wrapped(x + _CELL_PAD, cy, W['amount'] - 2 * _CELL_PAD, F_AMOUNT, INK, row['amount'])
        x += W['amount']
        use = row.get('tool')
        if use:
            tx = x + _CELL_PAD
            if use.tool is not None and use.tool.sized:
                g.dot(tx, cy + 2.5, 9.0, use.tool)
                tx += 13.0
                g.wrapped(tx, cy + 0.5, W['tool'] - (tx - x) - _CELL_PAD, F_TOOL, INK, use.text)
            else:
                g.wrapped(tx, cy + 0.5, W['tool'] - 2 * _CELL_PAD, F_TOOL_PLAIN, MUTED, use.text)

    def _extras(self, y):
        '''Scoop key, then what it's packed with.'''
        g, L = self.g, self.layout
        x = MARGIN_X
        kh = L.key_height(g)
        if kh:
            flow = L.key_flow(g)
            right = max(cx + 12.0 + g.text_width(F_KEY, L.key_text(t)) for t, cx, line in flow if line == 0)
            w = min(L.left_w, right + 20.0) if max(line for _t, _x, line in flow) == 0 else L.left_w
            g.rounded(x, y, w, kh, 6.0, _mix(self.accent, '#ffffff', 0.93), None)
            g.text(x + 10, y + 5.5, 60, 10, F_SECTION, self.accent, 'SCOOPS')
            for tool, cx, line in flow:
                ly = y + 4.0 + line * 13.0
                g.dot(x + 10 + cx, ly + 2.0, 8.0, tool)
                g.text(x + 10 + cx + 12.0, ly, 160, 12, F_KEY, INK, L.key_text(tool))
            y += kh + 6.0
        ph = L.packed_height(g)
        if ph:
            g.rounded(x, y, L.left_w, ph, 6.0, None, RULE, 0.8)
            lw = L.packed_label_w(g)
            g.text(x + 10, y + 5.5, lw, 10, F_SECTION, self.accent, 'PACKED WITH')
            g.wrapped(x + 10 + lw, y + 5.0, L.left_w - 20.0 - lw, F_PACKED, TEXT, L.packed_text())

    def _panel(self, page, start, end):
        g, L = self.g, self.layout
        x = MARGIN_X + L.content_w - PANEL_W
        top, bottom = L.body_top(), L.body_bottom()
        if page > 0 and start >= end:
            return
        g.rounded(x, top, PANEL_W, bottom - top, 10.0, _mix(self.accent, '#fff1da', 0.985), None)
        ix, iw = x + PANEL_PAD, L.ref_inner_w()
        y = top + PANEL_PAD
        g.text(ix, y, iw, 12, F_SECTION, self.accent,
               'INGREDIENT REFERENCE' + (' (CONTINUED)' if page else ''))
        y += L.ref_header_height(g)
        if not L.refs:
            g.text(ix, y, iw, 12, F_SMALL, MUTED, 'No ingredient statements yet.')
            return
        for k in range(start, end):
            n, row = L.refs[k]
            name_w, alg_below = L.ref_head(g, n, row)
            cy = y
            h = g.wrapped(ix, cy, name_w, L.f_ref_name, INK, L.ref_name(n, row))
            if row.get('allergens'):
                if alg_below:
                    cy += h + 1.0
                    h = g.wrapped(ix, cy, iw, L.f_ref_alg, DANGER, row['allergens'])
                else:
                    g.text(ix, cy + 1.0, iw, 12, L.f_ref_alg, DANGER, row['allergens'],
                           Qt.AlignRight | Qt.AlignTop)
            cy += h + 1.0
            if row.get('statement'):
                cy += g.wrapped(ix, cy, iw, L.f_ref, TEXT, row['statement'])
            if row.get('facility'):
                cy += g.wrapped(ix, cy, iw, L.f_ref_alg, FACILITY, 'Facility: ' + row['facility'])
            y += L.ref_heights[k]
            if k < end - 1:
                g.line(ix, y - 4.5, ix + iw, y - 4.5, _mix(self.accent, '#ebe1cd', 0.85), 0.6)

    def _footer(self, page_no):
        g, L = self.g, self.layout
        y = L.footer_top()
        w = L.content_w
        g.line(MARGIN_X, y, MARGIN_X + w, y, RULE, 0.75)
        g.text(MARGIN_X, y + 4, w, 12, F_SMALL, MUTED, FOOTER_TEXT)
        right = f"{self.data['name']} · Page {page_no} of {self.page_count}"
        g.text(MARGIN_X, y + 4, w, 12, F_SMALL, MUTED, right, Qt.AlignRight | Qt.AlignTop)


# --- entry points -------------------------------------------------------------

def paint_specs(printer_or_device, recipes, branding, new_page=None, printed=None):
    '''Paint each recipe's Recipe Spec pages onto a QPrinter (or
    QPdfWriter) set up by page_layout_for().'''
    device = printer_or_device
    layout = device.pageLayout()
    full = layout.fullRectPoints()
    page_w, page_h = float(full.width()), float(full.height())
    painter = QPainter(device)
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        paint_rect = layout.paintRectPixels(device.resolution())
        scale = device.resolution() / 72.0
        painter.translate(-paint_rect.x(), -paint_rect.y())
        painter.scale(scale / _U, scale / _U)
        logo = logo_drawer(branding.get('logo'))
        advance = new_page or device.newPage
        for i, data in enumerate(recipes):
            if i:
                advance()
            SpecPagePainter(painter, data, branding, page_w, page_h, logo, printed).paint(advance)
    finally:
        painter.end()


def render_images(recipes, branding, dpi=110, page_size=PAGE_SIZE, printed=None):
    '''Each page as a QImage (Letter landscape): for previews and tests.'''
    page_w, page_h = page_size
    scale = dpi / 72.0
    images = []
    painter = QPainter()

    def start():
        img = QImage(round(page_w * scale), round(page_h * scale), QImage.Format_ARGB32)
        img.fill(QColor('#ffffff'))
        images.append(img)
        painter.begin(img)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.scale(scale / _U, scale / _U)

    def next_page():
        painter.end()
        start()

    start()
    try:
        logo = logo_drawer(branding.get('logo'))
        for i, data in enumerate(recipes):
            if i:
                next_page()
            SpecPagePainter(painter, data, branding, page_w, page_h, logo, printed).paint(next_page)
    finally:
        painter.end()
    return images


def page_layout_for(printer):
    '''Pages are laid out on the full sheet, landscape; margins are ours.'''
    printer.setFullPage(True)
    printer.setPageOrientation(QPageLayout.Landscape)
