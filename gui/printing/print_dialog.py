'''Print recipe pages through the system print dialog.

Two kinds of page:
  NUTRITION   the Nutrition Sheet (gui/printing/recipe_page.py): portrait,
              ingredients, allergens and Nutrition Facts; no portions
  SPEC        the Recipe Spec (gui/printing/spec_page.py): landscape,
              amounts, portion tools and an ingredient reference
  CARDS       Flash Cards (gui/printing/card_page.py): an Avery 5388
              sheet of three 3 × 5 cards per recipe
print_recipes(parent, recipe_ids, kind) shows the native print dialog
(on Windows, the usual one: printer, copies, preferences) and prints every
recipe's pages to the chosen printer. export_pdf(parent, recipe_ids, kind)
saves them as a PDF. Each kind keeps its own orientation, whatever the
printer's preferences say.

Data is read when printing starts, so it's whatever is in the library
right then (recipe tab edits are saved to the library as they're made).
'''
import os

from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtGui import QPageSize
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

import db
from gui.printing import card_page, recipe_page, spec_page
from gui.services import print_branding

NUTRITION = 'nutrition'
SPEC = 'spec'
CARDS = 'cards'
TITLES = {NUTRITION: 'Nutrition Sheet', SPEC: 'Recipe Spec', CARDS: 'Flash Cards'}


def _layout_and_paint(kind):
    if kind == SPEC:
        return spec_page.page_layout_for, spec_page.paint_specs
    if kind == CARDS:
        return card_page.page_layout_for, card_page.paint_cards
    return recipe_page.page_layout_for, recipe_page.paint_recipes


def recipe_pages_data(recipe_ids):
    return [d for d in (db.recipe_print_data(rid) for rid in recipe_ids) if d is not None]


def save_pdf(path, datas, kind=NUTRITION, branding=None):
    '''Write the pages straight to a PDF file (tests and scripts).'''
    layout_for, paint = _layout_and_paint(kind)
    printer = QPrinter(QPrinter.HighResolution)
    printer.setOutputFormat(QPrinter.PdfFormat)
    printer.setOutputFileName(path)
    printer.setPageSize(QPageSize(QPageSize.Letter))
    layout_for(printer)
    paint(printer, datas, branding or print_branding.current())


def print_recipes(parent, recipe_ids, kind=NUTRITION):
    '''Ask where to print, then print `kind` pages. Returns True if
    pages were sent.'''
    datas = recipe_pages_data(recipe_ids)
    if not datas:
        QMessageBox.information(parent, 'Print', 'There’s no recipe to print.')
        return False

    printer = QPrinter(QPrinter.HighResolution)
    printer.setPageSize(QPageSize(QPageSize.Letter))
    title = TITLES[kind]
    layout_for, paint = _layout_and_paint(kind)
    layout_for(printer)
    printer.setDocName(f"{datas[0]['name']} {title}" if len(datas) == 1 else f'{len(datas)} recipes {title}')

    dialog = QPrintDialog(printer, parent)
    dialog.setWindowTitle(f"Print {title}: {datas[0]['name']}" if len(datas) == 1
                          else f'Print {title}: {len(datas)} recipes')
    # Whole recipes only: no page ranges, selection or current page.
    dialog.setOption(QAbstractPrintDialog.PrintPageRange, False)
    dialog.setOption(QAbstractPrintDialog.PrintSelection, False)
    dialog.setOption(QAbstractPrintDialog.PrintCurrentPage, False)
    if dialog.exec() != QDialog.Accepted:
        return False

    # The printer's preferences may have switched orientation; each kind
    # is laid out for one only.
    layout_for(printer)
    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        paint(printer, datas, print_branding.current())
    except Exception as exc:
        QApplication.restoreOverrideCursor()
        QMessageBox.warning(parent, 'Print', f'Couldn’t print:\n{exc}')
        return False
    QApplication.restoreOverrideCursor()
    return True


def export_pdf(parent, recipe_ids, kind=NUTRITION):
    '''Ask where to save, then write `kind` pages as a PDF. Returns the
    path, or None.'''
    datas = recipe_pages_data(recipe_ids)
    if not datas:
        QMessageBox.information(parent, 'Export PDF', 'There’s no recipe to export.')
        return None
    settings = QSettings()
    folder = settings.value('print/pdfFolder') or QStandardPaths.writableLocation(
        QStandardPaths.DocumentsLocation) or os.path.expanduser('~')
    name = (datas[0]['name'] if len(datas) == 1 else 'Recipes') + f' - {TITLES[kind]}'
    name = ''.join('-' if ch in '<>:"/\\|?*' else ch for ch in name).strip(' .') or 'Recipe'
    path, _ = QFileDialog.getSaveFileName(parent, 'Export PDF', os.path.join(folder, name + '.pdf'),
                                          'PDF (*.pdf)')
    if not path:
        return None
    if not path.lower().endswith('.pdf'):
        path += '.pdf'
    settings.setValue('print/pdfFolder', os.path.dirname(path))
    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        save_pdf(path, datas, kind)
    except Exception as exc:
        QApplication.restoreOverrideCursor()
        QMessageBox.warning(parent, 'Export PDF', f'Couldn’t save the PDF:\n{exc}')
        return None
    QApplication.restoreOverrideCursor()
    return path
