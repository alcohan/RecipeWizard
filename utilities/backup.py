'''Library backups: one .rwbackup file holding the database and,
optionally, the ingredient photos; restoring one by overwriting the
library or merging it in.

A .rwbackup is a zip:

    manifest.json              what's inside (see _manifest)
    builder.db                 a consistent snapshot (SQLite backup API)
    images/ingredients/<file>  ingredient photos, when included
    images/recipes/<file>      recipe photos, with the ingredient photos
    images/branding/logo.<ext> the print logo, with the photos

Plain .db backups from earlier versions open too: they're a database
with no images.

    create_backup(dest, include_images)    -> manifest
    read_backup(path)                      -> BackupInfo
    restore_overwrite(path)                -> {'safety': path, 'images': n, ...}
    restore_merge(path)                    -> MergeReport

Restores run setup.migrateDB() so older backups come up to date, and
both keep a safety backup of the current library first. Merge rule:
the current library wins. Anything in the backup whose name (natural
key) is already here is left as it is and listed as kept; everything
else is added, with its ids remapped. Two things add up instead of
clashing: price history (entries an ingredient doesn't have yet), and
a format or diet here that has no rules of its own (as seeded into a
new library) takes the backup's. Photos are copied only where no file
of that name exists; the print logo only when there's none here. No Qt here; `progress(done, total, text)`
callbacks let a dialog show progress.
'''
import collections
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile

import config
import setup

EXTENSION = '.rwbackup'
FORMAT = 'RecipeWizard library backup'
FORMAT_VERSION = 1
_DB_MEMBER = 'builder.db'
_MANIFEST_MEMBER = 'manifest.json'
_IMAGES_PREFIX = 'images/ingredients/'
_RECIPE_IMAGES_PREFIX = 'images/recipes/'
_LOGO_PREFIX = 'images/branding/'
LOGO_STEM = 'logo'
LOGO_EXTENSIONS = ('.svg', '.png', '.jpg', '.jpeg', '.webp', '.bmp')

# Counted into the manifest and shown before a restore.
_COUNTS = (
    ('ingredients', 'Ingredients'),
    ('recipes', 'Recipes'),
    ('suppliers', 'suppliers'),
    ('prices', 'ingredient_prices'),
)


class BackupError(Exception):
    '''A file that isn't a usable backup, or a restore that couldn't
    finish (the library is left as it was).'''


# --- creating -------------------------------------------------------------

def default_backup_dir():
    return config.user_data_dir()


def timestamped_name(prefix='RecipeWizard_backup'):
    stamp = datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S')
    return f'{prefix}_{stamp}{EXTENSION}'


def is_backup_file(filename):
    '''What the status bar and Library health count as a backup: any
    .rwbackup, or an older plain copy named *backup*.db.'''
    lower = filename.lower()
    return lower.endswith(EXTENSION) or ('backup' in lower and lower.endswith('.db'))


def list_backups(folder=None):
    '''[(path, mtime)] of backup files in `folder` (the data folder by
    default), newest first.'''
    folder = folder or default_backup_dir()
    out = []
    try:
        for entry in os.listdir(folder):
            full = os.path.join(folder, entry)
            if is_backup_file(entry) and os.path.isfile(full):
                out.append((full, os.path.getmtime(full)))
    except OSError:
        return []
    out.sort(key=lambda t: -t[1])
    return out


def image_files(images_dir=None):
    '''Photo filenames in the ingredient images folder.'''
    images_dir = images_dir or config.INGREDIENTS_PATH
    try:
        return sorted(n for n in os.listdir(images_dir)
                      if os.path.splitext(n)[1].lower() in setup.IMAGE_EXTENSIONS
                      and os.path.isfile(os.path.join(images_dir, n)))
    except OSError:
        return []


def images_size(images_dir=None, recipe_images_dir=None):
    '''Total bytes of the ingredient and recipe photos, for "adds 266 MB".'''
    images_dir = images_dir or config.INGREDIENTS_PATH
    recipe_images_dir = recipe_images_dir or config.RECIPE_IMAGES_PATH
    return (sum(os.path.getsize(os.path.join(images_dir, n)) for n in image_files(images_dir))
            + sum(os.path.getsize(os.path.join(recipe_images_dir, n))
                  for n in image_files(recipe_images_dir)))


def logo_file(branding_dir=None):
    '''The print logo's filename ("logo.svg") in the branding folder,
    or None.'''
    branding_dir = branding_dir or config.BRANDING_PATH
    for ext in LOGO_EXTENSIONS:
        if os.path.isfile(os.path.join(branding_dir, LOGO_STEM + ext)):
            return LOGO_STEM + ext
    return None


def _snapshot(db_path, dest):
    '''Copy a (possibly open) database with the backup API, so the copy
    is consistent even mid-write.'''
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _counts(db_path):
    con = sqlite3.connect(db_path)
    try:
        out = {}
        for key, table in _COUNTS:
            try:
                out[key] = con.execute(f'SELECT COUNT(*) FROM "{table}";').fetchone()[0]
            except sqlite3.Error:
                out[key] = 0
        return out
    finally:
        con.close()


def _schema(db_path):
    '''Tables and one-time migration markers: enough to tell an old
    backup from a current one.'''
    con = sqlite3.connect(db_path)
    try:
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name;")]
        markers = []
        if 'app_meta' in tables:
            markers = [r[0] for r in con.execute('SELECT key FROM app_meta ORDER BY key;')]
        return {'tables': tables, 'migrations': markers}
    finally:
        con.close()


def _manifest(db_path, images, logo=None, recipe_images=()):
    counts = _counts(db_path)
    counts['images'] = len(images) + len(recipe_images)
    counts['recipe_images'] = len(recipe_images)
    return {
        'format': FORMAT,
        'format_version': FORMAT_VERSION,
        'app': config.APPNAME,
        'created': datetime.datetime.now().isoformat(timespec='seconds'),
        'includes_images': bool(images) or bool(recipe_images),
        'includes_logo': bool(logo),
        'counts': counts,
        'schema': _schema(db_path),
    }


