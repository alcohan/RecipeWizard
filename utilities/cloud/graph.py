'''Microsoft Graph for the shared library: a thin HTTP client and
GraphRemote, the Remote (see remote.py) backed by one SharePoint
document library.

Every call is addressed by path under the library's drive:

    /drives/{drive_id}/root:/{root}/{path}:

so the app never searches sites or resolves sharing links, and needs no
permission beyond the one library (Lists.SelectedOperations.Selected or
Sites.Selected).

Concurrency is SharePoint's own: writes carry If-Match with the item's
eTag (412 when someone changed it) or conflictBehavior=fail (409 when it
exists); both surface as PreconditionFailed. Reads ask with
If-None-Match, so an unchanged current.json is a 304.

Throttling (429) and service hiccups (503/504) are retried, honoring
Retry-After. Files over 4 MB go up in an upload session, in chunks of
5 MiB (a multiple of 320 KiB, as Graph requires).

No Qt here.
'''
import os
import time
from urllib.parse import quote

import requests

from utilities.cloud.remote import (
    NOT_MODIFIED, AuthRequired, Forbidden, NotFound, Offline, PreconditionFailed, Remote, RemoteError,
)

GRAPH = 'https://graph.microsoft.com/v1.0'
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024
CHUNK = 16 * 320 * 1024          # 5 MiB
TIMEOUT = 30
RETRY_STATUSES = (429, 503, 504)
MAX_RETRIES = 4


def _error_text(resp):
    try:
        err = resp.json().get('error') or {}
        return err.get('message') or err.get('code') or resp.reason
    except ValueError:
        return resp.reason or f'HTTP {resp.status_code}'


def _json(resp):
    try:
        return resp.json()
    except ValueError as exc:
        raise RemoteError('SharePoint sent an unreadable reply.') from exc


