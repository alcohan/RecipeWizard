'''GraphRemote and GraphClient against a scripted HTTP session: no
network, no tenant.'''
import json
import os

import pytest
import requests

from utilities.cloud import graph
from utilities.cloud.graph import GraphClient, GraphRemote
from utilities.cloud.remote import (
    NOT_MODIFIED, AuthRequired, Forbidden, NotFound, Offline, PreconditionFailed,
)

ROOT_URL = f'{graph.GRAPH}/drives/D1/root:/Shared%20Lib'


class Resp:
    def __init__(self, status=200, body=None, content=b'', headers=None):
        self.status_code = status
        self._body = body
        self.content = content
        self.headers = headers or {}
        self.reason = 'reason'

    def json(self):
        if self._body is None:
            raise ValueError('no json')
        return self._body

    def iter_content(self, _size):
        yield self.content

    def close(self):
        pass


class Session:
    '''Hands out scripted responses in order and records each request.'''

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, timeout=None, **kw):
        self.calls.append(dict(method=method, url=url, headers=headers or {}, **kw))
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def remote(*responses):
    session = Session(*responses)
    sleeps = []
    client = GraphClient(lambda: 'TOKEN', session=session, sleep=sleeps.append)
    return GraphRemote(client, 'D1', 'Shared Lib/'), session, sleeps


def test_paths_are_under_the_root_and_quoted():
    r, session, _ = remote(Resp(body={'eTag': 'e1'}), Resp(content=b'{}'))
    assert r.read('photos/a b#.png') == (b'{}', 'e1')
    assert session.calls[0]['url'] == f'{ROOT_URL}/photos/a%20b%23.png:'
    assert session.calls[1]['url'] == f'{ROOT_URL}/photos/a%20b%23.png:/content'
    assert session.calls[0]['headers']['Authorization'] == 'Bearer TOKEN'
    with pytest.raises(ValueError):
        r.read('../x')


def test_read_not_modified():
    r, session, _ = remote(Resp(304))
    assert r.read('current.json', if_none_match='e1') is NOT_MODIFIED
    assert session.calls[0]['headers']['If-None-Match'] == 'e1'
    r, _, _ = remote(Resp(body={'eTag': 'e1'}))            # same eTag without a 304
    assert r.read('current.json', if_none_match='e1') is NOT_MODIFIED


def test_write_conditions():
    r, session, _ = remote(Resp(201, body={'eTag': 'e2'}), Resp(200, body={'eTag': 'e3'}))
    assert r.write('current.json', b'{}', create_only=True) == 'e2'
    assert session.calls[0]['params'] == {'@microsoft.graph.conflictBehavior': 'fail'}
    assert 'If-Match' not in session.calls[0]['headers']
    assert r.write('current.json', b'{}', if_match='e2') == 'e3'
    assert session.calls[1]['headers']['If-Match'] == 'e2'


@pytest.mark.parametrize('status, error', [
    (401, AuthRequired), (403, Forbidden), (404, NotFound), (409, PreconditionFailed),
    (412, PreconditionFailed),
])
def test_errors_map(status, error):
    r, _, _ = remote(Resp(status, body={'error': {'message': 'nope'}}))
    with pytest.raises(error):
        r.write('x.json', b'')


def test_offline():
    r, _, _ = remote(requests.ConnectionError('down'))
    with pytest.raises(Offline):
        r.list('versions')


def test_throttling_retries_with_retry_after():
    r, session, sleeps = remote(Resp(429, headers={'Retry-After': '7'}), Resp(503),
                                Resp(200, body={'value': []}))
    assert r.list('versions') == []
    assert sleeps == [7.0, 2.0] and len(session.calls) == 3


def test_throttled_too_long_is_offline():
    r, _, _ = remote(*[Resp(503) for _ in range(graph.MAX_RETRIES + 1)])
    with pytest.raises(Offline):
        r.list('versions')


def test_list_pages_and_skips_folders():
    r, session, _ = remote(
        Resp(body={'value': [{'name': 'b.png', 'file': {}}, {'name': 'sub', 'folder': {}}],
                   '@odata.nextLink': f'{graph.GRAPH}/next'}),
        Resp(body={'value': [{'name': 'a.png', 'file': {}}]}))
    assert r.list('photos/ingredients') == ['a.png', 'b.png']
    assert session.calls[1]['url'] == f'{graph.GRAPH}/next' and session.calls[1]['params'] is None
    r, _, _ = remote(Resp(404))
    assert r.list('missing') == []