def create_backup(dest, include_images=False, db_path=None, images_dir=None, progress=None,
                  branding_dir=None, recipe_images_dir=None):
    '''Write a .rwbackup of the library to `dest`; with the photos
    (ingredient and recipe), the print logo too. Written beside it first
    and moved into place, so a failed backup never leaves half a file.
    Returns the manifest.'''
    db_path = db_path or config.DATABASE
    images_dir = images_dir or config.INGREDIENTS_PATH
    branding_dir = branding_dir or config.BRANDING_PATH
    recipe_images_dir = recipe_images_dir or config.RECIPE_IMAGES_PATH
    images = image_files(images_dir) if include_images else []
    recipe_images = image_files(recipe_images_dir) if include_images else []
    logo = logo_file(branding_dir) if include_images else None
    photos = ([(images_dir, _IMAGES_PREFIX, n) for n in images]
              + [(recipe_images_dir, _RECIPE_IMAGES_PREFIX, n) for n in recipe_images])
    total = len(photos) + 1
    with tempfile.TemporaryDirectory(prefix='rwbackup-') as tmp:
        snap = os.path.join(tmp, _DB_MEMBER)
        _report(progress, 0, total, 'Copying the library')
        _snapshot(db_path, snap)
        manifest = _manifest(snap, images, logo, recipe_images)
        part = dest + '.part'
        try:
            with zipfile.ZipFile(part, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(_MANIFEST_MEMBER, json.dumps(manifest, indent=2))
                zf.write(snap, _DB_MEMBER)
                for i, (folder, prefix, name) in enumerate(photos, start=1):
                    _report(progress, i, total, f'Adding photos ({i} of {len(photos)})')
                    # Photos are already compressed; storing them is as
                    # small and much faster.
                    zf.write(os.path.join(folder, name), prefix + name,
                             compress_type=zipfile.ZIP_STORED)
                if logo:
                    zf.write(os.path.join(branding_dir, logo), _LOGO_PREFIX + logo)
            os.replace(part, dest)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise
    _report(progress, total, total, 'Done')
    return manifest


def _report(progress, done, total, text):
    if progress:
        progress(done, total, text)


# --- reading --------------------------------------------------------------

class BackupInfo:
    '''What a backup file holds. `kind` is 'rwbackup' or 'db'.'''

    def __init__(self, path, kind, manifest, image_names, logo_name=None, recipe_image_names=()):
        self.path = path
        self.kind = kind
        self.manifest = manifest
        self.image_names = image_names                   # ingredient photos
        self.recipe_image_names = list(recipe_image_names)
        self.logo_name = logo_name   # "logo.svg" when the backup has the print logo

    @property
    def has_images(self):
        return bool(self.image_names) or bool(self.recipe_image_names)

    @property
    def photo_count(self):
        return len(self.image_names) + len(self.recipe_image_names)

    @property
    def counts(self):
        return self.manifest.get('counts', {})

    @property
    def created(self):
        return self.manifest.get('created')


def _check_library(db_path):
    '''Raise BackupError unless this is a RecipeWizard database.'''
    try:
        con = sqlite3.connect(db_path)
        try:
            ok = con.execute('PRAGMA quick_check;').fetchone()[0]
            tables = {r[0].lower() for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';")}
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"This file isn't a RecipeWizard library ({exc}).") from exc
    if ok != 'ok':
        raise BackupError(f'The library in this backup is damaged ({ok}).')
    if not {'ingredients', 'recipes', 'connections'} <= tables:
        raise BackupError("This file isn't a RecipeWizard library.")


def _safe_image_name(member, prefix=_IMAGES_PREFIX):
    '''The photo filename for a zip member under `prefix`
    (images/ingredients/ by default), or None. Only a bare filename with
    an image extension; nothing that could climb out of the folder.'''
    if not member.startswith(prefix):
        return None
    name = member[len(prefix):]
    if not name or name != os.path.basename(name) or '/' in name or '\\' in name or name in ('.', '..'):
        return None
    if os.path.splitext(name)[1].lower() not in setup.IMAGE_EXTENSIONS:
        return None
    return name


def _safe_logo_name(member):
    '''"logo.<ext>" for the print logo's zip member, or None.'''
    if not member.startswith(_LOGO_PREFIX):
        return None
    name = member[len(_LOGO_PREFIX):]
    stem, ext = os.path.splitext(name)
    return name if stem == LOGO_STEM and ext.lower() in LOGO_EXTENSIONS else None


def read_backup(path):
    '''Open a .rwbackup or a plain .db backup. Raises BackupError for
    anything else.'''
    if zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                if _DB_MEMBER not in names:
                    raise BackupError('This backup has no library in it.')
                try:
                    manifest = json.loads(zf.read(_MANIFEST_MEMBER).decode('utf-8'))
                except (KeyError, ValueError):
                    manifest = {}
                images = sorted(n for n in (_safe_image_name(m) for m in names) if n)
                recipe_images = sorted(n for n in (_safe_image_name(m, _RECIPE_IMAGES_PREFIX)
                                                   for m in names) if n)
                logo = next((n for n in (_safe_logo_name(m) for m in names) if n), None)
        except zipfile.BadZipFile as exc:
            raise BackupError(f'This backup file is damaged ({exc}).') from exc
        manifest.setdefault('counts', {})
        manifest['counts']['images'] = len(images) + len(recipe_images)
        manifest['counts']['recipe_images'] = len(recipe_images)
        manifest['includes_images'] = bool(images) or bool(recipe_images)
        manifest['includes_logo'] = bool(logo)
        return BackupInfo(path, 'rwbackup', manifest, images, logo, recipe_images)
    _check_library(path)
    manifest = {
        'format': 'RecipeWizard database (older backup)',
        'created': datetime.datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec='seconds'),
        'includes_images': False,
        'counts': dict(_counts(path), images=0),
    }
    return BackupInfo(path, 'db', manifest, [])


def _extract_db(info, tmp):
    '''The backup's database as a file in `tmp`, checked.'''
    dest = os.path.join(tmp, 'incoming.db')
    if info.kind == 'rwbackup':
        with zipfile.ZipFile(info.path) as zf, zf.open(_DB_MEMBER) as src, open(dest, 'wb') as out:
            shutil.copyfileobj(src, out)
    else:
        _snapshot(info.path, dest)
    _check_library(dest)
    return dest


