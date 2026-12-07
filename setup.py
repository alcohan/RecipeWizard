import json
import os
import re
import sqlite3
import config

IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp')
_token_re = re.compile(r'[a-z0-9]+')
_trailing_id_re = re.compile(r'-\d+$')

def _stem_plural(token):
    '''Strip simple English plural endings so "Carrots" matches "Carrot".'''
    if len(token) > 4 and token.endswith('ies'):
        return token[:-3] + 'y'  # berries -> berry
    if len(token) > 4 and token.endswith('oes'):
        return token[:-2]        # tomatoes -> tomato, potatoes -> potato
    if len(token) > 3 and token.endswith('s') and not token.endswith('ss'):
        return token[:-1]        # carrots -> carrot, peppers -> pepper
    return token

def _normalize_for_match(name):
    '''Normalize a filename or ingredient name into a sorted, stemmed token
    string for matching. Strips extension and a trailing `-NNN` suffix,
    tokenizes on non-alphanumeric, lowercases, applies simple plural stemming,
    drops pure-digit tokens, and sorts the result so word order doesn't matter.'''
    base = os.path.splitext(name)[0]
    base = _trailing_id_re.sub('', base)
    tokens = _token_re.findall(base.lower())
    tokens = [_stem_plural(t) for t in tokens if not t.isdigit()]
    return ' '.join(sorted(tokens))

# def deleteDB():
#     if os.path.exists('builder.db'):
#         os.remove('builder.db')
#         print('builder.db deleted')
#     else:
#         print('builder.db does not exist')

def initializeDB(includeSampleData=True):
    connection = sqlite3.connect(config.DATABASE)
    cursor = connection.cursor()

    for file in ('sql/setup/tables.sql', 'sql/setup/views.sql'):
        print(f'Executing script {file}')
        sql = config.get_resource(file)
        cursor.executescript(sql)

    connection.commit()
    connection.close()

    if includeSampleData:
        # Prefer a locally generated proprietary sample if present, otherwise
        # fall back to the generic seed shipped in the repo. Lets internal
        # users run `tools/generate_sample_data.py --xlsx ...` once to drop a
        # gitignored sampledata.local.sql in place that this file picks up
        # automatically on first init.
        try:
            sql = config.get_resource('sql/setup/sampledata.local.sql')
            print('Loading sample data: sampledata.local.sql (proprietary override)')
        except (FileNotFoundError, OSError):
            sql = config.get_resource('sql/setup/sampledata.sql')
            print('Loading sample data: sampledata.sql (generic)')
        connection = sqlite3.connect(config.DATABASE)
        cursor = connection.cursor()
        cursor.executescript(sql)
        connection.commit()
        connection.close()

    # Run after sample data so any tags the sample inserts (with their own
    # numeric ids) are present first; migrateDB's tag seed is idempotent and
    # only fills in canonical tags that aren't already there by (name, kind).
    migrateDB()

    # A new library has nothing to carry over from portion multipliers,
    # so the one-time review (gui/dialogs/portion_review.py) is skipped.
    connection = sqlite3.connect(config.DATABASE)
    connection.execute("INSERT OR IGNORE INTO app_meta (key, value) VALUES ('portion_review_shown', '1');")
    connection.commit()
    connection.close()

    # Fill in ImageFilename for any ingredient that didn't ship with one —
    # matches by normalized name against files in INGREDIENTS_PATH. Skips
    # rows that already have an image, so it's safe even when the sample
    # data populated images itself.
    auto_assign_images()

    print('Database initialized')

def auto_assign_images():
    '''Match files in INGREDIENTS_PATH to ingredients by normalized name.
    Only fills rows where ImageFilename is NULL or empty. A normalized name
    must map to exactly one file to be assigned (ambiguous matches skipped).
    Returns {'assigned': N, 'ambiguous': N, 'unmatched': N}.'''
    counts = {'assigned': 0, 'ambiguous': 0, 'unmatched': 0}
    if not os.path.isdir(config.INGREDIENTS_PATH):
        return counts

    file_index = {}
    for fname in os.listdir(config.INGREDIENTS_PATH):
        if os.path.splitext(fname)[1].lower() not in IMAGE_EXTENSIONS:
            continue
        file_index.setdefault(_normalize_for_match(fname), []).append(fname)

    connection = sqlite3.connect(config.DATABASE)
    cursor = connection.cursor()
    cursor.execute("SELECT Id, Name FROM Ingredients WHERE ImageFilename IS NULL OR ImageFilename = ''")
    for ingredient_id, name in cursor.fetchall():
        matches = file_index.get(_normalize_for_match(name), [])
        if len(matches) == 1:
            cursor.execute('UPDATE Ingredients SET ImageFilename=? WHERE Id=?', (matches[0], ingredient_id))
            counts['assigned'] += 1
        elif len(matches) > 1:
            counts['ambiguous'] += 1
        else:
            counts['unmatched'] += 1

    connection.commit()
    connection.close()
    return counts

