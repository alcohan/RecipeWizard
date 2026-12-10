'''Check that a shared library's permissions cover everything sync does.

    python tools/graph_probe.py path/to/library.rwshare [--scope Sites.Selected]

Signs in (the Windows account picker or a browser), then works in a
throwaway `_probe` folder under the connection's root:

    write (create only), create-only again (must be refused), read,
    read unchanged (must be "not modified"), write with the current eTag,
    write with a stale eTag (must be refused), large upload (upload session),
    list, download, delete

and prints PASS or FAIL for each, with SharePoint's message on a FAIL.
Prints no IDs or tokens. Run it with the permission the connection file
names first; if anything fails, try `--scope Sites.Selected`.
'''
import argparse
import dataclasses
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities.cloud import connection as cf  # noqa: E402
from utilities.cloud.auth import Auth, AuthError  # noqa: E402
from utilities.cloud.graph import SIMPLE_UPLOAD_LIMIT, GraphClient, GraphRemote  # noqa: E402
from utilities.cloud.remote import NOT_MODIFIED, PreconditionFailed  # noqa: E402

FOLDER = '_probe'


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('rwshare')
    parser.add_argument('--scope', choices=cf.SCOPES, help='override the permission in the file')
    parser.add_argument('--browser', action='store_true',
                        help='sign in through the browser instead of the Windows account picker')
    args = parser.parse_args()

    try:
        conn = cf.read_connection(os.path.expanduser(os.path.expandvars(args.rwshare)))
    except cf.ConnectionFileError as exc:
        print(exc)
        return 1
    if args.scope:
        conn = dataclasses.replace(conn, scope=args.scope)
    print(f'Library: {conn.display_name}   Permission: {conn.scope}')
    auth = Auth(conn, cache_path=None, broker=not args.browser)
    try:
        user = auth.sign_in()
    except AuthError as exc:
        print(exc)
        print(f'\nMicrosoft said: {exc.detail}')
        print(f'Requested: {", ".join(auth.scopes)}')
        return 1
    print(f'Signed in as {user["upn"]}' + ('' if auth.broker else ' (browser)'))
    print(f'Granted: {auth.last_result.get("scope") or "(not reported)"}')
    stays = auth.stays_signed_in
    print('Stays signed in: ' + ('kept by Windows' if stays is None else 'yes' if stays else
                                 'NO (offline_access not granted; sign-in will be asked for hourly)'))
    print()
    remote = GraphRemote(GraphClient(auth.token), conn.drive_id, conn.root)

    results = []

    def step(name, fn):
        try:
            fn()
            results.append(True)
            print(f'  PASS  {name}')
        except Exception as exc:
            results.append(False)
            print(f'  FAIL  {name}: {exc.__class__.__name__}: {exc}')

    state = {}
    path = f'{FOLDER}/probe.json'

    def create():
        state['etag'] = remote.write(path, b'{"probe": 1}', create_only=True)
        assert state['etag'], 'no eTag returned'

    def create_again():
        try:
            remote.write(path, b'{}', create_only=True)
        except PreconditionFailed:
            return
        raise AssertionError('an existing file was overwritten')

    def read():
        data, etag = remote.read(path)
        assert data == b'{"probe": 1}', 'content differs'
        state['etag'] = etag

    def read_unchanged():
        assert remote.read(path, if_none_match=state['etag']) is NOT_MODIFIED, 'came back as changed'

    def write_matching():
        state['old'] = state['etag']
        state['etag'] = remote.write(path, b'{"probe": 2}', if_match=state['etag'])

    def write_stale():
        try:
            remote.write(path, b'{"probe": 3}', if_match=state['old'])
        except PreconditionFailed:
            return
        raise AssertionError('a stale eTag was accepted')

    tmp = tempfile.mkdtemp(prefix='rwprobe-')
    big = os.path.join(tmp, 'big.bin')
    with open(big, 'wb') as fh:
        fh.write(os.urandom(SIMPLE_UPLOAD_LIMIT + 3 * 1024 * 1024))

    def upload_session():
        remote.upload(f'{FOLDER}/big.bin', big, create_only=True)

    def listing():
        names = remote.list(FOLDER)
        assert {'probe.json', 'big.bin'} <= set(names), f'listed {names}'

    def download():
        out = os.path.join(tmp, 'back.bin')
        remote.download(f'{FOLDER}/big.bin', out)
        assert os.path.getsize(out) == os.path.getsize(big), 'size differs'

    def delete():
        remote.delete(path)
        remote.delete(f'{FOLDER}/big.bin')
        assert remote.list(FOLDER) == [], 'files left behind'

    step('write, create only', create)
    step('create only again is refused', create_again)
    step('read', read)
    step('read unchanged is "not modified"', read_unchanged)
    step('write with current eTag', write_matching)
    step('write with stale eTag is refused', write_stale)
    step('large upload (upload session)', upload_session)
    step('list folder', listing)
    step('download', download)
    step('delete', delete)

    ok = all(results)
    print(f'\n{"All checks passed." if ok else "Some checks failed."} '
          f'The empty {FOLDER} folder can be deleted in SharePoint.')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
