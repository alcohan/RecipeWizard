import os
import time

from PySide6.QtCore import QSettings, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QMainWindow, QMessageBox,
    QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

import api.usda
import config
import db
import setup
from utilities import backup, sync
from utilities.cloud.remote import AuthRequired, Offline
from gui.dialogs import backup_restore, sync_conflict
from gui.dialogs.about import AboutDialog
from gui.dialogs.bulk_image_assign import BulkImageAssignDialog
from gui.dialogs.ingredient_edit import IngredientEditDialog
from gui.dialogs.ingredient_new import IngredientNewDialog
from gui.dialogs.ingredient_price_edit import IngredientPriceEditDialog
from gui.dialogs.import_purchases import run_import
from gui.dialogs.preferences import PreferencesPage
from gui.dialogs.recipe_create import RecipeCreateDialog
from gui.dialogs.update import UpdateDialog, install_update
from gui.dialogs.template_editor import TemplatesEditor, TemplatesManagerDialog
from gui.models.ingredients_model import IngredientsModel
from gui.printing.print_dialog import CARDS, NUTRITION, SPEC, print_recipes
from gui.models.recipes_model import RecipesModel
from gui.tabs.analytics_tab import AnalyticsTab
from gui.dialogs.tags_manager import TagsPage
from gui.tabs.allergens_page import AllergensPage
from gui.tabs.configure_tab import ConfigureTab, LauncherPage
from gui.tabs.diets_page import DietsPage
from gui.tabs.scenarios_page import ScenariosPage
from gui.tabs.ingredients_tab import IngredientsTab
from gui.tabs.library_health_tab import LibraryHealthTab
from gui.tabs.portion_tools_page import PortionToolsPage
from gui.tabs.print_page import PrintPage
from gui.tabs.recipes_tab import ARCHIVE_ACTION, RecipesTab
from gui.tabs.import_formats_page import ImportFormatsPage
from gui.tabs.suppliers_tab import SuppliersTab
from gui.tabs.vendor_items_page import VendorItemsPage
from gui.services.shared_library import SharedLibraryService
from gui.services.updates import UpdateService
from gui.tabs.shared_library_page import SharedLibraryPage
from gui.widgets.app_header import AppHeader
from gui.widgets.command_palette import CommandPalette
from gui.widgets.status_bar import RecipeWizardStatusBar


POLL_RETRY_S = 4 * 60    # after a failed auto-pull, skip until a later poll