def _copy_images(info, images_dir, names, progress, overwrite, prefix=_IMAGES_PREFIX):
    '''Copy photos `names` (under `prefix` in the zip) out of the backup;
    returns how many were written. Without `overwrite`, files already
    here are left alone.'''
    if not names:
        return 0
    os.makedirs(images_dir, exist_ok=True)
    written = 0
    with zipfile.ZipFile(info.path) as zf:
        for i, name in enumerate(names, start=1):
            _report(progress, i, len(names), f'Copying photos ({i} of {len(names)})')
            target = os.path.join(images_dir, name)
            if not overwrite and os.path.exists(target):
                continue
            part = target + '.part'
            with zf.open(prefix + name) as src, open(part, 'wb') as out:
                shutil.copyfileobj(src, out)
            os.replace(part, target)
            written += 1
    return written


def _copy_logo(info, branding_dir):
    '''Put the backup's print logo in place of any logo here.'''
    os.makedirs(branding_dir, exist_ok=True)
    for ext in LOGO_EXTENSIONS:
        old = os.path.join(branding_dir, LOGO_STEM + ext)
        if os.path.isfile(old):
            os.remove(old)
    target = os.path.join(branding_dir, info.logo_name)
    with zipfile.ZipFile(info.path) as zf, zf.open(_LOGO_PREFIX + info.logo_name) as src, \
            open(target + '.part', 'wb') as out:
        shutil.copyfileobj(src, out)
    os.replace(target + '.part', target)


def _safety_backup(db_path, images_dir, include_images, progress, recipe_images_dir=None):
    '''Back up the current library before a restore changes it, into
    the data folder (so it shows up as a backup there).'''
    path = os.path.join(default_backup_dir(), timestamped_name('RecipeWizard_before-restore'))
    create_backup(path, include_images=include_images, db_path=db_path,
                  images_dir=images_dir, progress=progress, recipe_images_dir=recipe_images_dir)
    return path


# --- overwrite ------------------------------------------------------------

def restore_overwrite(path, db_path=None, images_dir=None, progress=None, safety=True, branding_dir=None,
                      recipe_images_dir=None):
    '''Replace the library with the backup's, and the photos and print
    logo too when the backup has them (photos with the same name are
    replaced; other photos here stay). Unless safety is False, a safety
    backup of the current library comes first, with photos when they'll
    be replaced.'''
    db_path = db_path or config.DATABASE
    images_dir = images_dir or config.INGREDIENTS_PATH
    branding_dir = branding_dir or config.BRANDING_PATH
    recipe_images_dir = recipe_images_dir or config.RECIPE_IMAGES_PATH
    info = read_backup(path)
    with tempfile.TemporaryDirectory(prefix='rwrestore-') as tmp:
        incoming = _extract_db(info, tmp)
        # Upgrade the copy first, so a backup that can't be migrated
        # fails here, before anything of the user's has changed.
        setup.migrateDB(incoming)
        safety = (_safety_backup(db_path, images_dir, info.has_images or bool(info.logo_name), progress,
                                 recipe_images_dir)
                  if safety else None)
        # Restoring through the backup API rewrites the library in
        # place, so the file the app has open stays the one in use.
        _snapshot(incoming, db_path)
    setup.migrateDB(db_path)
    images = _copy_images(info, images_dir, info.image_names, progress, overwrite=True)
    images += _copy_images(info, recipe_images_dir, info.recipe_image_names, progress, overwrite=True,
                           prefix=_RECIPE_IMAGES_PREFIX)
    if info.logo_name:
        _copy_logo(info, branding_dir)
    return {'safety': safety, 'images': images, 'logo': bool(info.logo_name), 'counts': _counts(db_path)}


# --- merge ----------------------------------------------------------------

class MergeReport:
    '''Per kind of thing: names added and names kept (already here, so
    the current version stayed). Plus extra rows (prices, components)
    and photos copied.'''

    KINDS = (
        ('suppliers', 'Suppliers'),
        ('tags', 'Tags & categories'),
        ('allergens', 'Allergens'),
        ('diets', 'Diets'),
        ('ingredients', 'Ingredients'),
        ('recipes', 'Recipes'),
        ('saved_views', 'Saved views'),
        ('saved_comparisons', 'Saved comparisons'),
        ('vendor_items', 'Vendor items'),
        ('import_formats', 'Import formats'),
        ('portion_tools', 'Portion tools'),
        ('scenarios', 'Scenarios'),
    )

    def __init__(self):
        self.added = {k: [] for k, _ in self.KINDS}
        self.kept = {k: [] for k, _ in self.KINDS}
        self.replaced = {k: [] for k in ITEM_KINDS}   # here, but the backup's version taken (prefer)
        self.skipped = {k: [] for k in ITEM_KINDS}    # only in the backup, left out (skip)
        self.prices_added = 0
        self.images_copied = 0
        self.logo_copied = False
        self.notes = []
        self.safety = None

    def as_dict(self):
        return {'added': self.added, 'kept': self.kept, 'replaced': self.replaced, 'skipped': self.skipped,
                'prices_added': self.prices_added,
                'images_copied': self.images_copied, 'logo_copied': self.logo_copied,
                'notes': self.notes, 'safety': self.safety}

    def summary_lines(self):
        '''One line per kind that had anything, e.g.
        "Ingredients: 4 added, 118 already here (kept yours)".'''
        lines = []
        for key, label in self.KINDS:
            added, kept = len(self.added[key]), len(self.kept[key])
            if not added and not kept:
                continue
            parts = []
            if added:
                parts.append(f'{added} added')
            if kept:
                parts.append(f'{kept} already here (kept yours)')
            lines.append(f'{label}: {", ".join(parts)}')
        if self.prices_added:
            lines.append(f'Price history: {self.prices_added} entries added')
        if self.images_copied:
            lines.append(f'Photos: {self.images_copied} copied')
        if self.logo_copied:
            lines.append('Print logo: copied')
        return lines


def _norm(text):
    return ' '.join(str(text or '').split()).casefold()


# --- item fingerprints, for merging two changed copies of a library ----------