def migrateDB(path=None):
    '''Idempotently bring an existing database up to the current schema.
    `path` defaults to the library; a restore migrates a backup's copy
    before merging it.'''
    connection = sqlite3.connect(path or config.DATABASE)
    cursor = connection.cursor()

    def column_exists(table, column):
        cursor.execute(f"PRAGMA table_info({table})")
        return any(row[1] == column for row in cursor.fetchall())

    if not column_exists('Ingredients', 'ImageFilename'):
        print('Migrating: adding Ingredients.ImageFilename')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN ImageFilename TEXT')

    if not column_exists('Connections', 'SortOrder'):
        print('Migrating: adding Connections.SortOrder')
        cursor.execute('ALTER TABLE Connections ADD COLUMN SortOrder INTEGER')
        # Backfill from rowid order per parent — gives each existing row a
        # stable, distinct SortOrder reflecting the order it was inserted.
        cursor.execute('''
            UPDATE Connections
            SET SortOrder = (
                SELECT COUNT(*)
                FROM Connections c2
                WHERE c2.ParentRecipe = Connections.ParentRecipe
                  AND c2.rowid <= Connections.rowid
            )
        ''')

    if not column_exists('tags', 'kind'):
        print("Migrating: adding tags.kind (existing tags default to 'ingredient')")
        cursor.execute("ALTER TABLE tags ADD COLUMN kind TEXT NOT NULL DEFAULT 'ingredient'")

    if not column_exists('tags', 'color'):
        print('Migrating: adding tags.color')
        cursor.execute('ALTER TABLE tags ADD COLUMN color TEXT')

    if not column_exists('tags', 'shape'):
        print('Migrating: adding tags.shape')
        cursor.execute("ALTER TABLE tags ADD COLUMN shape TEXT NOT NULL DEFAULT 'none'")
        # Backfill canonical recipe-kind tags by name so existing user DBs
        # show the right silhouette right after upgrade (the user can change
        # them later in the Tags Manager).
        for tag_name, shape in _CANONICAL_RECIPE_SHAPES.items():
            cursor.execute(
                "UPDATE tags SET shape=? WHERE name=? AND kind='recipe';",
                (shape, tag_name),
            )

    if not column_exists('Connections', 'from_template_tag_id'):
        print('Migrating: adding Connections.from_template_tag_id')
        cursor.execute('ALTER TABLE Connections ADD COLUMN from_template_tag_id INTEGER')

    def table_exists(table):
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
        return cursor.fetchone() is not None

    if not table_exists('tag_components'):
        print('Migrating: creating tag_components')
        cursor.execute('''
            CREATE TABLE tag_components (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              tag_id INTEGER NOT NULL,
              child_recipe INTEGER,
              child_ingredient INTEGER,
              quantity FLOAT NOT NULL DEFAULT 1,
              FOREIGN KEY (tag_id) REFERENCES tags(id)
            )
        ''')

    # Category multipliers were replaced by portion rules (below). Their
    # effect was already part of each recipe's stored quantities, so the
    # table just goes. (An older app version recreates it empty.)
    if table_exists('tag_category_multipliers'):
        print('Migrating: removing tag_category_multipliers (replaced by portion rules)')
        cursor.execute('DROP TABLE tag_category_multipliers;')

    # Portion rules (utilities/portions.py) replace the category
    # multipliers: a format sizes a category by rule, and a Connections
    # row follows it when portion_share is set (NULL = pinned).
    if not column_exists('Connections', 'portion_share'):
        print('Migrating: adding Connections.portion_share')
        cursor.execute('ALTER TABLE Connections ADD COLUMN portion_share FLOAT')
    if not table_exists('tag_portion_rules'):
        print('Migrating: creating tag_portion_rules')
        cursor.execute('''
            CREATE TABLE tag_portion_rules (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              tag_id INTEGER NOT NULL,
              category_tag_id INTEGER NOT NULL,
              mode TEXT NOT NULL,
              amount REAL NOT NULL,
              measure TEXT NOT NULL,
              UNIQUE (tag_id, category_tag_id),
              FOREIGN KEY (tag_id) REFERENCES tags(id),
              FOREIGN KEY (category_tag_id) REFERENCES tags(id)
            )
        ''')

    # Seed the canonical tag set if the user's DB doesn't have it yet. Only
    # inserts a missing tag by (name, kind) — won't clobber any user-created
    # tags or rename ones they've kept.
    for name, kind, color, shape in _DEFAULT_TAGS:
        cursor.execute(
            "SELECT id FROM tags WHERE name=? AND kind=?", (name, kind),
        )
        if cursor.fetchone() is None:
            cursor.execute(
                'INSERT INTO tags (name, kind, color, shape) VALUES (?, ?, ?, ?);',
                (name, kind, color, shape),
            )

    # Backfill missing colors so badges always have a color to paint with.
    cursor.execute("UPDATE tags SET color = ? WHERE color IS NULL OR color = ''", ('#64748b',))

    # Palette alignment: bring canonical ingredient-category colors into
    # the current design values. We migrate only when the user's current
    # color still matches one of the known auto-seeded values (case-
    # insensitive) — anything else is a user customization and stays.
    for name, old_hexes, new_hex in _PALETTE_MIGRATIONS:
        placeholders = ','.join('?' for _ in old_hexes)
        cursor.execute(
            f"UPDATE tags SET color = ?"
            f" WHERE kind = 'ingredient' AND name = ?"
            f"   AND lower(color) IN ({placeholders})",
            [new_hex, name] + [h.lower() for h in old_hexes],
        )

    # updated_at on Ingredients and Recipes powers the home tab's
    # "recently edited" strip. SQLite's ALTER TABLE ADD COLUMN forbids
    # a non-constant default expression, so the migrated column is
    # nullable with no default; existing rows get backfilled, and
    # future INSERTs go through create_ingredient.sql/create_recipe.sql
    # which set datetime('now') explicitly.
    if not column_exists('Ingredients', 'updated_at'):
        print('Migrating: adding Ingredients.updated_at')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN updated_at TEXT')
        cursor.execute("UPDATE Ingredients SET updated_at = datetime('now') WHERE updated_at IS NULL")
    if not column_exists('Recipes', 'updated_at'):
        print('Migrating: adding Recipes.updated_at')
        cursor.execute('ALTER TABLE Recipes ADD COLUMN updated_at TEXT')
        cursor.execute("UPDATE Recipes SET updated_at = datetime('now') WHERE updated_at IS NULL")

    # menu_price powers food-cost %. Nullable: a recipe without a menu
    # price just skips the food-cost display and the "on the menu" chip.
    if not column_exists('Recipes', 'menu_price'):
        print('Migrating: adding Recipes.menu_price')
        cursor.execute('ALTER TABLE Recipes ADD COLUMN menu_price NUMERIC')

    # cost_snapshot powers the "prices changed since you last looked"
    # badge: the editor stamps a snapshot on close, and anywhere a
    # recipe is listed we compare its live cost to that snapshot. Both
    # columns are nullable — recipes you've never opened in the new
    # editor just don't show the badge.
    if not column_exists('Recipes', 'cost_snapshot'):
        print('Migrating: adding Recipes.cost_snapshot + cost_snapshot_at')
        cursor.execute('ALTER TABLE Recipes ADD COLUMN cost_snapshot NUMERIC')
        cursor.execute('ALTER TABLE Recipes ADD COLUMN cost_snapshot_at TEXT')

    # status: 'active' (on the menu) or 'archived' (kept, but hidden from
    # the Library by default and left out of analytics). Lifecycle state,
    # not a tag: the app depends on it, so the user can't rename it away.
    if not column_exists('Recipes', 'status'):
        print('Migrating: adding Recipes.status')
        cursor.execute("ALTER TABLE Recipes ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")

    # Library health: each ingredient category says whether its items
    # need nutrition and a price (Packaging doesn't need nutrition), an
    # ingredient can be confirmed as really having 0 calories, and a
    # price can be marked checked without adding a new price entry.
    if not column_exists('tags', 'needs_nutrition'):
        print('Migrating: adding tags.needs_nutrition / needs_price')
        cursor.execute('ALTER TABLE tags ADD COLUMN needs_nutrition INTEGER NOT NULL DEFAULT 1')
        cursor.execute('ALTER TABLE tags ADD COLUMN needs_price INTEGER NOT NULL DEFAULT 1')
        cursor.execute("UPDATE tags SET needs_nutrition = 0 WHERE kind = 'ingredient' AND lower(name) = 'packaging';")
    if not column_exists('Ingredients', 'nutrition_confirmed'):
        print('Migrating: adding Ingredients.nutrition_confirmed / price_checked')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN nutrition_confirmed INTEGER NOT NULL DEFAULT 0')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN price_checked TEXT')

    # Per-gram storage (see _per_gram_triggers). basis is 'g' for an
    # ingredient portioned by weight, 'each' for eggs, avocados, lemon
    # wedges and packaging; NULL until _fill_basis decides.
    if not column_exists('Ingredients', 'basis'):
        print('Migrating: adding per-gram nutrition and prices')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN basis TEXT')
        for col in NUTRITION:
            cursor.execute(f'ALTER TABLE Ingredients ADD COLUMN {col}_g REAL')
        cursor.execute('ALTER TABLE ingredient_prices ADD COLUMN grams_per_case REAL')

    # Trigger set is rebuilt on every migration so changes to the bump
    # logic propagate without bespoke migration steps. The WHEN guard on
    # the row-self-update triggers prevents infinite recursion.
    # Ingredients archive like recipes: 'active' or 'archived' (kept and
    # still used by recipes, but hidden from the library and pickers).
    if not column_exists('Ingredients', 'status'):
        print('Migrating: adding Ingredients.status')
        cursor.execute("ALTER TABLE Ingredients ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")

    cursor.executescript('''
        DROP TRIGGER IF EXISTS ingredients_bump_updated_at;
        -- Library health's "0 is right" and "Still right" aren't edits,
        -- and neither is archiving or restoring.
        CREATE TRIGGER ingredients_bump_updated_at AFTER UPDATE ON Ingredients
        WHEN NEW.updated_at = OLD.updated_at
          AND NOT (NEW.nutrition_confirmed IS NOT OLD.nutrition_confirmed
                   OR NEW.price_checked IS NOT OLD.price_checked
                   OR NEW.status IS NOT OLD.status)
        BEGIN
          UPDATE Ingredients SET updated_at = datetime('now') WHERE Id = NEW.Id;
        END;

        -- Snapshot writes (cost_snapshot / cost_snapshot_at after an
        -- editor save) and archiving / restoring shouldn't count as "the
        -- user edited this recipe", so we skip the bump for those.
        DROP TRIGGER IF EXISTS recipes_bump_updated_at;
        CREATE TRIGGER recipes_bump_updated_at AFTER UPDATE ON Recipes
        WHEN NEW.updated_at = OLD.updated_at
          AND NOT (NEW.cost_snapshot IS NOT OLD.cost_snapshot
                   OR NEW.cost_snapshot_at IS NOT OLD.cost_snapshot_at
                   OR NEW.status IS NOT OLD.status)
        BEGIN
          UPDATE Recipes SET updated_at = datetime('now') WHERE Id = NEW.Id;
        END;

        DROP TRIGGER IF EXISTS connections_bump_recipe_after_insert;
        CREATE TRIGGER connections_bump_recipe_after_insert AFTER INSERT ON Connections
        BEGIN
          UPDATE Recipes SET updated_at = datetime('now') WHERE Id = NEW.ParentRecipe;
        END;

        DROP TRIGGER IF EXISTS connections_bump_recipe_after_update;
        CREATE TRIGGER connections_bump_recipe_after_update AFTER UPDATE ON Connections
        BEGIN
          UPDATE Recipes SET updated_at = datetime('now') WHERE Id = NEW.ParentRecipe;
        END;

        DROP TRIGGER IF EXISTS connections_bump_recipe_after_delete;
        CREATE TRIGGER connections_bump_recipe_after_delete AFTER DELETE ON Connections
        BEGIN
          UPDATE Recipes SET updated_at = datetime('now') WHERE Id = OLD.ParentRecipe;
        END;
    ''')

    # Repair fallout from the recipes-in-templates bug: an earlier version
    # of the templates editor let the user pick a sub-recipe in the
    # "+ Add Item" dialog. Adding a recipe that was itself tagged with the
    # template produced a self-referential Connections row when the
    # template was reconciled, and the recursive CTE in
    # RecipesWithNutrition hangs forever on that cycle. Two-step repair:
    # Templates may hold sub-recipes again (a packaging kit), but never
    # one that is the format or contains one: drop any such item (and any
    # whose recipe is gone).
    cursor.execute('SELECT id, tag_id, child_recipe FROM tag_components WHERE child_recipe IS NOT NULL;')
    bad_components = []
    for comp_id, tag_id, child in cursor.fetchall():
        cursor.execute('''
            WITH RECURSIVE up(id) AS (
                SELECT recipe_id FROM recipe_tags_mapping WHERE tag_id = ?
                UNION
                SELECT c.ParentRecipe FROM Connections c JOIN up ON c.ChildRecipe = up.id
            )
            SELECT 1 FROM up WHERE id = ?
            UNION ALL SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM Recipes WHERE Id = ?);''', (tag_id, child, child))
        if cursor.fetchone() is not None:
            bad_components.append(comp_id)
    if bad_components:
        print(f'Migrating: removing {len(bad_components)} looping or dangling template sub-recipe item(s)')
        cursor.executemany('DELETE FROM tag_components WHERE id = ?;', [(i,) for i in bad_components])
    cursor.execute(
        'SELECT COUNT(*) FROM Connections WHERE ParentRecipe = ChildRecipe;'
    )
    self_refs = cursor.fetchone()[0]
    if self_refs:
        print(f'Migrating: removing {self_refs} self-referential Connections row(s)')
        cursor.execute('DELETE FROM Connections WHERE ParentRecipe = ChildRecipe;')

    # One-time markers for seeds the user may later delete on purpose
    # (seeding by name, like the canonical tags above, would bring them
    # back on every launch).
    cursor.execute('CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT);')

    # Recipe tags (kind 'recipe_tag'): user-configurable labels such as
    # Core / Seasonal / Archived, many per recipe, separate from the one
    # format tag (kind 'recipe'). Seeded once.
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_recipe_tags';")
    if cursor.fetchone() is None:
        cursor.execute("SELECT COUNT(*) FROM tags WHERE kind = 'recipe_tag';")
        if cursor.fetchone()[0] == 0:
            print('Migrating: adding default recipe tags')
            for order, (name, color) in enumerate(_DEFAULT_RECIPE_TAGS, start=1):
                cursor.execute(
                    "INSERT INTO tags (name, kind, color, shape, sortOrder) VALUES (?, 'recipe_tag', ?, 'none', ?);",
                    (name, color, order),
                )
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_recipe_tags', '1');")

    # Saved views: named Library filter states (the filter pane's state()
    # as JSON). Kept with the library, so they travel with backups.
    cursor.execute('''CREATE TABLE IF NOT EXISTS saved_views (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        state TEXT NOT NULL,
        sortOrder INTEGER
    );''')

    # Saved comparisons: named Analytics sets (recipe ids in tray order,
    # plus the metric / per / values settings), as JSON.
    cursor.execute('''CREATE TABLE IF NOT EXISTS saved_comparisons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        recipe_ids TEXT NOT NULL,
        settings TEXT NOT NULL,
        sortOrder INTEGER
    );''')

    # Diet markers: an allergens row with kind 'marker' (Honey, Gelatin…)
    # is tagged on ingredients like an allergen but only diet rules read
    # it (RecipeMarkers); it's never printed or listed as an allergen.
    if not column_exists('allergens', 'kind'):
        print('Migrating: adding allergens.kind (diet markers)')
        cursor.execute("ALTER TABLE allergens ADD COLUMN kind TEXT NOT NULL DEFAULT 'allergen'")
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_markers';")
    if cursor.fetchone() is None:
        from utilities.diets import DEFAULT_MARKERS
        print('Migrating: adding default diet markers')
        for name in DEFAULT_MARKERS:
            cursor.execute("INSERT INTO allergens (name, sortOrder, kind)"
                           " SELECT ?, (SELECT COALESCE(MAX(sortOrder), 0) + 1 FROM allergens), 'marker'"
                           " WHERE NOT EXISTS (SELECT 1 FROM allergens WHERE lower(name) = lower(?));",
                           (name, name))
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_markers', '1');")

    # Diet rules (Configure › Diets): a diet excludes recipes with any of
    # its allergens and/or needs a nutrient per serving at least / at most
    # an amount. `key` is what saved views store. Seeded once from
    # utilities.diets.DEFAULT_DIETS, so deleted diets stay deleted.
    cursor.execute('''CREATE TABLE IF NOT EXISTS diets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        nutrient TEXT,
        op TEXT NOT NULL DEFAULT 'min',
        amount REAL,
        sortOrder INTEGER
    );''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS diet_allergens (
        diet_id INTEGER NOT NULL,
        allergen_id INTEGER NOT NULL,
        PRIMARY KEY (diet_id, allergen_id)
    );''')
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_diets';")
    if cursor.fetchone() is None:
        from utilities.diets import DEFAULT_DIETS
        cursor.execute('SELECT COUNT(*) FROM diets;')
        if cursor.fetchone()[0] == 0:
            print('Migrating: adding default diets')
            for order, (key, name, excluded, nutrient, op, amount) in enumerate(DEFAULT_DIETS, start=1):
                cursor.execute('INSERT INTO diets (key, name, nutrient, op, amount, sortOrder)'
                               ' VALUES (?, ?, ?, ?, ?, ?);', (key, name, nutrient, op, amount, order))
                diet_id = cursor.lastrowid
                for allergen in excluded:
                    cursor.execute('INSERT OR IGNORE INTO diet_allergens (diet_id, allergen_id)'
                                   ' SELECT ?, id FROM allergens WHERE lower(name) = lower(?);',
                                   (diet_id, allergen))
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_diets', '1');")

    # Purchase imports (Ingredients › Import purchases…): import formats
    # say which column is which; vendor items map an invoice line's item
    # to an ingredient with a case yield; each import is a batch whose
    # per-day totals are kept so it can be undone or re-priced.
    cursor.execute('''CREATE TABLE IF NOT EXISTS import_formats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        settings TEXT NOT NULL
    );''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS vendor_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vendor_key TEXT NOT NULL UNIQUE,
        vendor_name TEXT,
        item_code TEXT,
        description TEXT,
        pack_size TEXT,
        inventory_item TEXT,
        gl_code TEXT,
        status TEXT NOT NULL DEFAULT 'new',
        ingredient_id INTEGER,
        case_qty REAL,
        case_unit TEXT,
        yield_pct REAL NOT NULL DEFAULT 100,
        portions_per_each REAL,
        notes TEXT,
        last_case_price REAL,
        last_seen TEXT,
        updated_at TEXT
    );''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS import_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        imported_at TEXT NOT NULL,
        file_name TEXT,
        format_id INTEGER,
        date_from TEXT,
        date_to TEXT,
        settings TEXT
    );''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS import_lines (
        batch_id INTEGER NOT NULL,
        vendor_item_id INTEGER NOT NULL,
        purchase_date TEXT NOT NULL,
        quantity REAL NOT NULL,
        amount REAL NOT NULL,
        line_count INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (batch_id, vendor_item_id, purchase_date)
    );''')
    if not column_exists('ingredient_prices', 'import_batch_id'):
        print('Migrating: adding ingredient_prices.import_batch_id')
        cursor.execute('ALTER TABLE ingredient_prices ADD COLUMN import_batch_id INTEGER')
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_import_format';")
    if cursor.fetchone() is None:
        from utilities.purchase_import import BUILTIN_FORMAT_NAME, builtin_format_settings
        cursor.execute('SELECT COUNT(*) FROM import_formats;')
        if cursor.fetchone()[0] == 0:
            print('Migrating: adding the built-in purchase history import format')
            cursor.execute('INSERT INTO import_formats (name, settings) VALUES (?, ?);',
                           (BUILTIN_FORMAT_NAME, json.dumps(builtin_format_settings())))
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_import_format', '1');")

    # Portion rules: seed the default rules once, then (also once) let
    # every row that already sits at its format's standard follow the
    # rule. Neither step changes a quantity; rows that differ from the
    # standard stay pinned for the user to review.
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_portion_rules';")
    if cursor.fetchone() is None:
        added = _seed_portion_rules(cursor)
        if added:
            print(f'Migrating: adding {added} default portion rule(s)')
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_portion_rules', '1');")
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'adopted_portion_rules';")
    if cursor.fetchone() is None:
        adopted = adopt_matching_portions(cursor)
        if adopted:
            print(f'Migrating: {adopted} recipe row(s) now follow their format portion rules')
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('adopted_portion_rules', '1');")

    # Portion tools (Configure › Portion tools): the scoops, bottles and
    # tongs an ingredient's Portion text names. Sized tools let a recipe
    # page print "1 Grey" for half of an "8 f.oz / 2 x grey" unit; the
    # family keeps a slotted Red from turning into a plain one. An
    # ingredient links to a tool by its Portion text (case-insensitive).
    cursor.execute('''CREATE TABLE IF NOT EXISTS portion_tools (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        family TEXT NOT NULL DEFAULT '',
        size_floz REAL,
        color TEXT,
        pattern TEXT NOT NULL DEFAULT 'solid',
        sortOrder INTEGER
    );''')
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'seeded_portion_tools';")
    if cursor.fetchone() is None:
        cursor.execute('SELECT COUNT(*) FROM portion_tools;')
        if cursor.fetchone()[0] == 0:
            print('Migrating: adding default portion tools')
            for order, (name, family, size, color, pattern) in enumerate(_DEFAULT_PORTION_TOOLS, start=1):
                cursor.execute('INSERT INTO portion_tools (name, family, size_floz, color, pattern, sortOrder)'
                               ' VALUES (?, ?, ?, ?, ?, ?);', (name, family, size, color, pattern, order))
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('seeded_portion_tools', '1');")

    # Facility allergens: an ingredient's allergen can be a "made in a
    # facility that also handles" warning instead of an ingredient it
    # contains. RecipeAllergens counts contained ones only;
    # RecipeFacilityAllergens has the warnings. A diet that's strict
    # (the default) counts both.
    if table_exists('ingredient_allergens') and not column_exists('ingredient_allergens', 'facility'):
        print('Migrating: adding ingredient_allergens.facility')
        cursor.execute('ALTER TABLE ingredient_allergens ADD COLUMN facility INTEGER NOT NULL DEFAULT 0')
    if not column_exists('diets', 'strict'):
        print('Migrating: adding diets.strict')
        cursor.execute('ALTER TABLE diets ADD COLUMN strict INTEGER NOT NULL DEFAULT 1')
    if table_exists('ingredient_allergens'):
        cursor.executescript('''DROP VIEW IF EXISTS RecipeAllergens;
CREATE VIEW RecipeAllergens AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id AND COALESCE(ia.facility, 0) = 0
JOIN allergens a ON ia.allergen_id = a.id AND COALESCE(a.kind, 'allergen') = 'allergen';

-- "Made in a facility that also handles": allergens some ingredient in
-- the tree is flagged facility for, and nothing in the tree contains.
DROP VIEW IF EXISTS RecipeFacilityAllergens;
CREATE VIEW RecipeFacilityAllergens AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id AND ia.facility = 1
JOIN allergens a ON ia.allergen_id = a.id AND COALESCE(a.kind, 'allergen') = 'allergen'
WHERE NOT EXISTS (SELECT 1 FROM RecipeAllergens ra
                  WHERE ra.recipe_id = rx.recipe_id AND ra.allergen_id = ia.allergen_id);

-- Diet markers (Honey, Gelatin…) in a recipe's tree: read by diet rules
-- only, never shown as allergens.
DROP VIEW IF EXISTS RecipeMarkers;
CREATE VIEW RecipeMarkers AS
SELECT DISTINCT rx.recipe_id, ia.allergen_id, a.name
FROM recipe_ingredients_expanded rx
JOIN ingredient_allergens ia ON rx.ingredient_id = ia.ingredient_id
JOIN allergens a ON ia.allergen_id = a.id AND a.kind = 'marker';''')

    # The ingredients list from a product's package label, printed under
    # the ingredient on recipe pages.
    if not column_exists('Ingredients', 'statement'):
        print('Migrating: adding Ingredients.statement')
        cursor.execute('ALTER TABLE Ingredients ADD COLUMN statement TEXT')

    # A recipe's photo (a file in config.RECIPE_IMAGES_PATH), shown in
    # place of its wedge.
    if not column_exists('Recipes', 'ImageFilename'):
        print('Migrating: adding Recipes.ImageFilename')
        cursor.execute('ALTER TABLE Recipes ADD COLUMN ImageFilename TEXT')

    # Branding on printed recipe pages (Configure › Print & branding):
    # accent color, header and footer text. The logo is a file in the
    # data folder (config.BRANDING_PATH), backed up with the photos.
    cursor.execute('''CREATE TABLE IF NOT EXISTS print_branding (
        key TEXT PRIMARY KEY,
        value TEXT,
        data BLOB
    );''')

    # Archived used to be a recipe tag; it's Recipes.status now. Once:
    # recipes tagged Archived become archived, and the tag goes away.
    cursor.execute("SELECT 1 FROM app_meta WHERE key = 'archived_tag_to_status';")
    if cursor.fetchone() is None:
        cursor.execute("SELECT id FROM tags WHERE kind = 'recipe_tag' AND lower(name) = 'archived';")
        for (tag_id,) in cursor.fetchall():
            print('Migrating: Archived recipe tag -> Recipes.status')
            cursor.execute("UPDATE Recipes SET status = 'archived' WHERE Id IN"
                           ' (SELECT recipe_id FROM recipe_tags_mapping WHERE tag_id = ?);', (tag_id,))
            cursor.execute('DELETE FROM recipe_tags_mapping WHERE tag_id = ?;', (tag_id,))
            cursor.execute('DELETE FROM tags WHERE id = ?;', (tag_id,))
        cursor.execute("INSERT INTO app_meta (key, value) VALUES ('archived_tag_to_status', '1');")

    # Per-recipe print settings (the recipe's Print view): a title for
    # the main Nutrition Facts panel (NULL: automatic) and which
    # components get a panel of their own. A card row overrides the
    # default (an ingredient in a card category, like Dressing).
    if not column_exists('Recipes', 'print_title'):
        cursor.execute('ALTER TABLE Recipes ADD COLUMN print_title TEXT')
    cursor.executescript('''
        CREATE TABLE IF NOT EXISTS recipe_print_cards (
            recipe_id INTEGER NOT NULL,
            kind TEXT NOT NULL,          -- 'ingredient' or 'recipe'
            child_id INTEGER NOT NULL,
            shown INTEGER NOT NULL,
            PRIMARY KEY (recipe_id, kind, child_id)
        );
        CREATE TRIGGER IF NOT EXISTS recipe_print_cards_recipe_deleted AFTER DELETE ON Recipes BEGIN
            DELETE FROM recipe_print_cards WHERE recipe_id = OLD.Id
                OR (kind = 'recipe' AND child_id = OLD.Id);
        END;
        CREATE TRIGGER IF NOT EXISTS recipe_print_cards_ingredient_deleted AFTER DELETE ON Ingredients BEGIN
            DELETE FROM recipe_print_cards WHERE kind = 'ingredient' AND child_id = OLD.Id;
        END;
    ''')

    # Scenarios (Analytics › Scenarios): what-if layers over the baseline,
    # like an airport store's packaging or take-out vs in-store. Read
    # only by utilities/scenarios.py, which never writes recipe data.
    cursor.executescript(SCENARIO_TABLES)

    cursor.execute('''CREATE TRIGGER IF NOT EXISTS tag_components_recipe_deleted AFTER DELETE ON Recipes BEGIN
        DELETE FROM tag_components WHERE child_recipe = OLD.Id;
    END;''')

    # A blank nutrition field used to be saved as '' rather than NULL,
    # which reads as text where a number is expected.
    for col in ('Calories', 'TTLFatGrams', 'SatFatGrams', 'CholesterolMilligrams', 'SodiumMilligrams',
                'CarbGrams', 'FiberGrams', 'SugarGrams', 'ProteinGrams'):
        cursor.execute(f"UPDATE Ingredients SET {col} = NULL WHERE typeof({col}) = 'text' AND trim({col}) = ''")

    if not column_exists('vendor_items', 'grams_per_each'):
        cursor.execute('ALTER TABLE vendor_items ADD COLUMN grams_per_each REAL')
    cursor.executescript(_per_gram_triggers())
    _fill_basis(cursor)

    connection.commit()
    connection.close()


