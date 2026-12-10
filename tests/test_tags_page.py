'''Configure › Ingredient categories and Recipe tags (TagsPage).

Regression: a per-row item widget made Qt treat every row as having an
open editor, so new (and existing) tags and categories couldn't be
renamed. Same bug the Allergens page had.
'''
import pytest

import db


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _page(kind):
    from gui.dialogs.tags_manager import TagsPage
    page = TagsPage('Test', kind)
    page.resize(600, 500)
    page.show()
    return page


def _type_name(page, app, text):
    '''Type into the open rename editor and press Enter.'''
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    editor = page.list.indexWidget(page.list.currentIndex())
    assert editor is not None
    editor.selectAll()
    QTest.keyClicks(editor, text)
    QTest.keyClick(editor, Qt.Key_Return)
    app.processEvents()


def _name(kind, tag_id):
    return next(r['name'] for r in db.get_tag_usage(kind) if r['id'] == tag_id)


@pytest.mark.parametrize('kind', ['ingredient', 'recipe_tag'])
def test_new_tag_opens_rename_and_saves(lib, app, kind):
    page = _page(kind)
    new_id = page.new_tag()
    assert page.list.state() == page.list.State.EditingState     # opens straight into rename
    _type_name(page, app, 'Renamed one')
    assert _name(kind, new_id) == 'Renamed one'
    assert page.list.currentItem().text() == 'Renamed one'
    page.close()


@pytest.mark.parametrize('kind', ['ingredient', 'recipe_tag'])
def test_tag_can_be_renamed_again_later(lib, app, kind):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page = _page(kind)
    new_id = page.new_tag()
    QTest.keyClick(page.list.indexWidget(page.list.currentIndex()), Qt.Key_Escape)
    app.processEvents()
    assert page.list.state() != page.list.State.EditingState
    QTest.keyClick(page.list, Qt.Key_F2)
    assert page.list.state() == page.list.State.EditingState
    _type_name(page, app, 'Second name')
    assert _name(kind, new_id) == 'Second name'
    page.refresh(select_id=new_id)                                # survives a reload
    assert page.list.currentItem().text() == 'Second name'
    page.close()


def test_double_click_name_renames(lib, app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page = _page('recipe_tag')
    new_id = page.new_tag()
    QTest.keyClick(page.list.indexWidget(page.list.currentIndex()), Qt.Key_Escape)
    app.processEvents()
    rect = page.list.visualItemRect(page.list.currentItem())
    pos = rect.topLeft() + type(rect.topLeft())(80, rect.height() // 2)   # on the name, past the swatch
    QTest.mouseClick(page.list.viewport(), Qt.LeftButton, pos=pos)    # a real double-click starts with a press
    QTest.mouseDClick(page.list.viewport(), Qt.LeftButton, pos=pos)
    assert page.list.state() == page.list.State.EditingState
    _type_name(page, app, 'Clicked name')
    assert _name('recipe_tag', new_id) == 'Clicked name'
    page.close()


def test_rename_emits_changed(lib, app):
    page = _page('ingredient')
    page._emit_timer.setInterval(0)
    seen = []
    page.changed.connect(lambda: seen.append(1))
    page.new_tag()
    seen.clear()
    _type_name(page, app, 'Pickles')
    page._emit_timer.timeout.emit()
    assert seen                                                    # main window refreshes everywhere
    page.close()


def test_category_checkboxes_still_toggle(lib, app):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    page = _page('ingredient')
    new_id = page.new_tag()
    QTest.keyClick(page.list.indexWidget(page.list.currentIndex()), Qt.Key_Escape)
    app.processEvents()
    item = page.list.currentItem()
    rects = page.list.itemDelegate().box_rects(page.list.visualItemRect(item))
    QTest.mouseClick(page.list.viewport(), Qt.LeftButton, pos=rects['needs_nutrition'].center())
    row = next(r for r in db.get_tag_usage('ingredient') if r['id'] == new_id)
    assert not row['needs_nutrition'] and row['needs_price']
    assert page.list.state() != page.list.State.EditingState        # a box click doesn't rename
    QTest.mouseClick(page.list.viewport(), Qt.LeftButton, pos=rects['needs_price'].center())
    QTest.mouseDClick(page.list.viewport(), Qt.LeftButton, pos=rects['needs_price'].center())
    assert page.list.state() != page.list.State.EditingState
    page.close()