class MainWindow(QMainWindow):
    '''Shell, top to bottom: menu bar, app bar (four places), the
    current place, the status bar.

    Places follow the RecipeWizard Framework canvas: Recipes (pinned
    Library tab + one tab per open recipe), Ingredients, Analytics
    (recipes side by side, with its own compare tray) and Configure (setup and upkeep —
    formats, categories, suppliers, library health, data & backups,
    images, preferences). Ctrl+1-4 switch places; every command lives
    in the menu bar with its shortcut.'''

    _PLACES = ('recipes', 'ingredients', 'analytics', 'configure')

    def __init__(self, progress=None):
        '''`progress(message, fraction)` reports each stage of building
        the window to the startup splash.'''
        super().__init__()
        self._progress = progress or (lambda _message, _fraction: None)
        self.setWindowTitle(config.APPNAME)
        self.resize(1200, 820)
        # Push the user's saved USDA API key into the API client before any
        # USDA-dependent dialog can open. Empty string = use DEMO_KEY fallback.
        api.usda.set_api_key(QSettings().value('usda/apiKey', '', type=str))
        self.shared = SharedLibraryService(self)
        self._build_places()
        self._progress('Setting up menus…', 0.86)
        self._build_menus()
        self._restore_state()
        self.updates = UpdateService(self)
        self.updates.updateAvailable.connect(self._on_update_available)
        self.updates.schedule_startup_check()
        self._close_tabs_state = None     # (open ids, current tab) once tabs closed for quitting
        self._close_after_publish = False
        self._publishing_on_close = False
        self._auto_pull_skip = None       # a version that failed to auto-pull; not retried
        self._conflict_asked = None       # the version last asked about (local changes vs newer)
        self._resolving = False           # the conflict dialog (or what it started) is open
        self._auto_pull_after = 0.0       # monotonic time: after a failed auto-pull, wait for a later poll
        self._held = False                # the library is being replaced or published
        # Held while the library is replaced: the status bar stays live
        # for the progress, but its chips wait.
        self.status_bar.sharedClicked.connect(lambda: None if self._held else self._on_shared_chip())
        self.shared.statusChanged.connect(self._on_shared_status)
        self.shared.editingLost.connect(self._on_shared_editing_lost)
        self.shared.progress.connect(self._on_shared_progress)
        self.shared.busyChanged.connect(self._on_shared_busy)
        self.shared.photosArrived.connect(self._on_shared_photos)
        self._on_shared_status(None)
        self.shared.start_background()

    def _restore_state(self):
        '''Restore window geometry and last-active place from QSettings.
        First launch has no settings — resize() above is the default.'''
        settings = QSettings()
        geom = settings.value('mainWindow/geometry')
        if geom is not None:
            self.restoreGeometry(geom)
        state = settings.value('mainWindow/state')
        if state is not None:
            self.restoreState(state)
        last_place = settings.value('mainWindow/currentPlace', 0)
        try:
            idx = int(last_place)
        except (TypeError, ValueError):
            idx = 0
        if 0 <= idx < self.stack.count():
            self.app_header.set_current(idx)
            self.stack.setCurrentIndex(idx)

        # Reopen the recipe tabs from last session, skipping any recipe
        # that's been deleted since (e.g. by a restore).
        existing = {r['Id'] for r in db.recipe_info()}
        reopen = [rid for rid in _parse_id_list(settings.value('recipes/openTabs', '')) if rid in existing]
        for i, rid in enumerate(reopen):
            self._progress(f'Reopening recipes ({i + 1} of {len(reopen)})…', 0.95 + 0.04 * i / len(reopen))
            self.recipes_tab.open_in_editor(rid)
        tab_idx = settings.value('recipes/currentTab', 0)
        try:
            self.recipes_tab.editor_tabs.setCurrentIndex(int(tab_idx))
        except (TypeError, ValueError):
            pass

        settings.remove('compareTray')    # the retired bottom tray's setting
        # Stored as "hidden" (default off) under a fresh key: the earlier
        # recipes/facetsVisible was written from isVisible() and could
        # record a bogus False, so it's deliberately not read.
        self.recipes_tab.set_facets_visible(
            not settings.value('recipes/facetsHidden', False, type=bool))

    def closeEvent(self, event):
        if self._publishing_on_close:      # closes by itself when the publish ends
            event.ignore()
            return
        if self._held:                     # a pull or merge is replacing the library
            QMessageBox.information(self, 'Shared Library', 'Wait for the shared library to finish.')
            event.ignore()
            return
        # Capture tabs before closing them — the close below empties
        # the strip. Close each tab so unsaved edits get a prompt and
        # cost snapshots stamp; Cancel on any prompt keeps the app open.
        if self._close_tabs_state is None:
            tabs = self.recipes_tab.editor_tabs
            open_ids = tabs.open_recipe_ids()
            current_tab = tabs.currentIndex()
            if not self.recipes_tab.close_all_tabs():
                event.ignore()
                return
            self._close_tabs_state = (open_ids, current_tab)
        # Editing with unpublished changes: offer to publish first. When
        # chosen, the close waits for the publish and comes back here.
        if not self._close_after_publish and self._publish_before_close():
            event.ignore()
            return
        open_ids, current_tab = self._close_tabs_state
        settings = QSettings()
        settings.setValue('mainWindow/geometry', self.saveGeometry())
        settings.setValue('mainWindow/state', self.saveState())
        settings.setValue('mainWindow/currentPlace', self.app_header.current())
        settings.setValue('recipes/openTabs', ','.join(str(i) for i in open_ids))
        settings.setValue('recipes/currentTab', current_tab)
        settings.setValue('recipes/facetsHidden', not self.recipes_tab.facets_visible())
        super().closeEvent(event)

    def _build_places(self):
        '''App bar + stacked places + status bar.
        One place per app-bar slot; indices follow _PLACES. Model refs
        are stashed on self so handlers can call refresh() on them.'''
        self._progress('Loading ingredients…', 0.42)
        self.ingredients_model = IngredientsModel(self)
        self._progress('Loading recipes…', 0.46)
        self.recipes_model = RecipesModel(self)

        self.app_header = AppHeader(self)
        self.stack = QStackedWidget()
        # Workspace backdrop is the Evergreens `bg` token so places
        # inherit a consistent warm off-white, not Qt's OS default.
        self.stack.setAutoFillBackground(True)
        self.stack.setStyleSheet('QStackedWidget { background: #fffaf2; }')
        # A tall place must never grow the window. An Ignored vertical policy drops the
        # pages' minimum-size hints from the layout's sums; the explicit
        # floor keeps a place usable when the window is short.
        self.stack.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)
        self.stack.setMinimumHeight(160)
        self.app_header.placeChanged.connect(self.stack.setCurrentIndex)

        self._progress('Building the recipe library…', 0.5)
        self.app_header.add_place('Recipes')
        self.stack.addWidget(self._recipes_place())
        self._progress('Building Ingredients…', 0.66)
        self.app_header.add_place('Ingredients')
        self.stack.addWidget(self._ingredients_place())
        self._progress('Building Analytics…', 0.69)
        self.app_header.add_place('Analytics')
        self.stack.addWidget(self._analytics_place())
        self._progress('Building Configure…', 0.71)
        self.app_header.add_place('Configure')
        self.stack.addWidget(self._configure_place())
        self._progress('Checking library health…', 0.82)

        self.status_bar = RecipeWizardStatusBar()
        self.status_bar.updateClicked.connect(lambda: None if self._held else self._on_show_update())

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.app_header)
        outer.addWidget(self.stack, stretch=1)
        outer.addWidget(self.status_bar)
        self.setCentralWidget(central)

        # Keep the status bar, Library health, header freshness and the
        # Library tab count in sync with the models.
        for m in (self.ingredients_model, self.recipes_model):
            m.modelReset.connect(self.status_bar.refresh)
            m.modelReset.connect(self.library_health_tab.mark_stale)
            m.modelReset.connect(self._refresh_header_freshness)
            m.modelReset.connect(self._refresh_health_count)
            m.modelReset.connect(self._refresh_configure_counts)
        self.recipes_model.modelReset.connect(self._refresh_library_count)
        # Diet fit counts follow the recipes.
        self.recipes_model.modelReset.connect(lambda: self.diets_page.refresh())
        self.status_bar.refresh()
        self._refresh_header_freshness()
        self._refresh_health_count()
        self._refresh_library_count()
        self._refresh_configure_counts()

    # --- place builders ------------------------------------------------

    def _recipes_place(self):
        tab = RecipesTab(
            source_model=self.recipes_model,
            context_actions=[
                ('Open in tab', self._on_recipe_edit),
                ('Duplicate', lambda r: self._duplicate_recipe(self.recipes_model.id_at_row(r))),
                ('Print nutrition sheet…', lambda r: self._print_recipes([self.recipes_model.id_at_row(r)])),
                ('Print recipe spec…',
                 lambda r: self._print_recipes([self.recipes_model.id_at_row(r)], SPEC)),
                ('Print flash cards…',
                 lambda r: self._print_recipes([self.recipes_model.id_at_row(r)], CARDS)),
                (ARCHIVE_ACTION, None),
                (None, None),
                ('Delete…', self._on_recipe_delete),
            ],
        )
        tab.newRecipeRequested.connect(self._on_new_recipe)
        tab.duplicateRequested.connect(self._duplicate_recipe)
        tab.printRequested.connect(lambda rid: self._print_recipes([rid]))
        # A recipe deleted or saved from its tab changes what the
        # library, gallery and counts show.
        tab.recipeDeletedFromTabs.connect(lambda _rid: self.refresh())
        tabs = tab.editor_tabs
        tabs.recipeSaved.connect(lambda _rid: self.refresh())
        tabs.newTabRequested.connect(self._on_new_recipe)
        tabs.currentEditorChanged.connect(lambda _w: self._sync_recipe_state())
        tabs.dirtyChanged.connect(self._sync_recipe_state)
        self.recipes_tab = tab
        return tab

    def _ingredients_place(self):
        tab = IngredientsTab(
            source_model=self.ingredients_model,
            context_actions=[
                ('Edit…', self._on_ingredient_edit),
                ('New price…', lambda r: self._on_ingredient_new_price(
                    self.ingredients_model.id_at_row(r))),
                (lambda row: 'Restore' if row.get('Archived') else 'Archive	Del',
                 lambda r: self.ingredients_tab.toggle_archived(self.ingredients_model.id_at_row(r))),
                ('Delete', self._on_ingredient_delete),
            ],
        )
        tab.rowActivated.connect(self._on_ingredient_edit)
        tab.newIngredientRequested.connect(self._on_new_ingredient_search)
        tab.newPriceRequested.connect(self._on_ingredient_new_price)
        tab.importRequested.connect(self._on_import_purchases)
        tab.recipeRequested.connect(self._on_recipe_edit_by_id)
        self.ingredients_tab = tab
        return tab

    def _on_ingredient_new_price(self, ingredient_id):
        if IngredientPriceEditDialog(ingredient_id, parent=self).exec() == QDialog.Accepted:
            self.refresh()

    def _on_import_purchases(self):
        '''Ingredients › Import purchases…: the wizard, then everything
        that shows prices catches up (it may also have been undone).'''
        run_import(self)
        self._on_prices_imported()

    def _on_prices_imported(self):
        self.refresh()
        self.vendor_items_page.refresh()
        self.import_formats_page.refresh()
        self.suppliers_page.refresh()
        self._refresh_configure_counts()

    def _analytics_place(self):
        tab = AnalyticsTab(self.recipes_model)
        tab.recipeActivated.connect(self._on_recipe_edit_by_id)
        tab.printRequested.connect(self._print_recipes)
        tab.scenarioSetupRequested.connect(lambda: self._show_configure('scenarios'))
        self.analytics_tab = tab
        return tab

    def _configure_place(self):
        '''Setup and upkeep. Suppliers and Library health are hosted
        inline; the rest open their existing dialogs until they move
        inline in a later slice.'''
        cfg = ConfigureTab()
        cfg.add_group('Menu library')
        self.templates_page = TemplatesEditor()
        cfg.add_section('formats', 'Formats & templates', self.templates_page)
        self.categories_page = TagsPage(
            'Ingredient categories', 'ingredient',
            'Order sets the wedge order. Nutrition and Price set what Library health checks')
        self.categories_page.changed.connect(self._on_config_changed)
        cfg.add_section('categories', 'Ingredient categories', self.categories_page)
        self.allergens_page = AllergensPage()
        self.allergens_page.changed.connect(self._on_config_changed)
        cfg.add_section('allergens', 'Allergens', self.allergens_page)
        self.recipe_tags_page = TagsPage('Recipe tags', 'recipe_tag')
        self.recipe_tags_page.changed.connect(self._on_config_changed)
        cfg.add_section('recipe_tags', 'Recipe tags', self.recipe_tags_page)
        self.diets_page = DietsPage(self.recipes_model)
        self.diets_page.changed.connect(self._on_config_changed)
        cfg.add_section('diets', 'Diets', self.diets_page)
        self.portion_tools_page = PortionToolsPage()
        cfg.add_section('portion_tools', 'Portion tools', self.portion_tools_page)
        self.scenarios_page = ScenariosPage()
        self.scenarios_page.changed.connect(self.analytics_tab.scenarios.mark_stale)
        cfg.add_section('scenarios', 'Scenarios', self.scenarios_page)
        # Template, category and tag edits save as they're made; the
        # Library picks them up when you move on.
        cfg.sectionChanged.connect(self._on_config_section_changed)
        cfg.add_group('Purchasing')
        self.suppliers_page = SuppliersTab()
        self.suppliers_page.changed.connect(self._on_config_changed)
        self.suppliers_page.ingredientRequested.connect(self._edit_ingredient_from_suppliers)
        cfg.add_section('suppliers', 'Suppliers', self.suppliers_page)
        self.vendor_items_page = VendorItemsPage()
        self.vendor_items_page.changed.connect(self._on_prices_imported)
        self.vendor_items_page.importRequested.connect(self._on_import_purchases)
        cfg.add_section('vendor_items', 'Vendor items', self.vendor_items_page)
        self.import_formats_page = ImportFormatsPage()
        self.import_formats_page.changed.connect(self._on_prices_imported)
        self.import_formats_page.importRequested.connect(self._on_import_purchases)
        cfg.add_section('import_formats', 'Import formats & history', self.import_formats_page)
        cfg.add_group('Upkeep')
        self.library_health_tab = LibraryHealthTab(shared=self.shared)
        self.library_health_tab.sharedRequested.connect(lambda: self._show_configure('shared'))
        self.library_health_tab.ingredientRequested.connect(self._on_ingredient_edit_by_id)
        self.library_health_tab.newPriceRequested.connect(self._on_ingredient_new_price)
        self.library_health_tab.changed.connect(self._refresh_health_count)
        cfg.add_section('health', 'Library health', self.library_health_tab)
        cfg.add_section('data', 'Data & backups', LauncherPage(
            'Data & backups',
            '',
            [
                ('Back up now', self._on_backup_now),
                ('Back up to…', self._on_backup_database),
                ('Restore…', self._on_restore_database),
                ('Open data folder', self._on_open_data_folder),
            ],
        ))
        self.shared_page = SharedLibraryPage(self.shared)
        self.shared_page.pullRequested.connect(self._on_shared_pull)
        self.shared_page.publishRequested.connect(self._on_shared_publish)
        cfg.add_section('shared', 'Shared library', self.shared_page)
        cfg.add_section('images', 'Images', LauncherPage(
            'Images',
            '',
            [
                ('Auto-assign images', self._on_auto_assign_images),
                ('Bulk assign…', self._on_bulk_assign_images),
            ],
        ))
        cfg.add_group('App')
        self.preferences_page = PreferencesPage()
        self.preferences_page.changed.connect(self._refresh_configure_counts)
        self.preferences_page.foodCostChanged.connect(self._on_food_cost_target_changed)
        cfg.add_section('preferences', 'Preferences', self.preferences_page)
        self.print_page = PrintPage()
        cfg.add_section('print', 'Print & branding', self.print_page)
        self.configure_tab = cfg
        return cfg

    def _on_config_section_changed(self, key):
        left = getattr(self, '_config_section', None)
        self._config_section = key
        if left in ('formats', 'categories', 'recipe_tags', 'suppliers'):
            self.refresh()
        page = {'formats': None, 'categories': self.categories_page, 'recipe_tags': self.recipe_tags_page,
                'allergens': self.allergens_page, 'diets': self.diets_page,
                'vendor_items': getattr(self, 'vendor_items_page', None),
                'import_formats': getattr(self, 'import_formats_page', None)}.get(key)
        if page is not None:
            page.refresh()
        if key == 'formats':
            self.templates_page._refresh_list()

    def _edit_ingredient_from_suppliers(self, ingredient_id):
        dlg = self._on_ingredient_edit_by_id(ingredient_id)
        if dlg is not None and getattr(dlg, 'modified', False):
            self.suppliers_page.refresh()

    def _on_config_changed(self):
        '''A Configure page saved a change the Library depends on
        (allergens, diet rules): recompute, and let the other pages
        pick it up.'''
        self.refresh()
        sender = self.sender()
        for page in (self.allergens_page, self.diets_page):
            if page is not sender:
                page.refresh()

    # --- shell state ---------------------------------------------------

    def _go_to_place(self, name):
        self.app_header.set_current(self._PLACES.index(name))

    def _on_show_library(self):
        self._go_to_place('recipes')
        self.recipes_tab.show_library()

    def _toggle_facets(self):
        self._on_show_library()
        self.recipes_tab.set_facets_visible(not self.recipes_tab.facets_visible())

    def _refresh_health_count(self):
        try:
            n = db.library_health()['issues']
        except Exception:
            n = 0
        tip = f"{n} thing{'s' if n != 1 else ''} to fix in Library health"
        self.app_header.set_badge(self._PLACES.index('configure'), n, tip)
        self.configure_tab.set_section_alert('health', n, tip)

    def _refresh_configure_counts(self):
        cfg = self.configure_tab
        for key, n in (('formats', len(db.get_tags('recipe'))), ('categories', len(db.get_tags('ingredient'))),
                       ('allergens', len(db.get_all_allergen_rows())), ('recipe_tags', len(db.get_tags('recipe_tag'))),
                       ('diets', len(db.get_diets())), ('suppliers', len(db.get_suppliers()))):
            cfg.set_section_count(key, n)
        flagged = self.vendor_items_page.flagged_count()
        cfg.set_section_count('vendor_items', f'{flagged} flagged' if flagged else '')
        # The nav hints at what Preferences holds, as the canvas does.
        cfg.set_section_count('preferences', 'USDA key' if self.preferences_page.has_key() else 'demo key')

    def _refresh_library_count(self):
        self.recipes_tab.editor_tabs.set_library_count(self.recipes_model.rowCount())

    def _current_editor(self):
        return self.recipes_tab.editor_tabs.current_editor()

    def _sync_recipe_state(self):
        '''Enable recipe-only menu actions when a recipe tab is current,
        and show its unsaved-edit count in the status bar.'''
        editor = self._current_editor()
        for action in getattr(self, '_recipe_actions', ()):
            action.setEnabled(editor is not None)
        self.status_bar.set_unsaved_count(editor.dirty_count() if editor else 0)

    def _with_editor(self, method_name):
        editor = self._current_editor()
        if editor is not None:
            getattr(editor, method_name)()

    def _focus_active_filter(self):
        place = self.stack.currentWidget()
        focus = getattr(place, 'focus_filter', None)
        if callable(focus):
            focus()

    def _on_command_palette(self):
        '''Ctrl+K entry point. Builds a fresh index each time — recipe /
        ingredient lists change often enough that caching would need
        invalidation anyway.'''
        recipes = [(r['Id'], r['Name'], r.get('Status') == 'archived') for r in db.recipe_info()]
        ingredients = [(i['Id'], i['Name'], i.get('status') == 'archived') for i in db.get_ingredients()]
        commands = [
            ('new-recipe', 'New Recipe'),
            ('new-ingredient-usda', 'New Ingredient (USDA Search)'),
            ('new-ingredient-blank', 'New Ingredient (Blank)'),
            ('preferences', 'Open Preferences…'),
            ('backup-now', 'Back Up Library Now'),
            ('backup', 'Back Up Library To…'),
            ('restore', 'Restore Library…'),
            ('open-data-folder', 'Open Data Folder'),
            ('reset-sample', 'Reset With Sample Data…'),
            ('place-recipes', 'Go to Recipes'),
            ('place-library', 'Go to Library'),
            ('place-ingredients', 'Go to Ingredients'),
            ('place-analytics', 'Go to Analytics'),
            ('place-configure', 'Go to Configure'),
            ('formats', 'Formats & Templates'),
            ('scenarios', 'Scenarios'),
            ('suppliers', 'Suppliers'),
            ('import-purchases', 'Import Purchases…'),
            ('vendor-items', 'Vendor Items'),
            ('health', 'Library Health'),
            ('check-updates', 'Check for Updates…'),
            ('about', 'About RecipeWizard'),
        ]
        self._command_handlers = {
            'new-recipe': self._on_new_recipe,
            'new-ingredient-usda': self._on_new_ingredient_search,
            'new-ingredient-blank': self._on_new_ingredient_blank,
            'preferences': self._on_preferences,
            'backup-now': self._on_backup_now,
            'backup': self._on_backup_database,
            'restore': self._on_restore_database,
            'open-data-folder': self._on_open_data_folder,
            'reset-sample': self._on_reset_sample,
            'place-recipes': lambda: self._go_to_place('recipes'),
            'place-library': self._on_show_library,
            'place-ingredients': lambda: self._go_to_place('ingredients'),
            'place-analytics': lambda: self._go_to_place('analytics'),
            'place-configure': lambda: self._go_to_place('configure'),
            'formats': lambda: self._show_configure('formats'),
            'scenarios': lambda: self._show_configure('scenarios'),
            'suppliers': lambda: self._show_configure('suppliers'),
            'import-purchases': self._on_import_purchases,
            'vendor-items': lambda: self._show_configure('vendor_items'),
            'health': lambda: self._show_configure('health'),
            'check-updates': self._on_check_updates,
            'about': self._on_about,
        }
        palette = CommandPalette(recipes, ingredients, commands, parent=self)
        palette.recipeChosen.connect(self._on_recipe_edit_by_id)
        palette.ingredientChosen.connect(self._on_ingredient_edit_by_id)
        palette.commandChosen.connect(self._on_command_chosen)
        palette.exec()

    def _show_configure(self, section):
        self._go_to_place('configure')
        self.configure_tab.show_section(section)

    def _on_command_chosen(self, key):
        handler = self._command_handlers.get(key)
        if handler:
            handler()

    def _on_ingredient_edit_by_id(self, ing_id):
        '''Open the Edit ingredient dialog. Afterwards refresh if it
        changed anything, and open the recipe the user picked under
        "Used in", if they did.'''
        dlg = IngredientEditDialog(ing_id, parent=self)
        dlg.exec()
        if dlg.modified:
            self.refresh()
        if dlg.open_recipe_id is not None:
            self._on_recipe_edit_by_id(dlg.open_recipe_id)
        return dlg

    def _refresh_header_freshness(self):
        '''Push the latest supplier-price date to the app bar's right
        side. Pulled from the same helper the status bar uses so the
        two never disagree.'''
        from gui.widgets.status_bar import _latest_price_date
        d = _latest_price_date()
        self.app_header.set_freshness(
            f'Costed at supplier prices as of {d}' if d else '')

    # --- menus ---------------------------------------------------------

    def _build_menus(self):
        '''File · Edit · View · Recipe · Ingredient · Tools · Help.
        Every command carries its shortcut here; the shortcuts are
        window-wide because they're menu actions.'''
        bar = self.menuBar()

        def add(menu, label, handler, shortcut=None):
            action = menu.addAction(label, handler)
            if shortcut is not None:
                action.setShortcut(shortcut)
            return action

        file_menu = bar.addMenu('&File')
        add(file_menu, '&New Recipe…', self._on_new_recipe, QKeySequence.New)
        add(file_menu, 'New &Ingredient…', self._on_new_ingredient_search, 'Ctrl+Shift+N')
        file_menu.addSeparator()
        save_action = add(file_menu, '&Save Recipe', lambda: self._with_editor('save'),
                          QKeySequence.Save)
        close_action = add(file_menu, '&Close Tab',
                           self.recipes_tab.editor_tabs.close_current)
        # Ctrl+W is owned by the tab strip's own shortcut; showing it
        # here as text keeps the menu honest without a second binding.
        close_action.setText('&Close Tab\tCtrl+W')
        file_menu.addSeparator()
        add(file_menu, 'E&xit', self.close)

        edit_menu = bar.addMenu('&Edit')
        add(edit_menu, '&Go to Anything…', self._on_command_palette, 'Ctrl+K')
        add(edit_menu, '&Filter This List', self._focus_active_filter, QKeySequence.Find)

        view_menu = bar.addMenu('&View')
        for i, name in enumerate(self._PLACES):
            add(view_menu, f'&{name.capitalize()}',
                lambda n=name: self._go_to_place(n), f'Ctrl+{i + 1}')
        add(view_menu, '&Library Tab', self._on_show_library, 'Ctrl+0')
        view_menu.addSeparator()
        add(view_menu, 'Filter &Pane', self._toggle_facets, 'Ctrl+Alt+S')
        view_menu.addSeparator()
        add(view_menu, '&Refresh', self.refresh, 'F5')

        recipe_menu = bar.addMenu('&Recipe')
        add(recipe_menu, '&New Recipe…', self._on_new_recipe)
        add_component = add(recipe_menu, '&Add Component…',
                            lambda: self._with_editor('add_component'), 'Ctrl+Return')
        recipe_menu.addSeparator()
        label_action = add(recipe_menu, 'Nutrition &Label…',
                           lambda: self._with_editor('show_nutrition_label'))
        history_action = add(recipe_menu, '&Cost Over Time',
                             lambda: self._with_editor('show_cost_history'))
        add(recipe_menu, 'Pr&int Nutrition Sheet…', self._on_print_current, 'Ctrl+P')
        add(recipe_menu, 'Print Recipe &Spec…', lambda: self._on_print_current(SPEC), 'Ctrl+Shift+P')
        add(recipe_menu, 'Print &Flash Cards…', lambda: self._on_print_current(CARDS))
        recipe_menu.addSeparator()
        add(recipe_menu, 'D&uplicate Recipe', self._on_duplicate_current, 'Ctrl+D')
        self.archive_action = add(recipe_menu, 'A&rchive Recipe', self._on_toggle_archive_current)
        recipe_menu.aboutToShow.connect(self._sync_archive_action)
        add(recipe_menu, 'Recipe &Tags…', self._on_recipe_tags)
        delete_action = add(recipe_menu, '&Delete Recipe…',
                            lambda: self._with_editor('delete_recipe'))
        self._recipe_actions = (
            save_action, close_action, add_component,
            label_action, history_action, delete_action,
        )

        ingredient_menu = bar.addMenu('&Ingredient')
        add(ingredient_menu, 'New Ingredient (&USDA Search)…', self._on_new_ingredient_search)
        add(ingredient_menu, 'New Ingredient (&Blank)…', self._on_new_ingredient_blank)
        ingredient_menu.addSeparator()
        add(ingredient_menu, '&Import Purchases…', self._on_import_purchases, 'Ctrl+Shift+I')
        add(ingredient_menu, '&Vendor Items', lambda: self._show_configure('vendor_items'))
        ingredient_menu.addSeparator()
        add(ingredient_menu, 'Ingredient &Categories…', self._on_ingredient_tags)

        tools_menu = bar.addMenu('&Tools')
        add(tools_menu, '&Back Up Library Now', self._on_backup_now, 'Ctrl+Shift+B')
        add(tools_menu, 'Back Up &To…', self._on_backup_database)
        add(tools_menu, '&Restore Library…', self._on_restore_database)
        add(tools_menu, '&Open Data Folder', self._on_open_data_folder)
        tools_menu.addSeparator()
        add(tools_menu, 'Refresh &Shared Library', self._on_shared_pull)
        add(tools_menu, '&Publish Shared Library…', self._on_shared_publish)
        tools_menu.addSeparator()
        add(tools_menu, '&Formats && Templates…', lambda: self._show_configure('formats'))
        add(tools_menu, '&Auto-assign Images', self._on_auto_assign_images)
        add(tools_menu, 'Bulk &Assign Images…', self._on_bulk_assign_images)
        tools_menu.addSeparator()
        # MenuRole.PreferencesRole relocates this to the native app-menu
        # slot on macOS; on Windows/Linux it stays here.
        prefs_action = add(tools_menu, '&Preferences…', self._on_preferences)
        prefs_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        tools_menu.addSeparator()
        # Destructive ops live at the bottom so they're physically farther
        # from common actions and harder to hit by accident.
        add(tools_menu, 'Reset &Database…', self._on_reset_clean)
        add(tools_menu, 'Reset With &Sample Data…', self._on_reset_sample)

        help_menu = bar.addMenu('&Help')
        self.update_action = add(help_menu, 'Check for &Updates…', self._on_check_updates)
        help_menu.addSeparator()
        add(help_menu, '&About', self._on_about)

        self._sync_recipe_state()

    # --- refresh ---

    def show_portion_review_if_new(self):
        from gui.dialogs.portion_review import maybe_show_after_upgrade
        if maybe_show_after_upgrade(self):
            self.refresh()

    def refresh(self):
        '''Reset both source models — model-reset signals propagate to
        each place, the custom status bar, and Library Health. No
        explicit "Refreshed" toast; the status bar's live counts are
        feedback enough.'''
        self.ingredients_model.refresh()
        self.recipes_model.refresh()

    # --- ingredient / recipe handlers ---

    def _flash_status(self, msg):
        '''No-op. Previously showed a transient Qt-statusBar toast, but
        the custom status bar doesn't carry transient messages; a
        future "status toast" slot can replace this. Kept as a no-op
        so handler code reads unchanged.'''
        pass

    def _on_ingredient_edit(self, src_row):
        dlg = self._on_ingredient_edit_by_id(self.ingredients_model.id_at_row(src_row))
        self._flash_status(dlg.status_message)

    def _on_ingredient_delete(self, src_row):
        row = self.ingredients_model.row_dict(src_row)
        if QMessageBox.question(
            self, 'Delete', f"Delete {row['Name']}?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            db.delete_ingredient(row['Id'])
        except Exception as exc:
            QMessageBox.warning(self, 'Ingredient In Use', str(exc))
            return
        self.refresh()
        self._flash_status(f"Deleted '{row['Name']}'")

    def _on_new_ingredient_search(self):
        self._new_ingredient(show_usda=True)

    def _on_new_ingredient_blank(self):
        self._new_ingredient(show_usda=False)

    def _new_ingredient(self, show_usda):
        '''The New ingredient dialog saves everything itself (category,
        allergens, first price), so there's no follow-up edit step.'''
        dlg = IngredientNewDialog(parent=self, show_usda=show_usda)
        dlg.exec()
        if dlg.created_ids:
            self.refresh()
            self._flash_status(dlg.status_message)

    def _on_recipe_edit(self, src_row):
        self._on_recipe_edit_by_id(self.recipes_model.id_at_row(src_row))

    def _on_recipe_edit_by_id(self, recipe_id):
        '''Open a recipe for editing. Switches to the Recipes place and
        opens the recipe in a new (or existing) editor tab. Non-modal:
        the user can switch places, open other recipes, etc. while
        this one stays open.'''
        self.app_header.set_current(self._PLACES.index('recipes'))
        self.recipes_tab.open_in_editor(recipe_id)

    def _on_recipe_delete(self, src_row):
        row = self.recipes_model.row_dict(src_row)
        if QMessageBox.question(
            self, 'Delete', f"Delete {row['Name']}?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            db.delete_recipe(row['Id'])
        except Exception as exc:
            QMessageBox.warning(self, 'Recipe In Use', str(exc))
            return
        # Tear down any editor tab bound to the now-gone id before
        # refreshing — otherwise its close_requested would UPDATE
        # against a missing row and Ctrl+Z could push a bogus command.
        self.recipes_tab.handle_recipe_deleted(row['Id'])
        self.refresh()
        self._flash_status(f"Deleted '{row['Name']}'")

    def _on_duplicate_current(self):
        '''Ctrl+D: the recipe in the current tab, or the Library's
        selection.'''
        rid = self.recipes_tab.selected_recipe_id()
        if rid is not None and self.stack.currentWidget() is self.recipes_tab:
            self._duplicate_recipe(rid)

    def _on_print_current(self, kind=NUTRITION):
        '''Ctrl+P (Nutrition Sheet), Ctrl+Shift+P (Recipe Spec): the
        recipe in the current tab, or the Library's selection.'''
        editor = self._current_editor()
        if editor is not None and self.stack.currentWidget() is self.recipes_tab:
            self._print_recipes([editor.recipe_id], kind)
            return
        rid = self.recipes_tab.selected_recipe_id()
        if rid is not None and self.stack.currentWidget() is self.recipes_tab:
            self._print_recipes([rid], kind)

    def _print_recipes(self, recipe_ids, kind=NUTRITION):
        print_recipes(self, [rid for rid in recipe_ids if rid is not None], kind)

    def _sync_archive_action(self):
        editor = self._current_editor()
        if editor is not None:
            archived = editor._archived
        else:
            rid = self.recipes_tab.selected_recipe_id()
            archived = rid is not None and self.recipes_tab.is_archived(rid)
        self.archive_action.setText('&Restore Recipe to Menu' if archived else 'A&rchive Recipe')

    def _on_toggle_archive_current(self):
        '''In a recipe tab, an edit in that tab; on the Library, the
        selection (undoable there with Ctrl+Z).'''
        editor = self._current_editor()
        if editor is not None:
            editor.toggle_archived()
            return
        rid = self.recipes_tab.selected_recipe_id()
        if rid is not None and self.stack.currentWidget() is self.recipes_tab:
            self.recipes_tab.toggle_archived(rid)

    def _duplicate_recipe(self, recipe_id):
        '''Copy the recipe and open the copy in a tab, so it can be
        renamed straight away.'''
        new_id = db.duplicate_recipe(recipe_id)
        self.recipes_tab.select_recipe(new_id)
        self.refresh()
        self._on_recipe_edit_by_id(new_id)
        name = (db.recipe_info(new_id) or {}).get('Name', 'recipe')
        self._flash_status(f"Duplicated as '{name}'")

    def _on_new_recipe(self):
        create_dlg = RecipeCreateDialog(parent=self, edit_templates=self._on_recipe_templates)
        if create_dlg.exec() != QDialog.Accepted or not create_dlg.new_id:
            return
        # Pick up the new row in the recipes model, then open it in a
        # new editor tab (non-modal — user can keep working elsewhere).
        self.refresh()
        self._on_recipe_edit_by_id(create_dlg.new_id)

    # --- functional handlers wired to existing business layer ---

    def _on_open_data_folder(self):
        '''Reveal the per-user data directory (DB + ingredient images) in
        the system file browser. Useful for manual backups or for dropping
        ingredient image files in by hand.'''
        QDesktopServices.openUrl(QUrl.fromLocalFile(config.user_data_dir()))

    def _on_backup_now(self):
        '''Ctrl+Shift+B: a timestamped .rwbackup in the data folder,
        without photos (Back up... asks, for a backup with them). The
        status bar's "Last backup" and Library health's backups card
        both read this folder.'''
        path = os.path.join(backup.default_backup_dir(), backup.timestamped_name())
        if backup_restore.run_backup(self, path, False) is None:
            return False
        self.status_bar.refresh()
        self.library_health_tab.mark_stale()
        return True

    def _on_backup_database(self):
        include_images = backup_restore.ask_backup_options(self)
        if include_images is None:
            return
        # Start in the data folder, where Back Up Now saves and where the
        # status bar and Library health look. A bare file name would open
        # the dialog in the working directory (the project folder when
        # run from source).
        default_path = os.path.join(backup.default_backup_dir(), backup.timestamped_name())
        path, _ = QFileDialog.getSaveFileName(
            self, 'Back Up Library', default_path, f'RecipeWizard backup (*{backup.EXTENSION})',
        )
        if not path:
            return
        if not path.lower().endswith(backup.EXTENSION):
            path += backup.EXTENSION
        if backup_restore.run_backup(self, path, include_images) is None:
            return
        self.status_bar.refresh()
        self.library_health_tab.mark_stale()
        self._flash_status(f'Backed up to {path}')

    def _on_restore_database(self):
        path, _ = QFileDialog.getOpenFileName(
            self, 'Restore Library', backup.default_backup_dir(),
            f'RecipeWizard backups (*{backup.EXTENSION} *.db);;All Files (*)',
        )
        if not path:
            return
        if os.path.abspath(path) == os.path.abspath(config.DATABASE):
            QMessageBox.warning(
                self, 'Restore Library',
                "That's the current library — pick a backup file.",
            )
            return
        try:
            info = backup.read_backup(path)
        except (backup.BackupError, OSError) as exc:
            QMessageBox.warning(self, 'Restore Library', str(exc))
            return
        dlg = backup_restore.RestoreDialog(info, self)
        if dlg.exec() != QDialog.Accepted:
            return
        mode, safety = dlg.mode, dlg.safety
        if mode == 'overwrite' and QMessageBox.warning(
            self, 'Overwrite Library',
            'Replace your whole library with this backup? '
            + ('Your current library is backed up to the data folder first.' if safety
               else 'Your current library will not be backed up.'),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        # The data is about to change under them; open tabs would point
        # at rows that may no longer exist. Close them (with save
        # prompts) first.
        if not self.recipes_tab.close_all_tabs():
            return
        # Both restores run setup.migrateDB(), so older backups come up
        # to date before any query can hit a missing column.
        result = backup_restore.run_restore(self, path, mode, safety)
        if result is None:
            return
        self.library_replaced()
        if mode == 'merge':
            backup_restore.show_merge_summary(self, result)
        else:
            images = f' and {result["images"]} photos' if result['images'] else ''
            saved = (f'\n\nYour previous library was saved as {os.path.basename(result["safety"])} '
                     'in the data folder.' if result['safety'] else '')
            QMessageBox.information(
                self, 'Restore finished',
                f'Restored your library{images} from {os.path.basename(path)}.{saved}',
            )
        self._flash_status(f'Restored from {os.path.basename(path)}')

    def library_replaced(self):
        '''The whole library changed underneath the views (a restore or
        a shared-library pull): reload everything.'''
        self.refresh()
        self.scenarios_page.library_replaced()
        self.status_bar.refresh()
        self.library_health_tab.mark_stale()

    # --- shared library ---------------------------------------------------

    _SHARED_CHIP = {
        # state: (text, attention)
        sync.UP_TO_DATE: ('Shared · Up to date', False),
        sync.BEHIND: ('Newer version · Refresh', True),
        sync.DIVERGED: ('Newer version · Resolve', True),
        sync.EMPTY: ('Shared · Nothing published', False),
        sync.OFFLINE: ('Shared · Offline', False),
        sync.SIGNED_OUT: ('Shared · Sign in', True),
        sync.NO_ACCESS: ('Shared · No access', False),
    }

    def _on_shared_status(self, status):
        if not self.shared.connected:
            self.status_bar.set_shared(None)
            return
        if status is None:
            self.status_bar.set_shared('Shared · Checking…')
            return
        if status.newer_app:
            text, attention = 'Shared · Update RecipeWizard', True
        elif status.state == sync.DIRTY:
            text, attention = (('Unpublished changes · Publish', True) if self.shared.editing
                               else ('Shared · Local changes', False))
        else:
            text, attention = self._SHARED_CHIP.get(status.state, ('Shared', False))
        self.status_bar.set_shared(text, attention)
        if status.newer_app:
            return
        if status.state == sync.BEHIND:
            self._auto_pull(status)
        elif status.state == sync.DIVERGED:
            self._ask_conflict_once(status)

    def _on_shared_progress(self, done, total, text):
        '''Pulls, publishes and photo downloads say how far they are;
        background checks don't, so being offline stays quiet.'''
        if self.shared.busy:
            self.status_bar.set_activity(text, done, total)

    def _on_shared_busy(self, busy):
        if not busy:
            self.status_bar.set_activity(None)

    def _on_shared_photos(self, n):
        '''Photos came in the background: show them, unless a dialog is
        open (they show at the next refresh then).'''
        if QApplication.activeModalWidget() is None and not self._held:
            self.refresh()
        self.status_bar.flash_shared(f"Shared · {n} photo{'s' if n != 1 else ''} downloaded ✓")

    def _ask_conflict_once(self, status):
        '''Ask about local changes vs a newer version once per version,
        when nothing is open; otherwise the chip offers it.'''
        version = (status.published or {}).get('version')
        if (version == self._conflict_asked or self.shared.busy
                or self.recipes_tab.editor_tabs.editors()
                or QApplication.activeModalWidget() is not None):
            return
        self._conflict_asked = version

        def ask():
            if self._resolving or QApplication.activeModalWidget() is not None:
                return                        # already being asked, or something else is open
            if self.shared.busy:              # something started meanwhile: ask next time
                self._conflict_asked = None
            else:
                self._on_shared_conflict()

        QTimer.singleShot(0, ask)

    def _auto_pull(self, status):
        '''A newer version and nothing unpublished here: take it, unless
        something is open that the reload would pull the rug from under
        (a recipe tab or a dialog). Then the chip offers it instead.'''
        version = (status.published or {}).get('version')
        if (self.shared.busy or version == self._auto_pull_skip
                or time.monotonic() < self._auto_pull_after
                or self.recipes_tab.editor_tabs.editors()
                or QApplication.activeModalWidget() is not None):
            return
        before = self._shared_base()

        def pulled(_result, error):
            self._release_for_shared()
            if error is not None:
                self._replaced_anyway(before)
                if isinstance(error, (sync.ChangedHere, Offline, AuthRequired)):
                    # Try again at a later poll, not straight away.
                    self._auto_pull_after = time.monotonic() + POLL_RETRY_S
                else:
                    self._auto_pull_skip = version
                return
            self._auto_pull_skip = None
            self.library_replaced()
            self.status_bar.flash_shared('Shared · Updated ✓')

        if self.shared.pull(pulled, clean_only=True):
            self._hold_for_shared('Shared · Updating…')

    def _on_shared_chip(self):
        status = self.shared.status
        state = status.state if status else None
        if status is not None and status.newer_app:
            self._on_check_updates()
        elif state == sync.BEHIND:
            self._on_shared_pull()
        elif state == sync.DIVERGED:
            self._on_shared_conflict()
        elif state == sync.DIRTY and self.shared.editing:
            self._on_shared_publish()
        else:
            self._show_configure('shared')

    def open_connection_file(self, path):
        '''A .rwshare opened from Explorer: connect on the Shared
        library page, and come to the front.'''
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        self._show_configure('shared')
        self.shared_page.open_path(path)

    def _on_shared_editing_lost(self, record):
        who = record.get('name') or record.get('released_by')
        QMessageBox.information(
            self, 'Shared Library',
            f'{who} took over editing the shared library.' if record.get('upn')
            else 'Editing the shared library was stopped on another computer.')

    def _publish_before_close(self):
        '''Ask to publish unpublished changes before quitting. True when
        a publish was started (the close resumes when it finishes).'''
        svc = self.shared
        if not (svc.connected and svc.editing):
            return False
        try:
            changes = svc.lib.changes()
        except Exception:
            return False
        if not changes:
            return False
        box = QMessageBox(QMessageBox.Question, 'Publish Shared Library',
                          f'Publish your changes to {svc.connection.display_name}?', parent=self)
        box.setInformativeText(changes.summary())
        box.setDetailedText(changes.details())
        publish = box.addButton('Publish', QMessageBox.AcceptRole)
        later = box.addButton('Not now', QMessageBox.RejectRole)
        box.setDefaultButton(later)
        box.setEscapeButton(later)
        box.exec()
        if box.clickedButton() is not publish:
            return False

        def published(_pointer, error):
            self._publishing_on_close = False
            self._release_for_shared()
            if error is not None and QMessageBox.warning(
                    self, 'Publish Shared Library', f'{error}\n\nClose anyway?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                self._close_tabs_state = None    # staying open; the next close starts over
                return
            self._close_after_publish = True
            self.close()

        self._publishing_on_close = True
        self._hold_for_shared('Shared · Publishing…')
        self._when_shared_idle(lambda: svc.publish(published) or published(
            None, sync.SyncError('The shared library is busy.')))
        return True

    def _shared_base(self):
        state = self.shared.state
        return state.base_version if state else None

    def _replaced_anyway(self, before):
        '''After a failed pull or merge: if the library was replaced
        before the failure, the views still need to reload.'''
        if self._shared_base() != before:
            self.library_replaced()

    def _hold_for_shared(self, text):
        '''While the library is being replaced, or published on the way
        out: nothing here may change it.'''
        self._held = True
        self._set_content_enabled(False)
        self.menuBar().setEnabled(False)
        self.status_bar.set_shared(text)

    def _release_for_shared(self):
        self._held = False
        self._set_content_enabled(True)
        self.menuBar().setEnabled(True)

    def _set_content_enabled(self, enabled):
        '''Everything but the status bar, which shows the progress (and
        has nothing that changes the library).'''
        self.app_header.setEnabled(enabled)
        self.stack.setEnabled(enabled)

    def _when_shared_idle(self, fn):
        '''Run fn now, or as soon as the shared library's current call
        (a background check) finishes.'''
        if not self.shared.busy:
            fn()
            return

        def idle(busy):
            if not busy:
                self.shared.busyChanged.disconnect(idle)
                fn()

        self.shared.busyChanged.connect(idle)

    def _shared_ready(self, title):
        '''True when the shared library can be used now; otherwise says
        why (or opens its Configure page) and returns False.'''
        if not self.shared.connected:
            self._show_configure('shared')
            return False
        if self.shared.busy:
            QMessageBox.information(self, title, 'The shared library is busy. Try again in a moment.')
            return False
        return True

    def _shared_unreachable(self, title, status):
        '''Say so and return True when the status means we can't talk
        to the shared library now.'''
        messages = {sync.OFFLINE: "Can't reach the shared library right now.",
                    sync.SIGNED_OUT: 'Sign in to use the shared library.',
                    sync.NO_ACCESS: "You don't have access to this library."}
        if status.state not in messages:
            return False
        QMessageBox.warning(self, title, messages[status.state])
        if status.state == sync.SIGNED_OUT:
            self._show_configure('shared')
        return True

    def _shared_error(self, title, error):
        text = str(error)
        if isinstance(error, sync.NewerApp):
            text += '\n\nHelp › Check for Updates gets the latest version.'
        QMessageBox.warning(self, title, text)

    def _on_shared_pull(self):
        title = 'Refresh Shared Library'
        if not self._shared_ready(title):
            return
        # The data is about to change under any open recipes. Close them
        # (with save prompts) before checking, so edits saved now count
        # as local changes and get asked about.
        if not self.recipes_tab.close_all_tabs():
            return

        def checked(status, error):
            if error is not None:
                return self._shared_error(title, error)
            if self._shared_unreachable(title, status):
                return
            if status.published is None:
                return QMessageBox.information(self, title, 'Nothing has been published yet.')
            if status.newer_app:
                return self._shared_error(title, sync.NewerApp(status.published.get('app_version')))
            if status.state == sync.DIVERGED:
                return self._resolve_conflict(status)
            if status.dirty and QMessageBox.question(
                    self, title,
                    'Replace your local changes with the shared library? Your library is backed up first.',
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                return
            self._pull_now(title)

        self.shared.check(checked)

    def _pull_now(self, title):
        before = self._shared_base()

        def pulled(result, error):
            self._release_for_shared()
            if error is not None:
                self._replaced_anyway(before)
                return self._shared_error(title, error)
            self.library_replaced()
            self.status_bar.flash_shared('Shared · Updated ✓')
            if result and result.get('safety'):
                QMessageBox.information(self, title, 'Updated. Your changes are in the backup '
                                        f'{os.path.basename(result["safety"])}.')

        if self.shared.pull(pulled):
            self._hold_for_shared('Shared · Updating…')

    def _on_shared_conflict(self):
        '''Local changes and a newer version: check again, then ask.'''
        title = 'Shared Library'
        if not self._shared_ready(title):
            return

        def checked(status, error):
            if error is not None:
                return self._shared_error(title, error)
            if self._shared_unreachable(title, status):
                return
            if status.state == sync.DIVERGED:
                self._resolve_conflict(status)
            elif status.state == sync.BEHIND:
                self._on_shared_pull()
            elif status.state == sync.DIRTY and self.shared.editing:
                self._on_shared_publish()

        self.shared.check(checked)

    def _resolve_conflict(self, status):
        title = 'Shared Library'
        if status.newer_app:
            return self._shared_error(title, sync.NewerApp(status.published.get('app_version')))
        if self._resolving:
            return
        self._conflict_asked = (status.published or {}).get('version')
        try:
            changes = self.shared.lib.changes()
        except Exception:
            changes = None
        self._resolving = True
        try:
            choice = sync_conflict.ask(self, status, changes)
        finally:
            self._resolving = False
        if choice is None:
            return
        # Both replace the library: open recipes close first.
        if not self.recipes_tab.close_all_tabs():
            return
        if choice == sync_conflict.THEIRS:
            return self._pull_now(title)

        def planned(plan, error):
            self._release_for_shared()
            if error is not None:
                return self._shared_error(title, error)
            use_mine = sync_conflict.pick_conflicts(self, plan)
            if use_mine is None:
                return
            # A background check may have started while choosing.
            self._when_shared_idle(lambda: self._merge(plan, use_mine))

        if self.shared.plan_merge(planned):
            self._hold_for_shared('Shared · Checking for conflicts…')

    def _merge(self, plan, use_mine):
        title = 'Shared Library'
        before = self._shared_base()

        def merged(result, error):
            self._release_for_shared()
            if isinstance(error, sync.MergeFailed):
                self.library_replaced()         # theirs is here; mine is in the saved backup
            elif error is not None:
                self._replaced_anyway(before)
            if error is not None:
                return self._shared_error(title, error)
            report, saved = result
            self.library_replaced()
            self.status_bar.flash_shared('Shared · Merged ✓')
            editing = self.shared.editing
            if sync_conflict.merged(self, self.shared.connection.display_name, plan, report, use_mine,
                                    saved, editing):
                self.shared.publish(self._published('Publish Shared Library'))

        if self.shared.merge(plan, use_mine, merged):
            self._hold_for_shared('Shared · Merging…')

    def _published(self, title):
        def done(_pointer, error):
            if isinstance(error, (sync.Behind, sync.Conflict)):
                # Someone published in the meantime: back to the choice.
                return self._on_shared_conflict()
            if error is not None:
                return self._shared_error(title, error)
            self.status_bar.flash_shared('Shared · Published ✓')
        return done

    def _on_shared_publish(self):
        title = 'Publish Shared Library'
        if not self._shared_ready(title):
            return
        if not self.shared.editing:
            QMessageBox.information(self, title, 'Start editing to publish.')
            self._show_configure('shared')
            return

        def prepared(pair, error):
            if error is not None:
                return self._shared_error(title, error)
            status, changes = pair
            if self._shared_unreachable(title, status):
                return
            if status.behind and status.dirty:
                return self._resolve_conflict(status)
            if status.behind:
                return QMessageBox.information(
                    self, title, 'Nothing to publish. A newer version is available; Refresh gets it.')
            self._confirm_publish(title, changes)

        self.shared.prepare_publish(prepared)

    def _confirm_publish(self, title, changes):
        unsaved = sum(e.dirty_count() for e in self.recipes_tab.editor_tabs.editors())
        text = (changes.summary() if changes else '') or 'No changes since the last publish.'
        if unsaved:
            text += "\n\nUnsaved edits in open recipes aren't included."
        box = QMessageBox(QMessageBox.Question, title,
                          f'Publish to {self.shared.connection.display_name}?', parent=self)
        box.setInformativeText(text)
        if changes:
            box.setDetailedText(changes.details())
        publish = box.addButton('Publish', QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(QMessageBox.Cancel)
        box.exec()
        if box.clickedButton() is publish:
            self.shared.publish(self._published(title))

    def _on_reset_clean(self):
        confirm = QMessageBox.warning(
            self, 'Reset Database',
            'Erase ALL data and start with an empty database?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        # The data is about to be replaced; open tabs would point at
        # rows that no longer exist. Close them (with save prompts) first.
        if not self.recipes_tab.close_all_tabs():
            return
        setup.initializeDB(includeSampleData=False)
        self.refresh()
        self.scenarios_page.library_replaced()
        self._flash_status('Database reset')

    def _on_reset_sample(self):
        confirm = QMessageBox.warning(
            self, 'Reset With Sample Data',
            'Erase ALL data and reload from the bundled sample data?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return
        # The data is about to be replaced; open tabs would point at
        # rows that no longer exist. Close them (with save prompts) first.
        if not self.recipes_tab.close_all_tabs():
            return
        setup.initializeDB()
        setup.auto_assign_images()
        self.refresh()
        self.scenarios_page.library_replaced()
        self._flash_status('Sample data loaded')

    def _on_auto_assign_images(self):
        counts = setup.auto_assign_images()
        QMessageBox.information(
            self, 'Auto-assign Images',
            f"Assigned: {counts['assigned']}\n"
            f"Ambiguous (skipped): {counts['ambiguous']}\n"
            f"No match: {counts['unmatched']}",
        )
        self.refresh()
        self._flash_status(f"Auto-assigned {counts['assigned']} image(s)")

    def _on_bulk_assign_images(self):
        BulkImageAssignDialog(parent=self).exec()
        self.refresh()

    def _on_ingredient_tags(self):
        self._show_configure('categories')

    def _on_recipe_tags(self):
        self._show_configure('recipe_tags')

    def _on_recipe_templates(self):
        TemplatesManagerDialog(parent=self).exec()
        # Templates affect what wedges and badges show, so a refresh sweeps
        # any edits (e.g. shape changes) back into the home gallery.
        self.refresh()

    def _on_about(self):
        AboutDialog(parent=self, on_check_updates=self._on_check_updates).exec()

    # --- updates ---

    def _on_update_available(self, release):
        '''Quiet notice: a status-bar chip, and the Help menu entry
        names the version. Nothing pops up on its own.'''
        self.status_bar.set_update(release)
        self.update_action.setText(f'&Update Available: {release.tag}…')

    def _on_show_update(self):
        release = self.updates.release
        if release is None:
            return
        dlg = UpdateDialog(release, parent=self)
        if dlg.exec() == QDialog.Accepted and dlg.install:
            install_update(self, release, backup=self._on_backup_now)

    def _on_check_updates(self):
        '''Help › Check for Updates…: always reports back.'''
        if self.updates.release is not None:
            self._on_show_update()
            return
        self.update_action.setEnabled(False)
        self.updates.check_now(self._on_manual_check_result)

    def _on_manual_check_result(self, kind, value):
        self.update_action.setEnabled(True)
        title = 'Check for Updates'
        if kind == 'update':
            self._on_show_update()
        elif kind == 'current':
            QMessageBox.information(
                self, title, f"You're up to date. RecipeWizard v{config.__version__} "
                'is the newest version.')
        else:
            QMessageBox.warning(self, title, f"Couldn't check for updates.\n\n{value}")

    def _on_food_cost_target_changed(self):
        '''The target moved or was switched off: everything that marks
        recipes over it redraws — Library, inspector, Needs review, open
        recipe tabs.'''
        self.refresh()
        for editor in self.recipes_tab.editor_tabs.editors():
            editor._refresh()

    def _on_preferences(self):
        self._show_configure('preferences')


def _parse_id_list(value):
    '''"12,7,30" (QSettings) → [12, 7, 30], skipping junk.'''
    ids = []
    for part in str(value or '').split(','):
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return ids