SCENARIO_TABLES = '''
    CREATE TABLE IF NOT EXISTS scenarios (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        sortOrder INTEGER
    );
    -- One change to one format's assumptions (format_tag_id NULL: every
    -- recipe). action:
    --   'substitute'   from_ingredient -> to_ingredient, quantity = ratio
    --                  of the replaced amount (NULL: same amount)
    --   'add'          to_ingredient x quantity, like a template item
    --   'remove'       from_ingredient
    --   'price_adjust' menu price + amount ($)
    CREATE TABLE IF NOT EXISTS scenario_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scenario_id INTEGER NOT NULL,
        format_tag_id INTEGER,
        action TEXT NOT NULL,
        from_ingredient INTEGER,
        to_ingredient INTEGER,
        quantity REAL,
        amount REAL,
        sortOrder INTEGER
    );
    -- Recipes with this tag (a format or a recipe tag) skip the rule, or
    -- with rule_id NULL are left out of the scenario.
    CREATE TABLE IF NOT EXISTS scenario_exclusions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scenario_id INTEGER NOT NULL,
        rule_id INTEGER,
        tag_id INTEGER NOT NULL
    );
    -- A recipe's menu price in the scenario; wins over price_adjust.
    CREATE TABLE IF NOT EXISTS scenario_prices (
        scenario_id INTEGER NOT NULL,
        recipe_id INTEGER NOT NULL,
        menu_price NUMERIC NOT NULL,
        PRIMARY KEY (scenario_id, recipe_id)
    );
    CREATE TRIGGER IF NOT EXISTS scenarios_deleted AFTER DELETE ON scenarios BEGIN
        DELETE FROM scenario_rules WHERE scenario_id = OLD.id;
        DELETE FROM scenario_exclusions WHERE scenario_id = OLD.id;
        DELETE FROM scenario_prices WHERE scenario_id = OLD.id;
    END;
    CREATE TRIGGER IF NOT EXISTS scenario_rules_deleted AFTER DELETE ON scenario_rules BEGIN
        DELETE FROM scenario_exclusions WHERE rule_id = OLD.id;
    END;
    CREATE TRIGGER IF NOT EXISTS scenario_ingredient_deleted AFTER DELETE ON Ingredients BEGIN
        DELETE FROM scenario_rules WHERE from_ingredient = OLD.Id OR to_ingredient = OLD.Id;
    END;
    CREATE TRIGGER IF NOT EXISTS scenario_recipe_deleted AFTER DELETE ON Recipes BEGIN
        DELETE FROM scenario_prices WHERE recipe_id = OLD.Id;
    END;
    CREATE TRIGGER IF NOT EXISTS scenario_tag_deleted AFTER DELETE ON tags BEGIN
        DELETE FROM scenario_rules WHERE format_tag_id = OLD.id;
        DELETE FROM scenario_exclusions WHERE tag_id = OLD.id;
    END;
'''


