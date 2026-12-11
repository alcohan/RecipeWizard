'''The add-component picker lists archived ingredients that match the
search, grayed and after the active ones; picking one asks to restore
it, and creating one with an archived name offers the restore.'''
import os

import pytest

import db


@pytest.fixture
def qapp():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    QCoreApplication.setOrganizationName('RecipeWizardTests')
    QCoreApplication.setApplicationName('RecipeWizardTests')
    yield app
    for w in app.topLevelWidgets():
        w.close()
        w.deleteLater()
    app.processEvents()


@pytest.fixture(autouse=True)
def no_dialogs(monkeypatch):
    '''A dialog would block the test run: fail instead.'''
    from PySide6.QtWidgets import QMessageBox

    def boom(*_a, **_k):
        raise AssertionError('unexpected dialog')
    monkeypatch.setattr(QMessageBox, 'exec', boom)
    monkeypatch.setattr(QMessageBox, 'question', boom)
    monkeypatch.setattr(QMessageBox, 'warning', boom)


def _status(lib, iid):
    return lib.sql('SELECT status FROM Ingredients WHERE Id = ?;', (iid,))[0][0][0]


def _dialog(lib, qapp, rid, added):
    from gui.dialogs.recipe_component_add import RecipeComponentAddDialog
    dlg = RecipeComponentAddDialog(rid, 'Salad', on_add=lambda *a: added.append(a))
    dlg.keep_open.setChecked(True)
    return dlg


def _visible(dlg):
    from gui.dialogs.recipe_component_add import _ARCHIVED_ROLE, _ROW_ROLE
    out = []
    for i in range(dlg.results.count()):
        item = dlg.results.item(i)
        if not item.isHidden():
            out.append((item.data(_ROW_ROLE)[2], bool(item.data(_ARCHIVED_ROLE))))
    return out


def test_archived_listed_last_only_when_searching(lib, qapp):
    lib.ingredient('Kale', '1 oz')
    lib.ingredient('Kale chips', '1 oz')
    old = lib.ingredient('Baby kale', '1 oz')
    db.set_ingredient_status(old, 'archived')
    rid = lib.recipe('Salad')
    dlg = _dialog(lib, qapp, rid, [])
    assert ('Baby kale', True) not in _visible(dlg)       # empty search: active only
    dlg.filter_edit.setText('kale')
    shown = _visible(dlg)
    assert shown[-1] == ('Baby kale', True)
    assert {n for n, a in shown if not a} == {'Kale', 'Kale chips'}
    dlg.show()
    assert not dlg.results.viewport().grab().isNull()     # the grayed row paints
    from gui.dialogs.recipe_component_add import _ROW_ROLE
    assert dlg.results.currentItem().data(_ROW_ROLE)[2] != 'Baby kale'   # Enter adds an active match
    dlg._set_kind('recipe')
    assert _visible(dlg) == []


def test_picking_archived_asks_then_restores_and_adds(lib, qapp, monkeypatch):
    from gui.dialogs import recipe_component_add as rca
    old = lib.ingredient('Kale', '1 oz')
    db.set_ingredient_status(old, 'archived')
    rid = lib.recipe('Salad')
    added, asked = [], []
    dlg = _dialog(lib, qapp, rid, added)
    dlg.filter_edit.setText('kale')                       # the only match: selected
    assert dlg.results.currentItem().data(rca._ARCHIVED_ROLE)

    monkeypatch.setattr(rca, 'confirm_restore_ingredient', lambda _p, name: asked.append(name) or False)
    dlg._on_add_clicked()
    assert asked == ['Kale'] and added == [] and _status(lib, old) == 'archived'

    monkeypatch.setattr(rca, 'confirm_restore_ingredient', lambda _p, name: True)
    dlg._on_add_clicked()
    assert _status(lib, old) == 'active'
    assert added == [(old, 'ingredient', 1.0, 'Kale')]


def test_creating_an_archived_name_offers_restore(lib, qapp, monkeypatch):
    from gui.dialogs import recipe_component_add as rca
    from gui.dialogs import ingredient_new
    old = lib.ingredient('Kale', '1 oz')
    db.set_ingredient_status(old, 'archived')
    rid = lib.recipe('Salad')
    dlg = _dialog(lib, qapp, rid, [])
    dlg.filter_edit.setText(' kale ')

    def no_new(*_a, **_k):
        raise AssertionError('should not open New ingredient')
    monkeypatch.setattr(ingredient_new, 'IngredientNewDialog', no_new)

    monkeypatch.setattr(rca, 'ask_archived_duplicate', lambda _p, _n: None)
    dlg._create_ingredient()
    assert _status(lib, old) == 'archived'

    monkeypatch.setattr(rca, 'ask_archived_duplicate', lambda _p, _n: 'restore')
    dlg._create_ingredient()
    assert _status(lib, old) == 'active'
    row = dlg.results.currentItem().data(rca._ROW_ROLE)
    assert row[0] == old and not dlg.results.currentItem().data(rca._ARCHIVED_ROLE)


def test_creating_a_new_name_skips_the_question(lib, qapp, monkeypatch):
    from gui.dialogs import recipe_component_add as rca
    from gui.dialogs import ingredient_new
    old = lib.ingredient('Kale', '1 oz')
    db.set_ingredient_status(old, 'archived')
    dlg = _dialog(lib, qapp, lib.recipe('Salad'), [])
    dlg.filter_edit.setText('Kale chips')
    monkeypatch.setattr(rca, 'ask_archived_duplicate', lambda *_: pytest.fail('asked'))
    opened = []

    class Fake:
        def __init__(self, parent=None, name=''):
            opened.append(name)

        def exec(self):
            return 0
    monkeypatch.setattr(ingredient_new, 'IngredientNewDialog', Fake)
    dlg._create_ingredient()
    assert opened == ['Kale chips']