ITEM_KINDS = ('ingredients', 'recipes')
_FINGERPRINT_SKIP = {'id', 'updated_at', 'cost_snapshot', 'cost_snapshot_at'}


def _row_values(con, table):
    '''{id: (values...)} of a table's stored columns, minus ids and
    bookkeeping (columns in name order).'''
    cols = sorted((r[1] for r in con.execute(f'PRAGMA table_xinfo("{table}");')
                   if r[6] == 0 and r[1].lower() not in _FINGERPRINT_SKIP), key=str.lower)
    select = ', '.join(f'"{c}"' for c in cols)
    return {r[0]: tuple(r[1:]) for r in con.execute(f'SELECT Id, {select} FROM "{table}";')}


def item_fingerprints(db_path):
    '''{'ingredients'/'recipes': {normalized name: (name, digest)}}: each
    item's content with what it links to by name (tags, allergens,
    components), so one item compares equal across libraries whatever
    its ids. Compare only libraries migrated to the same schema.'''
    import hashlib
    uri = 'file:' + os.path.abspath(db_path).replace('\\', '/') + '?mode=ro'
    con = sqlite3.connect(uri, uri=True)
    try:
        tags = {r[0]: (r[1], r[2]) for r in con.execute('SELECT id, kind, name FROM tags;')}
        allergens = {r[0]: r[1] for r in con.execute('SELECT id, name FROM allergens;')}
        names = {kind: {r[0]: r[1] for r in con.execute(f'SELECT Id, Name FROM {table};')}
                 for kind, table in (('ingredients', 'Ingredients'), ('recipes', 'Recipes'))}
        links = {kind: collections.defaultdict(list) for kind in ITEM_KINDS}
        for tag_id, ing in con.execute('SELECT tag_id, ingredient_id FROM ingredient_tags_mapping;'):
            links['ingredients'][ing].append(('tag', tags.get(tag_id)))
        for allergen_id, ing, facility in con.execute(
                'SELECT allergen_id, ingredient_id, facility FROM ingredient_allergens;'):
            links['ingredients'][ing].append(('allergen', allergens.get(allergen_id), facility or 0))
        for tag_id, rec in con.execute('SELECT tag_id, recipe_id FROM recipe_tags_mapping;'):
            links['recipes'][rec].append(('tag', tags.get(tag_id)))
        conn_cols = sorted((r[1] for r in con.execute('PRAGMA table_info(Connections);')
                            if r[1] not in ('ParentRecipe', 'ChildRecipe', 'ChildIngredient',
                                            'from_template_tag_id')), key=str.lower)
        select = ', '.join(f'"{c}"' for c in conn_cols)
        for row in con.execute('SELECT ParentRecipe, ChildRecipe, ChildIngredient, from_template_tag_id'
                               f'{", " + select if select else ""} FROM Connections;'):
            parent, child_rec, child_ing, template = row[:4]
            links['recipes'][parent].append((
                'component', names['recipes'].get(child_rec), names['ingredients'].get(child_ing),
                tags.get(template)) + tuple(row[4:]))
        for rec, kind, child, shown in con.execute(
                'SELECT recipe_id, kind, child_id, shown FROM recipe_print_cards;'):
            child_name = names['ingredients' if kind == 'ingredient' else 'recipes'].get(child)
            links['recipes'][rec].append(('card', kind, child_name, shown))
        out = {}
        for kind, table in (('ingredients', 'Ingredients'), ('recipes', 'Recipes')):
            rows = _row_values(con, table)
            out[kind] = {}
            for item_id, values in rows.items():
                name = names[kind][item_id]
                digest = hashlib.sha256(repr((values, sorted(map(repr, links[kind][item_id]))))
                                        .encode('utf-8')).hexdigest()
                out[kind][_norm(name)] = (name, digest)
        return out
    finally:
        con.close()


def backup_fingerprints(path):
    '''item_fingerprints() of a backup file, migrated first.'''
    info = read_backup(path)
    with tempfile.TemporaryDirectory(prefix='rwprint-') as tmp:
        db = _extract_db(info, tmp)
        setup.migrateDB(db)
        return item_fingerprints(db)