# Per-portion nutrition columns; each has a per-gram twin, <col>_g.
NUTRITION = ('Calories', 'TTLFatGrams', 'SatFatGrams', 'CholesterolMilligrams', 'SodiumMilligrams',
             'CarbGrams', 'FiberGrams', 'SugarGrams', 'ProteinGrams')


def _per_gram_triggers():
    '''For an ingredient portioned by weight, the per-gram values are the
    record: nutrition per gram, grams per case for each price, grams per
    each for a vendor item bought by the each. The per-portion columns
    everything reads stay as they were, and these triggers keep the
    per-gram values in step whenever a per-portion value is written
    ("as entered"). db.rescale_portion goes the other way, when a
    portion's weight really changes.'''
    ok = "NEW.basis = 'g' AND CAST(NEW.Weight AS REAL) > 0"
    w = 'CAST(NEW.Weight AS REAL)'
    nutrition = ', '.join(f"{c}_g = CASE WHEN {ok} THEN NULLIF(NEW.{c}, '') / {w} END" for c in NUTRITION)
    body = f"""
        BEGIN
          UPDATE Ingredients SET {nutrition} WHERE Id = NEW.Id;
          UPDATE ingredient_prices SET grams_per_case = CASE WHEN {ok} THEN units_per_case * {w} END
          WHERE ingredient_id = NEW.Id;
          UPDATE vendor_items SET grams_per_each = CASE WHEN {ok} AND case_unit = 'ea'
            THEN portions_per_each * {w} END
          WHERE ingredient_id = NEW.Id;
        END;"""
    ing_ok = "i.basis = 'g' AND CAST(i.Weight AS REAL) > 0"
    return f"""
        DROP TRIGGER IF EXISTS ingredients_per_gram_insert;
        CREATE TRIGGER ingredients_per_gram_insert AFTER INSERT ON Ingredients{body}
        DROP TRIGGER IF EXISTS ingredients_per_gram_update;
        CREATE TRIGGER ingredients_per_gram_update
        AFTER UPDATE OF Weight, basis, {', '.join(NUTRITION)} ON Ingredients{body}

        DROP TRIGGER IF EXISTS prices_per_gram;
        CREATE TRIGGER prices_per_gram AFTER INSERT ON ingredient_prices
        BEGIN
          UPDATE ingredient_prices SET grams_per_case = (
            SELECT CASE WHEN {ing_ok} THEN NEW.units_per_case * CAST(i.Weight AS REAL) END
            FROM Ingredients i WHERE i.Id = NEW.ingredient_id)
          WHERE id = NEW.id;
        END;

        DROP TRIGGER IF EXISTS vendor_items_per_gram_insert;
        DROP TRIGGER IF EXISTS vendor_items_per_gram_update;
        CREATE TRIGGER vendor_items_per_gram_insert AFTER INSERT ON vendor_items
        BEGIN
          UPDATE vendor_items SET grams_per_each = (
            SELECT CASE WHEN {ing_ok} AND NEW.case_unit = 'ea' THEN NEW.portions_per_each * CAST(i.Weight AS REAL) END
            FROM Ingredients i WHERE i.Id = NEW.ingredient_id)
          WHERE id = NEW.id;
        END;
        CREATE TRIGGER vendor_items_per_gram_update
        AFTER UPDATE OF portions_per_each, ingredient_id, case_unit ON vendor_items
        BEGIN
          UPDATE vendor_items SET grams_per_each = (
            SELECT CASE WHEN {ing_ok} AND NEW.case_unit = 'ea' THEN NEW.portions_per_each * CAST(i.Weight AS REAL) END
            FROM Ingredients i WHERE i.Id = NEW.ingredient_id)
          WHERE id = NEW.id;
        END;
    """


