'''Signing in to the organization's Microsoft account for the shared
library, with MSAL.

On Windows, sign-in goes through the Web Account Manager (WAM): the
account already signed in to Windows is offered with no browser, and the
tenant's MFA and Conditional Access are handled by Windows. Elsewhere,
or if the broker isn't available, MSAL opens the system browser.

WAM is stricter than the browser: if the token leaves out any scope that
was asked for (MSAL adds openid, profile and offline_access itself), it
fails with "declined scopes". When that happens sign_in() tries once
more through the browser and stays on the browser from then on
(`broker` turns False; the caller remembers it for next time).

Tokens are cached so sign-in is rare: by WAM itself, and otherwise in a
file encrypted for this Windows user (msal-extensions, DPAPI).

No Qt here. sign_in() blocks until the user finishes, so the GUI calls
it off the UI thread with its window handle.

    auth = Auth(connection, cache_path, username=None, broker=True)
    auth.sign_in(parent_hwnd) -> {'name', 'upn'}     AuthError
    auth.token()              -> access token        AuthRequired
    auth.user()               -> {'name', 'upn'} | None
    auth.sign_out()
'''
import msal

from utilities.cloud.remote import AuthRequired

GRAPH_SCOPE = 'https://graph.microsoft.com/{}'


class AuthError(Exception):
    '''Sign-in didn't complete (cancelled, blocked by policy, offline).
    `detail` is Microsoft's own message, for diagnosis.'''

    def __init__(self, message, detail=''):
        super().__init__(message)
        self.detail = detail


def _cache(path):
    '''A token cache persisted to `path`, encrypted for this user; an
    in-memory one if that isn't possible.'''
    if not path:
        return msal.SerializableTokenCache()
    try:
        from msal_extensions import PersistedTokenCache, build_encrypted_persistence
        return PersistedTokenCache(build_encrypted_persistence(path))
    except Exception:
        return msal.SerializableTokenCache()


def _declined(detail):
    lower = (detail or '').lower()
    return 'declined scope' in lower or 'apicontractviolation' in lower


def _explain(detail):
    '''A sign-in failure in plain words where we recognize it.'''
    first = (detail or 'cancelled').splitlines()[0]
    lower = first.lower()
    if _declined(first) or 'aadsts65001' in lower:
        return ("the organization hasn't approved all of this app's permissions. In the app registration, "
                'check the delegated Microsoft Graph permissions, then Grant admin consent')
    if 'aadsts700016' in lower or 'aadsts90002' in lower:
        return 'the app or tenant in the connection file was not found'
    if 'aadsts50011' in lower:
        return "the app registration's redirect URIs don't match"
    return first


def scopes_for(connection):
    # Both fully qualified, so WAM compares like with like. openid,
    # profile and offline_access are added by MSAL itself.
    return [GRAPH_SCOPE.format(connection.scope), GRAPH_SCOPE.format('User.Read')]


class Auth:
    def __init__(self, connection, cache_path=None, username=None, display_name=None, app=None,
                 broker=True, app_factory=None):
        self.scopes = scopes_for(connection)
        self.username = username or None
        self.display_name = display_name or None
        self.broker = broker
        self.last_result = {}
        if app_factory is None:
            cache = _cache(cache_path)

            def app_factory(use_broker):
                return msal.PublicClientApplication(
                    connection.client_id,
                    authority=f'https://login.microsoftonline.com/{connection.tenant}',
                    token_cache=cache,
                    enable_broker_on_windows=use_broker,
                )
        self._app_factory = app_factory
        self.app = app or app_factory(broker)

    def _account(self):
        accounts = self.app.get_accounts(username=self.username) if self.username \
            else self.app.get_accounts()
        return accounts[0] if accounts else None

    def user(self):
        account = self._account()
        if account is None:
            return None
        upn = account.get('username') or self.username or ''
        return {'name': self.display_name or upn, 'upn': upn}

    def _remember(self, result):
        claims = result.get('id_token_claims') or {}
        self.username = claims.get('preferred_username') or self.username
        self.display_name = claims.get('name') or self.display_name

    def token(self):
        '''An access token without asking the user, or AuthRequired.'''
        account = self._account()
        if account is None:
            raise AuthRequired('Sign in to use the shared library.')
        result = self.app.acquire_token_silent(self.scopes, account=account)
        if result and 'access_token' in result:
            self._remember(result)
            return result['access_token']
        detail = (result or {}).get('error_description') or 'Sign in again to use the shared library.'
        raise AuthRequired(detail.splitlines()[0])

    def _interactive(self, hwnd):
        '''(result, error detail); result is None on failure.'''
        try:
            result = self.app.acquire_token_interactive(
                self.scopes, parent_window_handle=hwnd, login_hint=self.username,
                prompt=None if self.username else 'select_account')
        except Exception as exc:
            return None, str(exc)
        if 'access_token' not in result:
            return None, result.get('error_description') or result.get('error') or 'cancelled'
        return result, ''

    def sign_in(self, parent_hwnd=None):
        '''Interactive sign-in; blocks until the user is done.'''
        hwnd = parent_hwnd or msal.PublicClientApplication.CONSOLE_WINDOW_HANDLE
        result, detail = self._interactive(hwnd)
        if result is None and self.broker and _declined(detail):
            # WAM refused a token the browser flow accepts; use the browser.
            self.broker = False
            self.app = self._app_factory(False)
            result, detail = self._interactive(hwnd)
        if result is None:
            raise AuthError(f'Sign-in failed: {_explain(detail)}.', detail)
        self.last_result = result
        self._remember(result)
        return self.user() or {'name': self.display_name or self.username, 'upn': self.username}

    @property
    def stays_signed_in(self):
        '''True/False after a browser sign-in (a refresh token came
        back or not); None with WAM, which keeps its own.'''
        if self.broker:
            return None
        return bool(self.last_result.get('refresh_token'))

    def sign_out(self):
        for account in self.app.get_accounts():
            self.app.remove_account(account)
        self.username = None
        self.display_name = None