class _Merger:
    '''One merge, in one transaction on the library with the backup
    attached as `src`. Each kind maps src ids to library ids: a name
    match maps to the existing row (kept as it is); otherwise the row
    is copied in and maps to the new id.'''

    def __init__(self, con, report, src_had, prefer=None, skip=None):
        self.con = con
        self.report = report
        self.src_had = src_had   # tables / markers the backup had before migrating
        self.maps = {}
        # {kind: {normalized name}}: ingredients and recipes whose backup
        # version replaces the one here, and ones not to add.
        self.prefer = {k: set((prefer or {}).get(k) or ()) for k in ITEM_KINDS}
        self.skip = {k: set((skip or {}).get(k) or ()) for k in ITEM_KINDS}

    def overwrite(self, table, row, item_id):
        '''Give main.table's row `item_id` the backup row's values; its
        id stays, so what uses it still does.'''
        main_cols = {c.lower(): c for c in self._insertable(table)}
        data = {k.lower(): v for k, v in row.items() if k.lower() in main_cols and k.lower() != 'id'}
        sets = ', '.join(f'"{main_cols[k]}" = ?' for k in data)
        self.con.execute(f'UPDATE main."{table}" SET {sets} WHERE Id = ?;', [*data.values(), item_id])

    def cols(self, schema, table):
        return [r[1] for r in self.con.execute(f'PRAGMA {schema}.table_info("{table}");')]

    def src_has(self, table):
        return self.con.execute("SELECT 1 FROM src.sqlite_master WHERE type = 'table'"
                                ' AND lower(name) = lower(?);', (table,)).fetchone() is not None

    def src_rows(self, table, order='rowid'):
        if not self.src_has(table):
            return []   # older libraries had no allergens, for one
        cur = self.con.execute(f'SELECT * FROM src."{table}" ORDER BY {order};')
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def insert(self, table, row, skip=('id',), **overrides):
        '''Copy `row` into main.table, keeping only columns the library
        has and that aren't generated; returns the new rowid.'''
        main_cols = {c.lower(): c for c in self._insertable(table)}
        values = dict(row, **overrides)
        cols = [main_cols[k.lower()] for k in values
                if k.lower() in main_cols and k.lower() not in {s.lower() for s in skip}]
        data = {k.lower(): v for k, v in values.items()}
        sql = (f'INSERT INTO main."{table}" ({", ".join(f"{chr(34)}{c}{chr(34)}" for c in cols)})'
               f' VALUES ({", ".join("?" for _ in cols)});')
        return self.con.execute(sql, [data[c.lower()] for c in cols]).lastrowid

    def _insertable(self, table):
        # table_xinfo's `hidden` is 2/3 for generated columns
        # (unit_price), which can't be inserted into.
        return [r[1] for r in self.con.execute(f'PRAGMA main.table_xinfo("{table}");') if r[6] == 0]

    def next_order(self, table, where='', params=()):
        return self.con.execute(
            f'SELECT COALESCE(MAX(sortOrder), 0) FROM main."{table}" {where};', params).fetchone()[0]

    def index(self, table, key_sql, id_col='id', where=''):
        '''{normalized natural key: library id}, lowest id on duplicates.'''
        out = {}
        for key, row_id in self.con.execute(
                f'SELECT {key_sql}, {id_col} FROM main."{table}" {where} ORDER BY {id_col} DESC;'):
            out[_norm(key)] = row_id
        return out

    # Each step fills self.maps[kind] = {src id: library id}.

    def suppliers(self):
        have = self.index('suppliers', 'name')
        self.maps['suppliers'] = m = {}
        for row in self.src_rows('suppliers', 'id'):
            key = _norm(row['name'])
            if key in have:
                m[row['id']] = have[key]
                self.report.kept['suppliers'].append(row['name'])
            else:
                m[row['id']] = have[key] = self.insert('suppliers', row)
                self.report.added['suppliers'].append(row['name'])

    def tags(self):
        have = {}
        for tag_id, name, kind in self.con.execute(
                'SELECT id, name, kind FROM main.tags ORDER BY id DESC;'):
            have[(kind, _norm(name))] = tag_id
        self.maps['tags'] = m = {}
        new_formats = []
        # Recipe tags were seeded into an old backup by migrating it;
        # they're not the user's, so don't bring them in.
        skip_recipe_tags = 'seeded_recipe_tags' not in self.src_had['markers']
        for row in self.src_rows('tags', 'id'):
            key = (row['kind'], _norm(row['name']))
            seeded = skip_recipe_tags and row['kind'] == 'recipe_tag'
            if key in have:
                m[row['id']] = have[key]
                if not seeded:
                    self.report.kept['tags'].append(row['name'])
                if row['kind'] == 'recipe' and self._empty_template(have[key]):
                    new_formats.append(row['id'])
                continue
            if seeded:
                continue
            order = self.next_order('tags', 'WHERE kind = ?', (row['kind'],)) + 1
            m[row['id']] = have[key] = self.insert('tags', row, sortOrder=order)
            self.report.added['tags'].append(row['name'])
            if row['kind'] == 'recipe':
                new_formats.append(row['id'])
        self._new_formats = new_formats

    def _empty_template(self, tag_id):
        '''A format here that auto-adds nothing and sizes nothing (the
        seeded Bowl, Wrap… in a new library) takes the backup's
        template; one the user has set up keeps its own.'''
        return not self.con.execute(
            'SELECT 1 FROM main.tag_components WHERE tag_id = ?1'
            ' UNION ALL SELECT 1 FROM main.tag_portion_rules WHERE tag_id = ?1;',
            (tag_id,)).fetchone()

    def allergens(self):
        have = self.index('allergens', 'name')
        self.maps['allergens'] = m = {}
        # Diet markers in a backup from before markers existed were seeded
        # by migrating it, not made by the user: leave them out.
        seeded_markers = 'seeded_markers' not in self.src_had['markers']
        for row in self.src_rows('allergens', 'COALESCE(sortOrder, id), id'):
            if seeded_markers and row.get('kind') == 'marker':
                continue
            key = _norm(row['name'])
            if key in have:
                m[row['id']] = have[key]
                self.report.kept['allergens'].append(row['name'])
            else:
                m[row['id']] = have[key] = self.insert(
                    'allergens', row, sortOrder=self.next_order('allergens') + 1)
                self.report.added['allergens'].append(row['name'])

    def portion_tools(self):
        '''Tools by name; a backup's tools seeded by migrating it aren't
        the user's, so they're only brought in when it had the table.'''
        if 'portion_tools' not in self.src_had['tables']:
            return
        have = self.index('portion_tools', 'name')
        for row in self.src_rows('portion_tools', 'COALESCE(sortOrder, id), id'):
            key = _norm(row['name'])
            if key in have:
                self.report.kept['portion_tools'].append(row['name'])
            else:
                have[key] = self.insert('portion_tools', row, sortOrder=self.next_order('portion_tools') + 1)
                self.report.added['portion_tools'].append(row['name'])

    def print_branding(self):
        '''Branding text settings the library hasn't set yet come from
        the backup; ones set here stay. (The logo is a file: see
        restore_merge.)'''
        if not self.src_has('print_branding'):
            return
        have = {r[0] for r in self.con.execute('SELECT key FROM main.print_branding;')}
        added = [row['key'] for row in self.src_rows('print_branding', 'key')
                 if row['key'] not in have and row['key'] != 'logo']
        for key in added:
            self.con.execute('INSERT INTO main.print_branding (key, value)'
                             ' SELECT key, value FROM src.print_branding WHERE key = ?;', (key,))
        if added:
            self.report.notes.append('Print branding: ' + ', '.join(added) + ' added from the backup')

    def ingredients(self):
        have = self.index('Ingredients', 'Name', id_col='Id')
        self.maps['ingredients'] = m = {}
        added = []
        for row in self.src_rows('Ingredients', 'Id'):
            key = _norm(row['Name'])
            if key in have and key in self.prefer['ingredients']:
                m[row['Id']] = have[key]
                self.overwrite('Ingredients', row, have[key])
                self.con.execute('DELETE FROM main.ingredient_tags_mapping WHERE ingredient_id = ?;', (have[key],))
                self.con.execute('DELETE FROM main.ingredient_allergens WHERE ingredient_id = ?;', (have[key],))
                added.append(row['Id'])
                self.report.replaced['ingredients'].append(row['Name'])
            elif key in have:
                m[row['Id']] = have[key]
                self.report.kept['ingredients'].append(row['Name'])
            elif key in self.skip['ingredients']:
                self.report.skipped['ingredients'].append(row['Name'])
            else:
                m[row['Id']] = have[key] = self.insert('Ingredients', row, skip=('Id',))
                added.append(row['Id'])
                self.report.added['ingredients'].append(row['Name'])
        tags, allergens = self.maps['tags'], self.maps['allergens']
        has_allergens = self.src_has('ingredient_allergens')
        for src_id in added:      # and replaced: their links were cleared above
            new_id = m[src_id]
            for (tag_id,) in self.con.execute(
                    'SELECT tag_id FROM src.ingredient_tags_mapping WHERE ingredient_id = ?;', (src_id,)):
                if tag_id in tags:
                    self.con.execute('INSERT INTO main.ingredient_tags_mapping (tag_id, ingredient_id)'
                                     ' VALUES (?, ?);', (tags[tag_id], new_id))
            # The backup was migrated first, so it has the facility flag.
            for allergen_id, facility in self.con.execute(
                    'SELECT allergen_id, facility FROM src.ingredient_allergens WHERE ingredient_id = ?;',
                    (src_id,)) if has_allergens else ():
                if allergen_id in allergens:
                    self.con.execute('INSERT INTO main.ingredient_allergens (allergen_id, ingredient_id, facility)'
                                     ' VALUES (?, ?, ?);', (allergens[allergen_id], new_id, facility or 0))

    def prices(self):
        '''Price history adds up rather than clashing: every backup
        price an ingredient doesn't already have (same supplier, date,
        case price and units) is added, for kept ingredients too. The
        library's trigger then sets each one's cost from its latest
        price, as adding a price by hand would.'''
        ingredients, suppliers = self.maps['ingredients'], self.maps['suppliers']
        # Counted, so a backup's own repeated entries all come across
        # into a library that has none of them.
        have = collections.Counter((r[0], r[1], r[2], _num(r[3]), _num(r[4])) for r in self.con.execute(
            'SELECT ingredient_id, supplier_id, effective_date, case_price, units_per_case'
            ' FROM main.ingredient_prices;'))
        # Portion weights here, for ingredients portioned by weight: the
        # backup's portion may be a different size, so its prices come
        # across in grams and are counted in this library's portions.
        grams_basis = {r[0]: float(r[1]) for r in self.con.execute(
            "SELECT Id, Weight FROM main.Ingredients WHERE basis = 'g' AND CAST(Weight AS REAL) > 0;")}
        for row in self.src_rows('ingredient_prices', 'effective_date, id'):
            ing = ingredients.get(row['ingredient_id'])
            if ing is None:
                continue
            sup = suppliers.get(row['supplier_id']) if row['supplier_id'] is not None else None
            units = row['units_per_case']
            grams = _num(row.get('grams_per_case'))
            if grams and ing in grams_basis:
                units = round(grams / grams_basis[ing], 6)
            key = (ing, sup, row['effective_date'], _num(row['case_price']), _num(units))
            if have[key]:
                have[key] -= 1
                continue
            # Import history stays with the library it was made in.
            self.insert('ingredient_prices', row, ingredient_id=ing, supplier_id=sup, import_batch_id=None,
                        units_per_case=units)
            self.report.prices_added += 1

    def recipes(self):
        have = self.index('Recipes', 'Name', id_col='Id')
        self.maps['recipes'] = m = {}
        added = []
        for row in self.src_rows('Recipes', 'Id'):
            key = _norm(row['Name'])
            if key in have and key in self.prefer['recipes']:
                m[row['Id']] = rid = have[key]
                self.overwrite('Recipes', row, rid)
                for table, col in (('Connections', 'ParentRecipe'), ('recipe_tags_mapping', 'recipe_id'),
                                   ('recipe_print_cards', 'recipe_id')):
                    self.con.execute(f'DELETE FROM main."{table}" WHERE {col} = ?;', (rid,))
                added.append(row)
                self.report.replaced['recipes'].append(row['Name'])
            elif key in have:
                m[row['Id']] = have[key]
                self.report.kept['recipes'].append(row['Name'])
            elif key in self.skip['recipes']:
                self.report.skipped['recipes'].append(row['Name'])
            else:
                m[row['Id']] = have[key] = self.insert('Recipes', row, skip=('Id',))
                added.append(row)
                self.report.added['recipes'].append(row['Name'])
        ingredients, tags = self.maps['ingredients'], self.maps['tags']
        conn_cols = {c.lower() for c in self.cols('main', 'Connections')}
        for row in added:
            src_id, new_id = row['Id'], m[row['Id']]
            for conn in self.con.execute(
                    'SELECT * FROM src.Connections WHERE ParentRecipe = ? ORDER BY SortOrder, rowid;',
                    (src_id,)).fetchall():
                conn = dict(zip(self.cols('src', 'Connections'), conn))
                child_recipe = conn.get('ChildRecipe')
                child_ing = conn.get('ChildIngredient')
                if child_recipe is not None:
                    child_recipe = m.get(child_recipe)
                    if child_recipe is None or child_recipe == new_id:
                        continue
                if child_ing is not None:
                    child_ing = ingredients.get(child_ing)
                    if child_ing is None:
                        continue
                template = conn.get('from_template_tag_id')
                overrides = {'ParentRecipe': new_id, 'ChildRecipe': child_recipe, 'ChildIngredient': child_ing}
                if 'from_template_tag_id' in conn_cols:
                    overrides['from_template_tag_id'] = tags.get(template) if template is not None else None
                self.insert('Connections', conn, skip=(), **overrides)
            for (tag_id,) in self.con.execute(
                    'SELECT tag_id FROM src.recipe_tags_mapping WHERE recipe_id = ?;', (src_id,)).fetchall():
                if tag_id in tags:
                    self.con.execute('INSERT INTO main.recipe_tags_mapping (tag_id, recipe_id) VALUES (?, ?);',
                                     (tags[tag_id], new_id))
            if 'recipe_print_cards' in self.src_had['tables']:
                for kind, child_id, shown in self.con.execute(
                        'SELECT kind, child_id, shown FROM src.recipe_print_cards WHERE recipe_id = ?;',
                        (src_id,)).fetchall():
                    child = (ingredients if kind == 'ingredient' else m).get(child_id)
                    if child is not None:
                        self.con.execute('INSERT OR REPLACE INTO main.recipe_print_cards'
                                         ' (recipe_id, kind, child_id, shown) VALUES (?, ?, ?, ?);',
                                         (new_id, kind, child, shown))
            # Adding components bumped updated_at; put back the
            # backup's (the trigger leaves an explicit change alone).
            if row.get('updated_at'):
                self.con.execute('UPDATE main.Recipes SET updated_at = ? WHERE Id = ?;',
                                 (row['updated_at'], new_id))

    def templates(self):
        '''What a new format auto-adds and its portion rules come along
        with it. A format already here keeps its own, unless it has none
        (see _empty_template). An older backup's multipliers were dropped
        when it was migrated; their effect is in its recipes' quantities.'''
        tags, ingredients = self.maps['tags'], self.maps['ingredients']
        recipes = self.maps.get('recipes', {})
        for src_tag in self._new_formats:
            tag_id = tags[src_tag]
            for row in self.src_rows('tag_components', 'id'):
                if row['tag_id'] != src_tag:
                    continue
                if row.get('child_recipe') is not None:
                    if row['child_recipe'] in recipes:       # a sub-recipe item (a packaging kit)
                        self.insert('tag_components', row, tag_id=tag_id, child_ingredient=None,
                                    child_recipe=recipes[row['child_recipe']])
                    continue
                if row.get('child_ingredient') not in ingredients:
                    continue
                self.insert('tag_components', row, tag_id=tag_id, child_recipe=None,
                            child_ingredient=ingredients[row['child_ingredient']])
            for row in self.src_rows('tag_portion_rules', 'id'):
                if row['tag_id'] != src_tag or row['category_tag_id'] not in tags:
                    continue
                self.con.execute('INSERT OR IGNORE INTO main.tag_portion_rules'
                                 ' (tag_id, category_tag_id, mode, amount, measure) VALUES (?, ?, ?, ?, ?);',
                                 (tag_id, tags[row['category_tag_id']], row['mode'], row['amount'],
                                  row['measure']))

    def diets(self):
        if 'diets' not in self.src_had['tables']:
            return   # seeded by migrating an old backup, not the user's
        by_key = self.index('diets', 'key')
        by_name = self.index('diets', 'name')
        allergens = self.maps['allergens']
        for row in self.src_rows('diets', 'COALESCE(sortOrder, id), id'):
            match = by_key.get(_norm(row['key'])) or by_name.get(_norm(row['name']))
            if match:
                self.report.kept['diets'].append(row['name'])
                # A diet here with no rule at all (seeded into a library
                # that had no allergens yet) takes the backup's allergens.
                ruleless = self.con.execute(
                    'SELECT nutrient IS NULL AND NOT EXISTS (SELECT 1 FROM main.diet_allergens'
                    ' WHERE diet_id = ?1) FROM main.diets WHERE id = ?1;', (match,)).fetchone()[0]
                if not ruleless:
                    continue
                new_id = match
            else:
                new_id = self.insert('diets', row, sortOrder=self.next_order('diets') + 1)
                by_key[_norm(row['key'])] = by_name[_norm(row['name'])] = new_id
                self.report.added['diets'].append(row['name'])
            for (allergen_id,) in self.con.execute(
                    'SELECT allergen_id FROM src.diet_allergens WHERE diet_id = ?;', (row['id'],)).fetchall():
                if allergen_id in allergens:
                    self.con.execute('INSERT OR IGNORE INTO main.diet_allergens (diet_id, allergen_id)'
                                     ' VALUES (?, ?);', (new_id, allergens[allergen_id]))

    def saved_views(self):
        # A view's state holds format / tag / diet names, not ids, so it
        # copies as it is.
        if 'saved_views' not in self.src_had['tables']:
            return
        have = self.index('saved_views', 'name')
        for row in self.src_rows('saved_views', 'COALESCE(sortOrder, id), id'):
            if _norm(row['name']) in have:
                self.report.kept['saved_views'].append(row['name'])
                continue
            have[_norm(row['name'])] = self.insert(
                'saved_views', row, sortOrder=self.next_order('saved_views') + 1)
            self.report.added['saved_views'].append(row['name'])

    def saved_comparisons(self):
        if 'saved_comparisons' not in self.src_had['tables']:
            return
        recipes = self.maps['recipes']
        have = self.index('saved_comparisons', 'name')
        for row in self.src_rows('saved_comparisons', 'COALESCE(sortOrder, id), id'):
            if _norm(row['name']) in have:
                self.report.kept['saved_comparisons'].append(row['name'])
                continue
            try:
                ids = [recipes[i] for i in json.loads(row['recipe_ids']) if i in recipes]
            except (TypeError, ValueError):
                ids = []
            have[_norm(row['name'])] = self.insert(
                'saved_comparisons', row, recipe_ids=json.dumps(ids),
                sortOrder=self.next_order('saved_comparisons') + 1)
            self.report.added['saved_comparisons'].append(row['name'])

    def vendor_items(self):
        '''Vendor item mappings, matched by their vendor key; the
        ingredient follows the ingredient map. Import history (batches)
        isn't merged.'''
        if 'vendor_items' not in self.src_had['tables']:
            return
        ingredients = self.maps['ingredients']
        have = {row[0] for row in self.con.execute('SELECT vendor_key FROM main.vendor_items;')}
        for row in self.src_rows('vendor_items', 'id'):
            label = ' '.join(filter(None, (row.get('description'), row.get('pack_size'))))
            if row['vendor_key'] in have:
                self.report.kept['vendor_items'].append(label)
                continue
            ing = ingredients.get(row['ingredient_id']) if row.get('ingredient_id') is not None else None
            status = row.get('status') if ing is not None or row.get('status') == 'ignored' else 'new'
            self.insert('vendor_items', row, ingredient_id=ing, status=status or 'new')
            have.add(row['vendor_key'])
            self.report.added['vendor_items'].append(label)

    def import_formats(self):
        if 'import_formats' not in self.src_had['tables']:
            return
        suppliers = self.maps['suppliers']
        have = self.index('import_formats', 'name')
        for row in self.src_rows('import_formats', 'id'):
            if _norm(row['name']) in have:
                self.report.kept['import_formats'].append(row['name'])
                continue
            try:
                settings = json.loads(row['settings'])
                aliases = settings.get('vendor_suppliers') or {}
                settings['vendor_suppliers'] = {k: suppliers[v] for k, v in aliases.items() if v in suppliers}
                text = json.dumps(settings)
            except (TypeError, ValueError, AttributeError):
                text = row['settings']
            have[_norm(row['name'])] = self.insert('import_formats', row, settings=text)
            self.report.added['import_formats'].append(row['name'])

    def scenarios(self):
        '''A new scenario comes with its rules, exclusions and prices,
        remapped; a rule whose ingredient or format didn't come along is
        dropped. A scenario already here (by name) keeps its own.'''
        if 'scenarios' not in self.src_had['tables']:
            return
        ingredients, recipes, tags = self.maps['ingredients'], self.maps['recipes'], self.maps['tags']

        def remap(value, m):
            return None if value is None else m.get(value, False)

        have = self.index('scenarios', 'name')
        for row in self.src_rows('scenarios', 'COALESCE(sortOrder, id), id'):
            if _norm(row['name']) in have:
                self.report.kept['scenarios'].append(row['name'])
                continue
            sid = self.insert('scenarios', row, sortOrder=self.next_order('scenarios') + 1)
            have[_norm(row['name'])] = sid
            rules = {}
            for rule in self.src_rows('scenario_rules', 'id'):
                if rule['scenario_id'] != row['id']:
                    continue
                vals = {'format_tag_id': remap(rule['format_tag_id'], tags),
                        'from_ingredient': remap(rule['from_ingredient'], ingredients),
                        'to_ingredient': remap(rule['to_ingredient'], ingredients)}
                if False in vals.values():
                    continue
                rules[rule['id']] = self.insert('scenario_rules', rule, scenario_id=sid, **vals)
            for ex in self.src_rows('scenario_exclusions', 'id'):
                if ex['scenario_id'] != row['id'] or ex['tag_id'] not in tags:
                    continue
                if ex['rule_id'] is not None and ex['rule_id'] not in rules:
                    continue
                self.insert('scenario_exclusions', ex, scenario_id=sid, tag_id=tags[ex['tag_id']],
                            rule_id=rules.get(ex['rule_id']))
            for p in self.src_rows('scenario_prices', 'rowid'):
                if p['scenario_id'] == row['id'] and p['recipe_id'] in recipes:
                    self.insert('scenario_prices', p, skip=(), scenario_id=sid, recipe_id=recipes[p['recipe_id']])
            self.report.added['scenarios'].append(row['name'])

    def run(self):
        for step in (self.suppliers, self.tags, self.allergens, self.ingredients, self.prices,
                     self.recipes, self.templates, self.diets, self.saved_views, self.saved_comparisons,
                     self.vendor_items, self.import_formats, self.portion_tools, self.print_branding,
                     self.scenarios):
            step()