def _fill_basis(cursor):
    '''Decide basis for ingredients that don't have one yet (all of them
    on the first migration, and any merged in from an older backup).
    Setting it fills their per-gram values through the triggers.'''
    from utilities import portions
    cursor.execute('SELECT Id, Unit, Weight, updated_at FROM Ingredients WHERE basis IS NULL;')
    for ingredient_id, unit, weight, updated_at in cursor.fetchall():
        basis = 'g' if portions.portioned_by_weight(unit, weight) else 'each'
        cursor.execute('UPDATE Ingredients SET basis = ? WHERE Id = ?;', (basis, ingredient_id))
        # Not an edit: keep it out of "recently edited".
        cursor.execute('UPDATE Ingredients SET updated_at = ? WHERE Id = ?;', (updated_at, ingredient_id))


def _seed_portion_rules(cursor):
    '''Insert portions.DEFAULT_RULES for each format, by name, that has no
    rules yet (a format the user has set up keeps its own). Returns the
    number of rules added.'''
    from utilities import portions
    cursor.execute('SELECT DISTINCT tag_id FROM tag_portion_rules;')
    has_rules = {r[0] for r in cursor.fetchall()}
    added = 0
    for fmt, category, mode, amount, measure in portions.DEFAULT_RULES:
        cursor.execute("SELECT id FROM tags WHERE kind = 'recipe' AND name = ? ORDER BY id LIMIT 1;", (fmt,))
        fmt_row = cursor.fetchone()
        cursor.execute("SELECT id FROM tags WHERE kind = 'ingredient' AND name = ? ORDER BY id LIMIT 1;",
                       (category,))
        cat_row = cursor.fetchone()
        if fmt_row is None or cat_row is None or fmt_row[0] in has_rules:
            continue
        cursor.execute('INSERT OR IGNORE INTO tag_portion_rules'
                       ' (tag_id, category_tag_id, mode, amount, measure) VALUES (?, ?, ?, ?, ?);',
                       (fmt_row[0], cat_row[0], mode, amount, measure))
        added += cursor.rowcount
    return added