class GraphClient:
    '''Requests to Graph with a bearer token from `token_provider()`.
    Maps failures onto the Remote errors.'''

    def __init__(self, token_provider, session=None, sleep=time.sleep, timeout=TIMEOUT):
        self.token_provider = token_provider
        self.session = session or requests.Session()
        self.sleep = sleep
        self.timeout = timeout

    def request(self, method, url, *, headers=None, auth=True, ok=(), **kwargs):
        '''The response, after retries. Statuses in `ok` (e.g. 304, 404)
        come back instead of raising.

        The bearer token only ever goes to Graph itself: a URL handed
        back in a response (a next page, an upload session) is refused
        if it points anywhere else, and pre-authorized URLs go without
        the token (auth=False) and only over https.'''
        if auth and not url.startswith(GRAPH + '/'):
            raise RemoteError('Refused to send the sign-in token outside Microsoft Graph.')
        if not url.startswith('https://'):
            raise RemoteError('Refused a non-https SharePoint address.')
        for attempt in range(MAX_RETRIES + 1):
            h = dict(headers or {})
            try:
                if auth:      # a token refresh goes over the network too
                    h['Authorization'] = f'Bearer {self.token_provider()}'
                resp = self.session.request(method, url, headers=h, timeout=self.timeout, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise Offline("Couldn't reach SharePoint.") from exc
            status = resp.status_code
            if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                self.sleep(self._retry_after(resp, attempt))
                continue
            if status in ok or status < 300:
                return resp
            if status == 401:
                raise AuthRequired('Sign in again to use the shared library.')
            if status == 403:
                raise Forbidden(_error_text(resp))
            if status == 404:
                raise NotFound(_error_text(resp))
            if status in (409, 412):
                raise PreconditionFailed(_error_text(resp))
            if status in RETRY_STATUSES:
                raise Offline('SharePoint is busy. Try again in a few minutes.')
            raise RemoteError(f'SharePoint error {status}: {_error_text(resp)}')
        raise RemoteError('SharePoint request failed.')   # unreachable

    @staticmethod
    def _retry_after(resp, attempt):
        try:
            return min(float(resp.headers.get('Retry-After')), 60.0)
        except (TypeError, ValueError):
            return min(2.0 ** attempt, 30.0)


class GraphRemote(Remote):
    def __init__(self, client, drive_id, root=''):
        self.client = client
        self.drive_id = drive_id
        self.root = root.strip('/')

    def _item(self, path):
        parts = [p for p in str(path).split('/') if p]
        if any(p in ('.', '..') or '\\' in p for p in parts):
            raise ValueError(f'Bad remote path: {path!r}')
        full = '/'.join(([self.root] if self.root else []) + parts)
        if not full:
            return f'{GRAPH}/drives/{self.drive_id}/root'
        return f'{GRAPH}/drives/{self.drive_id}/root:/{quote(full, safe="/")}:'

    # --- reading ---------------------------------------------------------

    def _meta(self, path, if_none_match=None):
        headers = {'If-None-Match': if_none_match} if if_none_match else None
        resp = self.client.request(
            'GET', self._item(path), headers=headers, ok=(304,),
            params={'$select': 'eTag,size,@microsoft.graph.downloadUrl'})
        if resp.status_code == 304:
            return None
        return _json(resp)

    def read(self, path, if_none_match=None):
        meta = self._meta(path, if_none_match)
        if meta is None or (if_none_match and meta.get('eTag') == if_none_match):
            return NOT_MODIFIED
        resp = self.client.request('GET', self._item(path) + '/content')
        return resp.content, meta.get('eTag')

    def download(self, path, local_file):
        resp = self.client.request('GET', self._item(path) + '/content', stream=True)
        part = local_file + '.part'
        try:
            with open(part, 'wb') as fh:
                try:
                    for block in resp.iter_content(1 << 20):
                        fh.write(block)
                except requests.RequestException as exc:     # dropped mid-file
                    raise Offline("Couldn't reach SharePoint.") from exc
            os.replace(part, local_file)
        except BaseException:
            if os.path.exists(part):
                os.remove(part)
            raise
        finally:
            resp.close()

    def list(self, folder):
        url = self._item(folder) + '/children'
        params = {'$select': 'name,file', '$top': '999'}
        names = []
        while url:
            resp = self.client.request('GET', url, params=params, ok=(404,))
            if resp.status_code == 404:
                return []
            body = _json(resp)
            names += [v['name'] for v in body.get('value', []) if 'file' in v]
            url, params = body.get('@odata.nextLink'), None
        return sorted(names)

    # --- writing ---------------------------------------------------------

    @staticmethod
    def _conditions(if_match, create_only):
        headers, params = {}, {}
        if if_match is not None:
            headers['If-Match'] = if_match
        if create_only:
            params['@microsoft.graph.conflictBehavior'] = 'fail'
        return headers, params

    def write(self, path, data, if_match=None, create_only=False):
        headers, params = self._conditions(if_match, create_only)
        headers['Content-Type'] = 'application/octet-stream'
        resp = self.client.request('PUT', self._item(path) + '/content',
                                   headers=headers, params=params, data=data)
        return _json(resp).get('eTag')

    def upload(self, path, local_file, create_only=False):
        size = os.path.getsize(local_file)
        if size <= SIMPLE_UPLOAD_LIMIT:
            with open(local_file, 'rb') as fh:
                return self.write(path, fh.read(), create_only=create_only)
        body = {'item': {'@microsoft.graph.conflictBehavior': 'fail' if create_only else 'replace'}}
        session = _json(self.client.request('POST', self._item(path) + '/createUploadSession', json=body))
        upload_url = session['uploadUrl']
        try:
            with open(local_file, 'rb') as fh:
                start = 0
                while start < size:
                    chunk = fh.read(CHUNK)
                    end = start + len(chunk) - 1
                    # The upload URL is pre-authorized; Graph rejects a
                    # bearer token on it.
                    resp = self.client.request(
                        'PUT', upload_url, auth=False, data=chunk,
                        headers={'Content-Length': str(len(chunk)),
                                 'Content-Range': f'bytes {start}-{end}/{size}'})
                    start = end + 1
        except BaseException:
            try:
                self.client.request('DELETE', upload_url, auth=False, ok=(404,))
            except RemoteError:
                pass
            raise
        return _json(resp).get('eTag')

    def delete(self, path):
        self.client.request('DELETE', self._item(path), ok=(404,))
