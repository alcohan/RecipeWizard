'''Diet markers: allergens rows with kind 'marker' (Honey…) that roll up
to recipes for diet rules only, never shown or printed as allergens.'''
import sqlite3

import db
import setup


def _id(name):
    return next(r['id'] for r in db.get_allergen_usage() if r['name'] == name)


def _recipe_with(lib, *ingredients, name='Test salad'):
    rid = lib.recipe(name)
    for order, ing in enumerate(ingredients, start=1):
        lib.sql('INSERT INTO Connections (ParentRecipe, ChildIngredient, Quantity, SortOrder) VALUES (?, ?, 1, ?);',
                (rid, ing, order))
    return rid


def _vegan():
    return next(d for d in db.get_diets() if d['key'] == 'vegan')


def test_markers_seeded_and_new_vegan_excludes_honey(lib):
    names = [r['name'] for r in db.get_all_allergen_rows('marker')]
    assert names == ['Honey', 'Gelatin', 'Alcohol']
    assert 'Honey' not in db.get_all_allergens()          # not an allergen
    assert 'Honey' in _vegan()['excluded']


def test_existing_library_vegan_is_left_alone(lib):
    # Seeding diets again would only happen in a library that never had them.
    db.set_diet_allergens(_vegan()['id'], [])
    lib.sql("DELETE FROM app_meta WHERE key = 'seeded_markers';")
    lib.sql("DELETE FROM allergens WHERE kind = 'marker';")
    setup.migrateDB(lib.path)
    assert [r['name'] for r in db.get_all_allergen_rows('marker')] == ['Honey', 'Gelatin', 'Alcohol']
    assert _vegan()['excluded'] == []


def test_honey_dressing_misses_vegan_but_isnt_an_allergen(lib):
    dressing = lib.ingredient('Honey Mustard', '1 f.oz')
    greens = lib.ingredient('Romaine', '2 cups')
    db.set_ingredient_markers(dressing, [_id('Honey')])
    rid = _recipe_with(lib, greens, dressing)

    assert db.get_recipe_allergens(rid) == []
    extras = db.get_recipe_library_extras()[rid]
    assert extras['Allergens'] == [] and extras['Markers'] == ['Honey']
    data = db.recipe_print_data(rid)
    assert 'Vegan' not in data['diets'] and 'Vegetarian' in data['diets']
    assert data['allergens'] == [] and 'Honey' not in data['free_of']
    assert all(r['allergens'] == '' for r in data['rows'])
    assert dict(db.get_recipe_allergen_sources(rid)) == {}
    assert dict(db.get_recipe_allergen_sources(rid, markers=True)) == {'Honey': ['Honey Mustard']}
    ing = next(r for r in db.get_ingredient_library() if r['Name'] == 'Honey Mustard')
    assert not ing['Allergens'] and ing['Markers'] == 'Honey'


def test_marker_rolls_up_through_a_sub_recipe(lib):
    dressing = lib.ingredient('Honey Mustard', '1 f.oz')
    db.set_ingredient_markers(dressing, [_id('Honey')])
    sub = _recipe_with(lib, dressing, name='House dressing')
    top = lib.recipe('Cobb Salad')
    lib.sql('INSERT INTO Connections (ParentRecipe, ChildRecipe, Quantity, SortOrder) VALUES (?, ?, 1, 1);',
            (top, sub))
    assert db.get_recipe_library_extras()[top]['Markers'] == ['Honey']
    assert 'Vegan' not in db.recipe_print_data(top)['diets']
    assert dict(db.get_recipe_allergen_sources(top, markers=True)) == {'Honey': ['House dressing']}


def test_saving_allergens_keeps_markers_and_back(lib):
    ing = lib.ingredient('Honey Mustard', '1 f.oz')
    mustard = db.create_allergen('Mustard')
    db.set_ingredient_markers(ing, [_id('Honey')])
    db.set_ingredient_allergens(ing, [mustard])
    db.set_ingredient_allergens(ing, [mustard])      # the editor saves both every time
    assert [r['name'] for r in db.get_ingredient_allergens(ing) if r['checked']] == ['Mustard']
    assert [r['name'] for r in db.get_ingredient_allergens(ing, kind='marker') if r['checked']] == ['Honey']
    db.set_ingredient_markers(ing, [])
    assert [r['name'] for r in db.get_ingredient_allergens(ing) if r['checked']] == ['Mustard']


def test_backup_merge_keeps_kind_and_skips_seeded_markers(lib, tmp_path):
    from utilities import backup
    ing = lib.ingredient('Honey Mustard', '1 f.oz')
    agave = db.create_allergen('Agave', kind='marker')
    db.set_ingredient_markers(ing, [agave])
    path = str(tmp_path / 'b.rwbackup')
    backup.create_backup(path, db_path=lib.path, images_dir=str(tmp_path))
    lib.sql('DELETE FROM ingredient_allergens;')
    lib.sql('DELETE FROM Ingredients;')
    lib.sql("DELETE FROM allergens WHERE kind = 'marker';")
    backup.restore_merge(path, db_path=lib.path, images_dir=str(tmp_path),
                         branding_dir=str(tmp_path / 'brand'), safety=False)
    con = sqlite3.connect(lib.path)
    kinds = dict(con.execute('SELECT name, kind FROM allergens;').fetchall())
    con.close()
    assert kinds['Agave'] == 'marker' and kinds['Honey'] == 'marker'
    ing = next(r for r in db.get_ingredient_library() if r['Name'] == 'Honey Mustard')
    assert ing['Markers'] == 'Agave'


def test_merging_a_backup_from_before_markers_adds_none(lib, tmp_path):
    from utilities import backup
    # A backup made before markers existed: no seeded_markers, no markers.
    lib.sql("DELETE FROM app_meta WHERE key = 'seeded_markers';")
    lib.sql("DELETE FROM allergens WHERE kind = 'marker';")
    path = str(tmp_path / 'old.rwbackup')
    backup.create_backup(path, db_path=lib.path, images_dir=str(tmp_path))
    # This library has markers set up (and deleted all of them).
    lib.sql("INSERT INTO app_meta (key, value) VALUES ('seeded_markers', '1');")
    backup.restore_merge(path, db_path=lib.path, images_dir=str(tmp_path),
                         branding_dir=str(tmp_path / 'brand'), safety=False)
    assert db.get_all_allergen_rows('marker') == []


def test_marker_list_on_the_allergens_page(lib):
    from PySide6.QtWidgets import QApplication
    from gui.tabs.allergens_page import AllergensPage
    app = QApplication.instance() or QApplication([])
    page = AllergensPage()
    assert [page.markers.list.item(i).text() for i in range(page.markers.list.count())] == \
        ['Honey', 'Gelatin', 'Alcohol']
    new_id = page.new_marker()
    page.markers.list.currentItem().setText('Agave')
    app.processEvents()
    assert next(r for r in db.get_allergen_usage() if r['id'] == new_id)['kind'] == 'marker'
    # names are unique across allergens and markers
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    page.new_allergen()
    page.list.currentItem().setText('Honey')
    app.processEvents()
    assert 'Honey' not in db.get_all_allergens()