def adopt_matching_portions(cursor, recipe_ids=None):
    '''Set portion_share on pinned rows whose quantity already equals what
    their format's rule would give (within 1%, then snapped to it), so
    they follow the rule from now on. A base category is adopted only as a
    whole (every sizable row matches), keeping its split intact; a fixed
    category row by row. Rows whose unit isn't a volume stay pinned.
    Returns the number of rows adopted.'''
    from utilities import portions
    cursor.execute('''
        SELECT rm.recipe_id, pr.category_tag_id, pr.mode, pr.amount, pr.measure
        FROM recipe_tags_mapping rm
        JOIN tags t ON t.id = rm.tag_id AND t.kind = 'recipe'
        JOIN tag_portion_rules pr ON pr.tag_id = rm.tag_id
        ORDER BY rm.recipe_id;
    ''')
    work = cursor.fetchall()
    if recipe_ids is not None:
        wanted = set(recipe_ids)
        work = [w for w in work if w[0] in wanted]
    # Following a rule isn't an edit: put back each touched recipe's
    # updated_at afterwards (the Connections trigger would bump it).
    cursor.execute('SELECT Id, updated_at FROM Recipes;')
    stamps = dict(cursor.fetchall())
    touched = set()
    adopted = 0
    for recipe_id, category_id, mode, amount, measure in work:
        cursor.execute('''
            SELECT c.rowid, c.Quantity, i.Unit
            FROM Connections c
            JOIN Ingredients i ON i.Id = c.ChildIngredient
            WHERE c.ParentRecipe = ? AND c.portion_share IS NULL
              AND EXISTS (SELECT 1 FROM ingredient_tags_mapping itm
                          WHERE itm.ingredient_id = c.ChildIngredient AND itm.tag_id = ?);
        ''', (recipe_id, category_id))
        rows = cursor.fetchall()
        if not rows:
            continue
        rule = portions.Rule(mode, amount, measure)
        if mode == 'fixed':
            shares = {rowid: 1.0 for rowid, _q, _u in rows}
        else:
            shares = portions.shares_from_quantities([(rowid, unit, qty) for rowid, qty, unit in rows])
        derived = portions.rule_quantities(rule, [(rowid, unit, shares.get(rowid)) for rowid, _q, unit in rows])
        fits = {rowid for rowid, qty, _u in rows
                if derived.get(rowid) is not None and portions.matches(qty, derived[rowid])}
        sizable = {rowid for rowid, v in derived.items() if v is not None}
        if mode == 'base' and fits != sizable:
            continue
        # "Matches" allows 1% (0.33 for a third of a base), so store the
        # rule's exact quantity too; the engine would snap it on the
        # recipe's next edit anyway, and costs should agree everywhere.
        for rowid in fits:
            cursor.execute('UPDATE Connections SET portion_share = ?, Quantity = ? WHERE rowid = ?;',
                           (round(shares[rowid], 6), derived[rowid], rowid))
            adopted += 1
            touched.add(recipe_id)
    for recipe_id in touched:
        if stamps.get(recipe_id) is not None:
            cursor.execute('UPDATE Recipes SET updated_at = ? WHERE Id = ?;', (stamps[recipe_id], recipe_id))
    return adopted


