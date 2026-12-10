'''Remote storage for the shared library: the few file operations sync
needs, with optimistic concurrency.

    read(path, if_none_match=None)  -> (bytes, etag) | NOT_MODIFIED     NotFound
    write(path, data, if_match=None, create_only=False) -> etag         PreconditionFailed
    upload(path, local_file, create_only=False) -> etag                 PreconditionFailed
    download(path, local_file)                                          NotFound
    list(folder)                    -> [file names]   ([] if the folder doesn't exist)
    delete(path)                                      (missing is fine)

Paths are relative to the shared root, '/'-separated. `if_match` makes a
write fail with PreconditionFailed unless the file's etag still matches
(someone else wrote it since); `create_only` fails if the file exists.
Any call may raise Offline, AuthRequired or Forbidden.

FolderRemote keeps the files in a local folder, for tests and offline
development. GraphRemote (SharePoint) arrives with the Graph client.
'''
import hashlib
import os
import shutil


class RemoteError(Exception):
    pass


class Offline(RemoteError):
    '''No network, or the service didn't answer.'''


class AuthRequired(RemoteError):
    '''Signed out, or the sign-in needs the user again.'''


class Forbidden(RemoteError):
    '''The signed-in user (or the app) isn't allowed to do this.'''


class NotFound(RemoteError):
    pass


class PreconditionFailed(RemoteError):
    '''The file changed since `if_match` was read, or exists for a
    `create_only` write.'''


NOT_MODIFIED = object()


class Remote:
    def read(self, path, if_none_match=None):
        raise NotImplementedError

    def write(self, path, data, if_match=None, create_only=False):
        raise NotImplementedError

    def upload(self, path, local_file, create_only=False):
        raise NotImplementedError

    def download(self, path, local_file):
        raise NotImplementedError

    def list(self, folder):
        raise NotImplementedError

    def delete(self, path):
        raise NotImplementedError


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class FolderRemote(Remote):
    '''Remote storage in a local folder. The etag is the content hash.

    `offline` and `readonly` simulate the network being down and a
    viewer's permissions, for tests.'''

    def __init__(self, root):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.offline = False
        self.readonly = False

    def _path(self, path):
        parts = [p for p in str(path).split('/') if p]
        if not parts or any(p in ('.', '..') or '\\' in p for p in parts):
            raise ValueError(f'Bad remote path: {path!r}')
        return os.path.join(self.root, *parts)

    def _check(self, writing=False):
        if self.offline:
            raise Offline('Offline')
        if writing and self.readonly:
            raise Forbidden('Read-only access')

    def _etag(self, full):
        with open(full, 'rb') as fh:
            return _sha(fh.read())

    def _guard(self, full, if_match, create_only):
        exists = os.path.isfile(full)
        if create_only and exists:
            raise PreconditionFailed('Already exists')
        if if_match is not None and (not exists or self._etag(full) != if_match):
            raise PreconditionFailed('Changed since it was read')

    def read(self, path, if_none_match=None):
        self._check()
        full = self._path(path)
        if not os.path.isfile(full):
            raise NotFound(path)
        with open(full, 'rb') as fh:
            data = fh.read()
        etag = _sha(data)
        if if_none_match is not None and etag == if_none_match:
            return NOT_MODIFIED
        return data, etag

    def write(self, path, data, if_match=None, create_only=False):
        self._check(writing=True)
        full = self._path(path)
        self._guard(full, if_match, create_only)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full + '.part', 'wb') as fh:
            fh.write(data)
        os.replace(full + '.part', full)
        return _sha(data)

    def upload(self, path, local_file, create_only=False):
        self._check(writing=True)
        full = self._path(path)
        self._guard(full, None, create_only)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        shutil.copyfile(local_file, full + '.part')
        os.replace(full + '.part', full)
        return self._etag(full)

    def download(self, path, local_file):
        self._check()
        full = self._path(path)
        if not os.path.isfile(full):
            raise NotFound(path)
        shutil.copyfile(full, local_file)

    def list(self, folder):
        self._check()
        full = self._path(folder)
        try:
            return sorted(n for n in os.listdir(full)
                          if os.path.isfile(os.path.join(full, n)) and not n.endswith('.part'))
        except FileNotFoundError:
            return []

    def delete(self, path):
        self._check(writing=True)
        full = self._path(path)
        if os.path.isfile(full):
            os.remove(full)