def test_delete_missing_is_fine():
    r, _, _ = remote(Resp(404))
    r.delete('versions/x.rwbackup')


def test_small_upload_is_one_put(tmp_path):
    f = tmp_path / 'small.bin'
    f.write_bytes(b'x' * 10)
    r, session, _ = remote(Resp(201, body={'eTag': 'e1'}))
    assert r.upload('versions/v.rwbackup', str(f), create_only=True) == 'e1'
    assert session.calls[0]['method'] == 'PUT' and session.calls[0]['data'] == b'x' * 10


def test_large_upload_uses_a_session_in_chunks(tmp_path):
    size = graph.CHUNK * 2 + 123
    f = tmp_path / 'big.bin'
    f.write_bytes(os.urandom(size))
    r, session, _ = remote(Resp(200, body={'uploadUrl': 'https://upload'}),
                           Resp(202, body={}), Resp(202, body={}), Resp(201, body={'eTag': 'e9'}))
    assert r.upload('versions/v.rwbackup', str(f), create_only=True) == 'e9'
    create, *chunks = session.calls
    assert create['url'].endswith(':/createUploadSession')
    assert create['json'] == {'item': {'@microsoft.graph.conflictBehavior': 'fail'}}
    ranges = [c['headers']['Content-Range'] for c in chunks]
    assert ranges == [f'bytes 0-{graph.CHUNK - 1}/{size}',
                      f'bytes {graph.CHUNK}-{2 * graph.CHUNK - 1}/{size}',
                      f'bytes {2 * graph.CHUNK}-{size - 1}/{size}']
    assert all('Authorization' not in c['headers'] for c in chunks)
    assert graph.CHUNK % (320 * 1024) == 0


def test_failed_upload_session_is_cancelled(tmp_path):
    f = tmp_path / 'big.bin'
    f.write_bytes(b'x' * (graph.SIMPLE_UPLOAD_LIMIT + 1))
    r, session, _ = remote(Resp(200, body={'uploadUrl': 'https://upload'}),
                           requests.ConnectionError('dropped'), Resp(204))
    with pytest.raises(Offline):
        r.upload('versions/v.rwbackup', str(f))
    assert session.calls[-1]['method'] == 'DELETE' and session.calls[-1]['url'] == 'https://upload'


def test_download_writes_the_file(tmp_path):
    r, _, _ = remote(Resp(200, content=b'abc'))
    out = tmp_path / 'out.bin'
    r.download('versions/v.rwbackup', str(out))
    assert out.read_bytes() == b'abc'


# --- auth (no tenant: a stand-in for the MSAL app) --------------------------

class FakeMsal:
    def __init__(self, accounts=(), silent=None, interactive=None):
        self.accounts = list(accounts)
        self.silent = silent
        self.interactive = interactive
        self.removed = []

    def get_accounts(self, username=None):
        return [a for a in self.accounts if username in (None, a['username'])]

    def acquire_token_silent(self, scopes, account):
        return self.silent

    def acquire_token_interactive(self, scopes, **kw):
        self.kw = kw
        return self.interactive

    def remove_account(self, account):
        self.removed.append(account)


def _conn():
    from utilities.cloud.connection import Connection
    return Connection(tenant='example.onmicrosoft.com', client_id='00000000-0000-0000-0000-000000000001',
                      drive_id='D1', root='R')


def test_token_needs_an_account():
    from utilities.cloud.auth import Auth
    auth = Auth(_conn(), app=FakeMsal())
    with pytest.raises(AuthRequired):
        auth.token()
    auth = Auth(_conn(), app=FakeMsal([{'username': 'a@example.com'}], silent={'error': 'x'}))
    with pytest.raises(AuthRequired):
        auth.token()
    auth = Auth(_conn(), app=FakeMsal([{'username': 'a@example.com'}], silent={'access_token': 'T'}))
    assert auth.token() == 'T'