# Recipe tags seeded once on first run of this version (see migrateDB).
_DEFAULT_RECIPE_TAGS = (
    ('Core', '#082c00'),
    ('Seasonal', '#ff8c00'),
)


# Default silhouette shape for each canonical recipe-kind tag. Used both by
# the column-add migration backfill and the seed below; keeps the two in sync.
_CANONICAL_RECIPE_SHAPES = {
    'Salad': 'ring',
    'Wrap': 'wrap',
    'Bowl': 'bowl',
    'Catering': 'tray',
}

# Canonical seed tags. Recipe formats drive the homepage silhouette; ingredient
# categories drive the colored badges. The migration inserts any of these that
# are absent from the user's DB by (name, kind), so the set is always present
# without overwriting user customizations.
#
# Note: legacy tags (Base, Veggies) are NOT auto-removed for users upgrading.
# Migration is additive — old tags stay around with whatever mappings the user
# had, and they can be manually deleted in the Tags Manager when ready.
# Ingredient category hexes come from the design system (Evergreens
# Internal Tools, Oct 2026). Recipe-tag colors are kept at their old
# values — the design doesn't specify them, and they only appear as
# small accents. Seven of nine category hues come from the brand
# palette directly; the design calls them out by name in its color grid.
_DEFAULT_TAGS = (
    ('Salad', 'recipe', '#16a34a', 'ring'),
    ('Wrap', 'recipe', '#b45309', 'wrap'),
    ('Bowl', 'recipe', '#ea580c', 'bowl'),
    ('Catering', 'recipe', '#7c3aed', 'tray'),
    ('Greens', 'ingredient', '#347200', 'none'),      # romaine
    ('Grains', 'ingredient', '#d9b26a', 'none'),      # derived
    ('Toppings', 'ingredient', '#ff8c00', 'none'),    # sweet potato
    ('Cheese', 'ingredient', '#ffd700', 'none'),      # egg yolk
    ('Crunchies', 'ingredient', '#8a5a2b', 'none'),   # derived
    ('Premiums', 'ingredient', '#bbca00', 'none'),    # avocado
    ('Protein', 'ingredient', '#c9007a', 'none'),     # pickled onion
    ('Dressing', 'ingredient', '#ffa98b', 'none'),    # red wine vini
    ('Finish', 'ingredient', '#db2777', 'none'),
    ('Packaging', 'ingredient', '#a7ad9c', 'none'),   # chart-other
)

