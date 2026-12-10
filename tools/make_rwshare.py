'''Write a shared-library connection file (.rwshare) from the IDs
collected during tenant setup.

    python tools/make_rwshare.py [--out PATH]

Asks for each value (or pass them as --tenant, --client-id, --site-id,
--drive-id, --root, --label, --scope), checks them the same way the app
does, and writes the file. By default it goes to your Documents folder,
never into the repo: the file names your tenant, and the repo is public.
'''
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities.cloud import connection as cf  # noqa: E402

FIELDS = (
    ('tenant', 'Tenant ID (Directory ID) or primary domain'),
    ('client_id', 'Application (client) ID'),
    ('site_id', 'Site ID (host,site-guid,web-guid)'),
    ('drive_id', 'Drive ID of the document library (b!…)'),
    ('root', 'Folder inside the library (blank = library root)'),
    ('label', 'Name people see, e.g. Culinary › RecipeWizard'),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for key, help_text in FIELDS:
        parser.add_argument('--' + key.replace('_', '-'), dest=key, help=help_text)
    parser.add_argument('--scope', choices=cf.SCOPES, default=cf.DEFAULT_SCOPE)
    parser.add_argument('--out', help='where to write the file')
    args = parser.parse_args()

    values = {'format': cf.FORMAT, 'version': cf.FORMAT_VERSION, 'scope': args.scope}
    for key, prompt in FIELDS:
        value = getattr(args, key)
        if value is None:
            value = input(f'{prompt}: ').strip()
        values[key] = value
    try:
        conn = cf.parse_connection(values)
    except cf.ConnectionFileError as exc:
        print(f'Not written: {exc}')
        return 1

    out = args.out or os.path.join(os.path.expanduser('~'), 'Documents', cf.default_filename(conn))
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.abspath(out).lower().startswith(repo.lower() + os.sep):
        print('Not written: keep the connection file outside the repo (it names your tenant).')
        return 1
    if not out.lower().endswith(cf.EXTENSION):
        out += cf.EXTENSION
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    cf.write_connection(conn, out)
    print(f'Wrote {out}')
    print(f'Next: python tools/graph_probe.py "{out}"')
    return 0


if __name__ == '__main__':
    sys.exit(main())