def test_sign_in_remembers_the_user():
    from utilities.cloud.auth import Auth, AuthError
    claims = {'name': 'Adrian', 'preferred_username': 'a@example.com'}
    app = FakeMsal([{'username': 'a@example.com'}],
                   interactive={'access_token': 'T', 'id_token_claims': claims})
    auth = Auth(_conn(), app=app)
    assert auth.sign_in(1234) == {'name': 'Adrian', 'upn': 'a@example.com'}
    assert app.kw['parent_window_handle'] == 1234
    assert auth.scopes == ['https://graph.microsoft.com/Lists.SelectedOperations.Selected',
                           'https://graph.microsoft.com/User.Read']
    app.interactive = {'error': 'access_denied', 'error_description': 'User cancelled'}
    with pytest.raises(AuthError, match='cancelled'):
        auth.sign_in()
    auth.sign_out()
    assert app.removed == [{'username': 'a@example.com'}]
    assert auth.username is None and auth.display_name is None


def test_declined_scope_is_explained():
    from utilities.cloud.auth import Auth, AuthError
    app = FakeMsal(interactive={'error': 'x', 'error_description':
                                "Token response failed because declined scopes are present:'(pii)'."})
    with pytest.raises(AuthError, match='Grant admin consent'):
        Auth(_conn(), app_factory=lambda broker: app).sign_in()     # browser declines too


def test_windows_refusal_falls_back_to_the_browser():
    from utilities.cloud.auth import Auth
    claims = {'name': 'Adrian', 'preferred_username': 'a@example.com'}
    declined = {'error': 'x', 'error_description': 'Token response failed because declined scopes are present'}
    browser = FakeMsal([{'username': 'a@example.com'}],
                       interactive={'access_token': 'T', 'refresh_token': 'R', 'id_token_claims': claims})
    apps = {True: FakeMsal(interactive=declined), False: browser}
    auth = Auth(_conn(), app_factory=lambda broker: apps[broker])
    assert auth.stays_signed_in is None
    assert auth.sign_in() == {'name': 'Adrian', 'upn': 'a@example.com'}
    assert auth.broker is False and auth.app is browser and auth.stays_signed_in is True


def test_other_failures_dont_fall_back():
    from utilities.cloud.auth import Auth, AuthError
    apps = {True: FakeMsal(interactive={'error': 'access_denied', 'error_description': 'User cancelled'})}
    auth = Auth(_conn(), app_factory=lambda broker: apps[broker])
    with pytest.raises(AuthError, match='cancelled'):
        auth.sign_in()
    assert auth.broker is True


def test_token_never_leaves_graph():
    from utilities.cloud.remote import RemoteError
    r, session, _ = remote(Resp(body={'value': [], '@odata.nextLink': 'https://evil.example/next'}))
    with pytest.raises(RemoteError, match='outside Microsoft Graph'):
        r.list('versions')
    assert len(session.calls) == 1                    # the foreign page was never requested


def test_upload_url_must_be_https(tmp_path):
    from utilities.cloud.remote import RemoteError
    f = tmp_path / 'big.bin'
    f.write_bytes(b'x' * (graph.SIMPLE_UPLOAD_LIMIT + 1))
    r, _, _ = remote(Resp(200, body={'uploadUrl': 'http://upload'}))
    with pytest.raises(RemoteError, match='non-https'):
        r.upload('versions/v.rwbackup', str(f))


def test_network_errors_are_offline(tmp_path):
    def no_network():
        raise requests.ConnectionError('no route')
    client = GraphClient(no_network, session=Session(), sleep=lambda s: None)
    with pytest.raises(Offline):
        GraphRemote(client, 'D1', 'R').list('versions')

    class Dropped(Resp):
        def iter_content(self, _size):
            yield b'abc'
            raise requests.exceptions.ChunkedEncodingError('dropped')

    r, _, _ = remote(Dropped(200))
    out = tmp_path / 'out.bin'
    with pytest.raises(Offline):
        r.download('versions/v.rwbackup', str(out))
    assert not out.exists() and not (tmp_path / 'out.bin.part').exists()


def test_unreadable_reply_is_a_remote_error():
    from utilities.cloud.remote import RemoteError
    r, _, _ = remote(Resp(200, body=None))
    with pytest.raises(RemoteError, match='unreadable'):
        r.list('versions')