# Design-palette migration map: for a canonical ingredient-category tag,
# update color ONLY where the user's current color still matches a
# known auto-seeded value. Customized colors (anything not in the list)
# are preserved. We check BOTH the original seed and the Phase-A seed
# so a user who upgraded through either path lands on the current hex.
_PALETTE_MIGRATIONS = (
    # (name, old_hexes, new_hex) — old_hexes is a list; comparison is
    # case-insensitive and only applies when color is in old_hexes.
    ('Greens',    ['#15803d', '#3E7D3A'], '#347200'),
    ('Grains',    ['#92400e', '#D4A657'], '#d9b26a'),
    ('Toppings',  ['#dc2626', '#D8794A'], '#ff8c00'),
    ('Cheese',    ['#eab308', '#F0CF5B'], '#ffd700'),
    ('Crunchies', ['#a16207', '#8A5A3B'], '#8a5a2b'),
    ('Premiums',  ['#9333ea', '#7A4E92'], '#bbca00'),
    ('Protein',   ['#be185d', '#B4492F'], '#c9007a'),
    ('Dressing',  ['#0891b2', '#3D8C86'], '#ffa98b'),
    ('Packaging', ['#475569', '#A3A396'], '#a7ad9c'),
)

# Portion tools seeded once (see migrateDB): (name, family, size in
# f.oz or None, color, pattern). Colored dishers are fixed sizes; a
# slotted or ice-cream scoop of the same size is a different family so
# a recipe page never swaps one for the other. Sizeless tools are there
# so Portion text can link to them; they print by name.
_DEFAULT_PORTION_TOOLS = (
    ('Yellow', 'Disher', 1.0, '#facc15', 'solid'),
    ('Red', 'Disher', 2.0, '#ef4444', 'solid'),
    ('White', 'Disher', 3.0, '#ffffff', 'solid'),
    ('Grey', 'Disher', 4.0, '#9ca3af', 'solid'),
    ('Red slotted', 'Slotted', 2.0, '#ef4444', 'striped'),
    ('Blue', 'Ice cream', 2.0, '#3b82f6', 'solid'),
    ('Tongs', '', None, None, 'solid'),
    ('Bottle', '', None, None, 'solid'),
    ('Shaker', '', None, None, 'solid'),
)


if __name__=="__main__":
    initializeDB()