def _num(value):
    '''Prices compare as numbers: 12 and 12.0 are the same price.'''
    try:
        return round(float(value), 6)
    except (TypeError, ValueError):
        return value


def restore_merge(path, db_path=None, images_dir=None, progress=None, safety=True, branding_dir=None,
                  recipe_images_dir=None, prefer=None, skip=None):
    '''Add what's in the backup to the library without changing or
    deleting anything here. Matched by name (tags by kind and name,
    diets by key or name); on a match the current one stays and the
    backup's is listed as kept. Photos are copied only where no file of
    that name exists. All or nothing: on any error the library is as it
    was. Unless safety is False, the current library is backed up
    first. Returns a MergeReport.

    For merging two changed copies: `prefer` {'ingredients'/'recipes':
    {normalized name}} takes the backup's version of those items over
    the one here (their components, tags and allergens too); `skip`
    leaves those out when they aren't here.'''
    db_path = db_path or config.DATABASE
    images_dir = images_dir or config.INGREDIENTS_PATH
    branding_dir = branding_dir or config.BRANDING_PATH
    recipe_images_dir = recipe_images_dir or config.RECIPE_IMAGES_PATH
    info = read_backup(path)
    report = MergeReport()
    with tempfile.TemporaryDirectory(prefix='rwmerge-') as tmp:
        incoming = _extract_db(info, tmp)
        src_had = _schema(incoming)
        src_had = {'tables': set(src_had['tables']), 'markers': set(src_had['migrations'])}
        setup.migrateDB(incoming)
        setup.migrateDB(db_path)
        if safety:
            _report(progress, 0, 1, 'Backing up your library first')
            report.safety = _safety_backup(db_path, images_dir, False, None)
        _report(progress, 0, 1, 'Merging')
        con = sqlite3.connect(db_path, isolation_level=None)
        try:
            con.execute('ATTACH DATABASE ? AS src;', (incoming,))
            con.execute('BEGIN IMMEDIATE;')
            try:
                _Merger(con, report, src_had, prefer, skip).run()
                con.execute('COMMIT;')
            except BaseException:
                con.execute('ROLLBACK;')
                raise
            con.execute('DETACH DATABASE src;')
        finally:
            con.close()
    missing = [n for n in info.image_names if not os.path.exists(os.path.join(images_dir, n))]
    if missing:
        report.images_copied = _copy_images(info, images_dir, missing, progress, overwrite=False)
    missing = [n for n in info.recipe_image_names
               if not os.path.exists(os.path.join(recipe_images_dir, n))]
    if missing:
        report.images_copied += _copy_images(info, recipe_images_dir, missing, progress, overwrite=False,
                                             prefix=_RECIPE_IMAGES_PREFIX)
    if info.logo_name and logo_file(branding_dir) is None:
        _copy_logo(info, branding_dir)
        report.logo_copied = True
    _report(progress, 1, 1, 'Done')
    return report
