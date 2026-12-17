# -*- coding: utf-8 -*-
"""
    app.utils.security
    ~~~~~~~~~~~~~~~~~~~~
    Security module — refactored LDAP connection

      * LDAPLoginManager uses init_config(dict) loaded from config_ldap.py
      * Server + Connection are built explicitly via ldap3 so every step
        is logged and failures are obvious
      * authenticate() logs which bind strategy was chosen and why
      * get_user_info_for_username() logs the exact filter and base DN used
      * A new probe function test_ldap_connection() can be called on startup
        to verify connectivity before the first real login attempt
    
"""

import logging
from flask import current_app, g, request
from werkzeug.local import LocalProxy
from flask_principal import Identity, identity_changed
from flask_security.utils import verify_and_update_password, verify_password
from flask_ldap3_login import LDAP3LoginManager, AuthenticationResponse, AuthenticationResponseStatus
from ldap3 import (Server, Connection, Tls, ALL, ALL_ATTRIBUTES, SUBTREE, SIMPLE, AUTO_BIND_NO_TLS,
                   AUTO_BIND_TLS_BEFORE_BIND)
from ldap3.utils.conv import escape_filter_chars
from ldap3.core.exceptions import LDAPBindError
from ldap3.utils.dn import escape_rdn
from sqlalchemy import func
from . import constants, tokens, utc_now

logger = logging.getLogger(__name__)

# Emitted at import time — confirms this module was loaded by the app.
# If SCALARGIS_LDAP_AUTHENTICATION=True this line must appear in startup logs.
logger.info("=== security.py loaded — LDAP-aware security module active ===")

# List for handling configured LDAP domains
ldap_managers = []

LDAP_SUCCESS = 'success'
LDAP_REFUSED = 'refused'
LDAP_NOT_FOUND = 'not_found'
LDAP_UNREACHABLE = 'unreachable'

# Convenient references
_security = LocalProxy(lambda: current_app.extensions['security'])
user_datastore = LocalProxy(lambda: current_app.extensions['security'].datastore)

LDAP_DEFAULTS = {
    'LDAP_PORT': 389, 'LDAP_HOST': None, 'LDAP_USE_SSL': False, 'LDAP_READONLY': True, 'LDAP_CHECK_NAMES': True,
    'LDAP_BIND_DIRECT_CREDENTIALS': False, 'LDAP_BIND_DIRECT_PREFIX': '', 'LDAP_BIND_DIRECT_SUFFIX': '',
    'LDAP_BIND_DIRECT_GET_USER_INFO': True, 'LDAP_ALWAYS_SEARCH_BIND': False, 'LDAP_BASE_DN': '',
    'LDAP_BIND_USER_DN': None, 'LDAP_BIND_USER_PASSWORD': None, 'LDAP_SEARCH_FOR_GROUPS': True,
    'LDAP_FAIL_AUTH_ON_MULTIPLE_FOUND': False, 'LDAP_USER_DN': '', 'LDAP_GROUP_DN': '',
    'LDAP_BIND_AUTHENTICATION_TYPE': 'SIMPLE', 'LDAP_USER_SEARCH_SCOPE': 'LEVEL',
    'LDAP_USER_OBJECT_FILTER': '(objectclass=person)', 'LDAP_USER_LOGIN_ATTR': 'uid', 'LDAP_USER_RDN_ATTR': 'uid',
    'LDAP_GET_USER_ATTRIBUTES': ALL_ATTRIBUTES,
    'LDAP_CONNECT_TIMEOUT': 10, 'LDAP_RECEIVE_TIMEOUT': 10,
}

LDAP_TRANSPORT_FAULTS = ('strongerAuthRequired', 'confidentialityRequired')

authorizations = {
    'apikey': {
        'type': 'apiKey',
        'in': 'header',
        'name': 'X-API-KEY'
    }
}


# ---------------------------------------------------------------------------
# LDAPLoginManager — explicit connection + rich debug logging
# ---------------------------------------------------------------------------

class LDAPLoginManager(LDAP3LoginManager):
    """
    Overrides LDAP3LoginManager.

    Key fix: the parent class's `connection` property stores state on the
    Flask app context via `ldap3_manager_connections`. That attribute only
    exists when the manager is registered with init_app(app). Scalargis uses
    init_config(dict) instead, so the attribute is never set and calling
    `self.connection` raises:
        AttributeError: 'AppContext' object has no attribute 'ldap3_manager_connections'

    Solution: never call `self.connection`. Build ldap3 Server/Connection
    directly in _direct_connection(), exactly as ldap_sync_users.py does,
    and pass that connection explicitly to get_object() and the bind methods.
    """

    def init_config(self, config):
        """Sets self.config from config over LDAP_DEFAULTS."""
        self.config = {**LDAP_DEFAULTS, **config}

    @property
    def full_user_search_dn(self):
        """The LDAP_USER_DN of self.config before LDAP_BASE_DN."""
        sub = (self.config.get('LDAP_USER_DN') or '').strip()
        base = self.config.get('LDAP_BASE_DN')
        return f'{sub},{base}' if sub else base

    def _user_filter(self, username):
        """The user search filter for username, with the username escaped."""
        return '(&{0}({1}={2}))'.format(
            self.config.get('LDAP_USER_OBJECT_FILTER'),
            self.config.get('LDAP_USER_LOGIN_ATTR'),
            escape_filter_chars(username),
        )

    def _direct_connection(self, bind_user=None, bind_password=None):
        """
        Build a plain ldap3 Connection — no Flask app context needed.
        Returns a bound Connection or raises with a logged error.
        """
        host      = self.config.get('LDAP_HOST')
        port      = int(self.config.get('LDAP_PORT', 389))
        use_ssl   = self.config.get('LDAP_USE_SSL', False)
        start_tls = bool(self.config.get('LDAP_USE_TLS', False))
        if bind_user:
            user, password = bind_user, bind_password
        else:
            user = self.config.get('LDAP_BIND_USER_DN')
            password = self.config.get('LDAP_BIND_USER_PASSWORD')

        logger.debug(
            "[_direct_connection] host=%s  port=%d  ssl=%s  starttls=%s  user=%s",
            host, port, use_ssl, start_tls, user,
        )

        # Guard: ldap3 raises LDAPUserNameIsMandatoryError with a misleading
        # message if user is empty. Catch it here and emit a clear cause so
        # operators immediately see "no bind user configured" instead of
        # "user name is mandatory in simple bind" deep in a stack trace.
        if not user:
            logger.error(
                "[_direct_connection] no bind user available "
                "(bind_user arg empty AND LDAP_BIND_USER_DN not set in config). "
                "This usually means the configured bind strategy does not use a "
                "service account (Direct Credentials / Direct Bind), but a "
                "code path that requires one (probe, search-then-bind) was "
                "invoked anyway. Aborting bind."
            )
            raise ValueError(
                "LDAP bind user is not configured (LDAP_BIND_USER_DN is empty)"
            )

        try:
            server = Server(host, port=port, use_ssl=use_ssl, tls=ldap_tls(self.config), get_info=ALL,
                            connect_timeout=int(self.config.get('LDAP_CONNECT_TIMEOUT') or 0) or None)
            conn = Connection(
                server,
                user=user,
                password=password,
                authentication=SIMPLE,
                auto_bind=AUTO_BIND_TLS_BEFORE_BIND if start_tls else AUTO_BIND_NO_TLS,
                receive_timeout=int(self.config.get('LDAP_RECEIVE_TIMEOUT') or 0) or None,
            )
            logger.debug(
                "[_direct_connection] bound OK — vendor: %s",
                server.info.vendor_name if server.info else "n/a",
            )
            return conn
        except Exception as exc:
            logger.warning(
                "[_direct_connection] FAILED %s:%d — %s: %s",
                host, port, type(exc).__name__, exc,
            )
            raise

    def get_user_info_for_username(self, username, _connection=None):
        """
        Search the Users DN for a single user by login attribute.
        Uses _direct_connection() to avoid the app-context dependency.
        """
        ldap_filter = self._user_filter(username)

        logger.debug(
            "[get_user_info] search_base='%s'  filter='%s'  attrs=%s",
            self.full_user_search_dn,
            ldap_filter,
            self.config.get('LDAP_GET_USER_ATTRIBUTES'),
        )

        # Use caller-supplied connection if given, otherwise build our own.
        conn = _connection or self._direct_connection()
        try:
            result = self.get_object(
                dn=self.full_user_search_dn,
                filter=ldap_filter,
                attributes=self.config.get('LDAP_GET_USER_ATTRIBUTES'),
                _connection=conn,
            )
        finally:
            if _connection is None:
                conn.unbind()

        if result:
            logger.debug("[get_user_info] found user '%s'", username)
        else:
            logger.warning(
                "[get_user_info] user '%s' NOT found under '%s' with filter '%s'",
                username, self.full_user_search_dn, ldap_filter,
            )

        return result

    def authenticate_search_bind(self, username, password):
        """
        Full override of the parent's authenticate_search_bind.

        The parent's implementation calls self.connection (the Flask app-context
        property) to do the service-account search, which raises AttributeError
        when init_config() is used instead of init_app(). It catches that
        exception silently and returns AuthenticationResponseStatus.fail —
        which is exactly what the log shows.

        This override replaces both the service-account search and the
        user-credential bind with direct ldap3 calls via _direct_connection(),
        so no Flask app context is ever touched.

        Flow:
          1. Service-account bind  → search for user's full DN
          2. User bind             → verify the supplied password
        """
        ARS = AuthenticationResponseStatus
        response = AuthenticationResponse()

        # ── Step 1: service-account search for user DN ────────────────────────
        ldap_filter = self._user_filter(username)
        logger.debug(
            "[search_bind] searching for '%s'  base='%s'  filter='%s'",
            username, self.full_user_search_dn, ldap_filter,
        )

        try:
            svc_conn = self._direct_connection()
            svc_conn.search(
                search_base=self.full_user_search_dn,
                search_filter=ldap_filter,
                search_scope=SUBTREE,
                attributes=self.config.get('LDAP_GET_USER_ATTRIBUTES', []),
            )

            if not svc_conn.entries:
                logger.warning("[search_bind] user '%s' not found in directory.", username)
                response.status = ARS.fail
                response.outcome = LDAP_NOT_FOUND
                svc_conn.unbind()
                return response

            if len(svc_conn.entries) > 1 and self.config.get('LDAP_FAIL_AUTH_ON_MULTIPLE_FOUND'):
                logger.warning("[search_bind] %d entries match '%s'; refused.", len(svc_conn.entries), username)
                response.status = ARS.fail
                response.outcome = LDAP_REFUSED
                svc_conn.unbind()
                return response

            user_entry = svc_conn.entries[0]
            user_dn    = user_entry.entry_dn
            response.user_info = {
                attr: user_entry[attr].value
                for attr in self.config.get('LDAP_GET_USER_ATTRIBUTES', [])
                if attr in user_entry
            }
            svc_conn.unbind()
            logger.debug("[search_bind] resolved DN: '%s'", user_dn)

        except Exception as exc:
            logger.error("[search_bind] service-account search failed: %s: %s", type(exc).__name__, exc)
            response.status = ARS.fail
            response.outcome = LDAP_UNREACHABLE
            response.exception = exc
            return response

        # ── Step 2: bind as the user to verify password ───────────────────────
        result = self._user_bind(username, user_dn, password)
        result.user_info = response.user_info
        return result

    def authenticate_direct_bind(self, username, password):
        """Binds as <LDAP_USER_RDN_ATTR>=<username>,<full_user_search_dn> with the typed password."""
        user_dn = '{0}={1},{2}'.format(
            self.config.get('LDAP_USER_RDN_ATTR'), escape_rdn(username), self.full_user_search_dn,
        )
        return self._user_bind(username, user_dn, password)

    def authenticate_direct_credentials(self, username, password):
        """Binds as <LDAP_BIND_DIRECT_PREFIX><username><LDAP_BIND_DIRECT_SUFFIX> with the typed password."""
        bind_user = '{0}{1}{2}'.format(
            self.config.get('LDAP_BIND_DIRECT_PREFIX') or '',
            username,
            self.config.get('LDAP_BIND_DIRECT_SUFFIX') or '',
        )
        return self._user_bind(username, bind_user, password)

    def _user_bind(self, username, bind_user, password):
        """Binds as bind_user with password and gives the AuthenticationResponse."""
        response = AuthenticationResponse(user_id=username)
        try:
            self._direct_connection(bind_user, password).unbind()
            response.status = AuthenticationResponseStatus.success
            response.outcome = LDAP_SUCCESS
            response.user_dn = bind_user
            logger.debug("[user_bind] bind OK for '%s' as '%s'", username, bind_user)
        except Exception as exc:
            logger.warning(
                "[user_bind] bind FAILED for '%s' as '%s' — %s: %s",
                username, bind_user, type(exc).__name__, exc,
            )
            response.status = AuthenticationResponseStatus.fail
            refused = isinstance(exc, LDAPBindError) and not any(fault in str(exc) for fault in LDAP_TRANSPORT_FAULTS)
            response.outcome = LDAP_REFUSED if refused else LDAP_UNREACHABLE
            response.exception = exc
        return response

    def authenticate(self, username, password):
        """Refuses an empty password, then runs the bind mode that ldap_bind_mode() picks for self.config."""
        mode = ldap_bind_mode(self.config)
        logger.debug("[authenticate] username='%s'  strategy -> %s", username, mode)

        if not password:
            result = AuthenticationResponse(user_id=username)
            result.outcome = LDAP_REFUSED
        else:
            result = getattr(self, f'authenticate_{mode}')(username, password)

        if result.status == AuthenticationResponseStatus.success:
            logger.info("[authenticate] SUCCESS for '%s'", username)
        else:
            logger.warning(
                "[authenticate] FAILED for '%s' — status: %s",
                username, result.status,
            )

        return result


def ldap_bind_mode(config):
    """The bind mode that LDAPLoginManager.authenticate picks for config."""
    if config.get('LDAP_BIND_DIRECT_CREDENTIALS'):
        return 'direct_credentials'
    if not config.get('LDAP_ALWAYS_SEARCH_BIND') and config.get('LDAP_USER_RDN_ATTR') == config.get('LDAP_USER_LOGIN_ATTR'):
        return 'direct_bind'
    return 'search_bind'


def ldap_tls(config):
    """The ldap3 Tls of LDAP_TLS in config, which holds a Tls, a dict of Tls arguments, or None."""
    tls = config.get('LDAP_TLS')
    return Tls(**tls) if isinstance(tls, dict) else tls


# ---------------------------------------------------------------------------
# Probe — call this on app startup to catch misconfigs early
# ---------------------------------------------------------------------------

def test_ldap_connection(manager: LDAPLoginManager) -> bool:
    """
    Attempts a service-account bind and a base search.
    Logs detailed diagnostics.  Returns True if both succeed.
    Call from init_ldap() after building managers, e.g.:

        if not test_ldap_connection(manager):
            app.logger.error("LDAP probe failed — check config_ldap.py")
    """
    host    = manager.config.get('LDAP_HOST')
    base_dn = manager.config.get('LDAP_BASE_DN')
    bind_dn = manager.config.get('LDAP_BIND_USER_DN')

    # The probe requires a service account to do an authenticated search.
    # Direct Credentials Bind and Direct Bind do not configure one, so
    # skipping is the correct behavior — there is nothing to probe.
    if not bind_dn:
        logger.info(
            "[ldap_probe] SKIPPED — no LDAP_BIND_USER_DN configured "
            "(host=%s base_dn=%s). This is normal for Direct Credentials "
            "and Direct Bind strategies; the probe only applies to "
            "Search-then-Bind. Real bind attempts will be logged at login time.",
            host, base_dn,
        )
        return True

    logger.info(
        "[ldap_probe] Testing connection — host=%s  base_dn=%s  bind_dn=%s",
        host, base_dn, bind_dn,
    )

    try:
        conn = manager._direct_connection()
        logger.info("[ldap_probe] Service-account bind: OK")

        conn.search(
            search_base=base_dn,
            search_filter='(objectClass=*)',
            search_scope=SUBTREE,
            attributes=['distinguishedName'],
            size_limit=1,
        )

        if conn.entries:
            logger.info("[ldap_probe] Base DN search returned at least 1 entry — OK")
        else:
            logger.warning(
                "[ldap_probe] Base DN search returned 0 entries. "
                "Check LDAP_BASE_DN='%s' and bind account read permissions.",
                base_dn,
            )

        logger.info(
            "[ldap_probe] full_user_search_dn='%s'",
            manager.full_user_search_dn,
        )
        conn.unbind()
        return True

    except Exception as exc:
        logger.error(
            "[ldap_probe] Connection FAILED — %s: %s",
            type(exc).__name__, exc,
        )
        return False


# ---------------------------------------------------------------------------
# init_ldap — unchanged logic, probe added
# ---------------------------------------------------------------------------

def init_ldap(app):
    """
    Performs ldap init.  Reads LDAP_CONFIG from config_ldap.py.
    Runs a connectivity probe after each manager is built.
    """
    if app.config.get('SCALARGIS_LDAP_AUTHENTICATION') is True:
        logger.info(
            "[init_ldap] SCALARGIS_LDAP_AUTHENTICATION=True — "
            "loading LDAP config from config_ldap.py"
        )
        app.config.from_pyfile('config_ldap.py')

        cfg = app.config.get('LDAP_CONFIG')
        if cfg is None:
            logger.error(
                "[init_ldap] LDAP_CONFIG not found in config_ldap.py — "
                "LDAP authentication will NOT work."
            )
            return

        configs = cfg if isinstance(cfg, list) else [cfg]
        logger.info("[init_ldap] Found %d LDAP config(s) to initialise.", len(configs))

        for i, c in enumerate(configs):
            logger.info(
                "[init_ldap] Initialising manager %d/%d — host=%s  base_dn=%s  user_dn=%s",
                i + 1, len(configs),
                c.get('LDAP_HOST'),
                c.get('LDAP_BASE_DN'),
                c.get('LDAP_USER_DN'),
            )
            manager = LDAPLoginManager()
            manager.init_config(c)
            logger.info(
                "[init_ldap] full_user_search_dn resolved to '%s'",
                manager.full_user_search_dn,
            )
            test_ldap_connection(manager)
            ldap_managers.append(manager)

        logger.info(
            "[init_ldap] Done — %d LDAP manager(s) registered.",
            len(ldap_managers),
        )
    else:
        logger.warning(
            "[init_ldap] SCALARGIS_LDAP_AUTHENTICATION is not True "
            "(value=%r) — LDAP disabled, only local password auth will work.",
            app.config.get('SCALARGIS_LDAP_AUTHENTICATION'),
        )
        app.config['SCALARGIS_LDAP_AUTHENTICATION'] = False


# ---------------------------------------------------------------------------
# authenticate_ldap_user
# ---------------------------------------------------------------------------

def authenticate_ldap_user(username, password):
    """Asks each LDAP manager and gives LDAP_SUCCESS, LDAP_REFUSED, or LDAP_UNREACHABLE."""
    if not current_app.config.get('SCALARGIS_LDAP_AUTHENTICATION'):
        logger.debug("[auth_ldap] LDAP authentication disabled.")
        return LDAP_UNREACHABLE

    outcomes = []
    for ldap in ldap_managers:
        host = ldap.config.get('LDAP_HOST')
        try:
            res = ldap.authenticate(username, password)
            outcome = getattr(res, 'outcome', LDAP_REFUSED)
        except Exception as exc:
            logger.warning(
                "[auth_ldap] exception for '%s' on host=%s — %s: %s",
                username, host, type(exc).__name__, exc,
            )
            outcome = LDAP_UNREACHABLE
        logger.debug("[auth_ldap] host=%s user='%s' -> %s", host, username, outcome)
        if outcome == LDAP_SUCCESS:
            return LDAP_SUCCESS
        outcomes.append(outcome)

    if LDAP_REFUSED in outcomes:
        return LDAP_REFUSED
    if LDAP_UNREACHABLE in outcomes or not outcomes:
        return LDAP_UNREACHABLE
    return LDAP_REFUSED


def is_directory_account(user):
    """True when LDAP is on and the user holds the role of SCALARGIS_LDAP_ROLE, directly or through a group."""
    if not current_app.config.get('SCALARGIS_LDAP_AUTHENTICATION'):
        return False
    role = current_app.config.get('SCALARGIS_LDAP_ROLE') or 'LDAP'
    return any(r['name'] == role for r in user.all_roles)


# ---------------------------------------------------------------------------
# Everything below is unchanged from original security.py
# ---------------------------------------------------------------------------

def uia_plain_mapper(identity):
    """Flask-Security identity mapper that keeps the value as given."""
    return identity or None


def identity_attributes(value):
    """Converts the ('username', 'email') form of SECURITY_USER_IDENTITY_ATTRIBUTES to the Flask-Security 5 list."""
    if isinstance(value, (list, tuple)) and value and all(isinstance(v, str) for v in value):
        return [{v: {'mapper': uia_plain_mapper, 'case_insensitive': True}} for v in value]
    return value


def get_user(identifier):
    """Returns the user whose username, then email, matches identifier with case ignored."""
    from app.models.security import User
    if identifier is None:
        return None
    for attr in ('username', 'email'):
        user = User.query.filter(func.lower(getattr(User, attr)) == func.lower(identifier)).first()
        if user is not None:
            return user
    return None


def get_token(username):
    token = None
    user = get_user(username)
    if user and user.is_active:
        token = user.get_auth_token()
    return token


def get_user_token(username, password):
    """Gives a token: a directory account binds first and uses the local hash only when no directory answers."""
    from flask_security.utils import hash_password

    user = get_user(username)

    if user is None:
        logger.warning("[get_user_token] no local user matches '%s'", username)
        return None
    if not user.is_active:
        logger.warning("[get_user_token] user '%s' is inactive", username)
        return None

    if not is_directory_account(user):
        if verify_and_update_password(password, user):
            return user.get_auth_token()
        return None

    outcome = authenticate_ldap_user(user.username, password)

    if outcome == LDAP_SUCCESS:
        if user.password and verify_password(password, user.password):
            return user.get_auth_token()
        try:
            user.password = hash_password(password)
            user_datastore.put(user)
            user_datastore.commit()
        except Exception as exc:
            logger.warning(
                "[get_user_token] could not refresh local password for '%s': %s",
                user.username, exc,
            )
        return user.get_auth_token()

    if outcome == LDAP_UNREACHABLE:
        logger.warning("[get_user_token] no directory answered for '%s'; local password check", user.username)
        if verify_and_update_password(password, user):
            return user.get_auth_token()
        return None

    logger.warning("[get_user_token] directory refused '%s'", user.username)
    return None


def check_token(token):
    user = tokens.user_from_auth_token(token)
    if user and user.is_authenticated:
        app = current_app._get_current_object()
        g.user = user
        identity_changed.send(app, identity=Identity(user.id))
        return True
    return False


def get_user_from_token(token):
    user = tokens.user_from_auth_token(token)
    if user and user.is_authenticated:
        return user
    return None


def get_user_from_auth_token(token):
    """Returns the active user of an auth key that one user holds and that has not expired, or None."""
    from app.models.security import User
    if not token:
        return None
    users = User.query.filter(User.auth_token == token).limit(2).all()
    if len(users) != 1:
        if users:
            logger.warning("[get_user_from_auth_token] auth key held by more than one user")
        return None
    user = users[0]
    if user.auth_token_expire and user.auth_token_expire < utc_now():
        return None
    if user.is_active and user.is_authenticated:
        return user
    return None


def auth_key_taken(key, user_id=None):
    """True when another user holds the auth key."""
    from app.models.security import User
    if not key:
        return False
    qy = User.query.filter(User.auth_token == key)
    if user_id is not None:
        qy = qy.filter(User.id != user_id)
    return qy.first() is not None


def get_api_user(request):
    if 'X-API-KEY' in request.headers:
        token = request.headers['X-API-KEY']
        user = get_user_from_token(token)
        return user
    return None


def auth_required(api):
    def real_decorator(function):
        func = api.doc(security='apikey')(function)
        def check_auth(*args, **kwargs):
            if 'X-API-KEY' not in request.headers:
                api.abort(401, 'API key required')
            key = request.headers['X-API-KEY']
            if not check_token(key):
                api.abort(401, 'Bad credentials')
            return func(*args, **kwargs)
        return check_auth
    return real_decorator


def get_user_roles(user):
    roles = [constants.ROLE_ANONYMOUS]
    if user and user.is_authenticated:
        for ru in user.roles:
            roles.append(ru.name)
        roles.append(constants.ROLE_AUTHENTICATED)
    return roles


def get_roles_names(roles, add_anonymous=False):
    roles_names = []
    if add_anonymous:
        roles_names = [constants.ROLE_ANONYMOUS]
    for r in roles:
        if r.name not in roles_names:
            roles_names.append(r.name)
    return roles_names


def is_admin_or_manager(user):
    is_admin_manager = False
    if user and user.id > 0:
        for ru in user.roles:
            if ru.name == constants.ROLE_ADMIN or ru.name == constants.ROLE_MANAGER:
                is_admin_manager = True
                break
    return is_admin_manager


def can_see_all_stats(user):
    """True for an admin, a manager, or a user with a role of the BACKOFFICE_CONFIG list stats.roles."""
    if is_admin_or_manager(user):
        return True
    stats = ((current_app.config.get('BACKOFFICE_CONFIG') or {}).get('config') or {}).get('stats') or {}
    return bool(set(stats.get('roles') or []).intersection(get_user_roles(user)))


def can_edit(user, record):
    """True when the user is an admin or a manager, or owns the record. A record with no owner column needs a manager."""
    if user is None or user.id is None:
        return False
    if is_admin_or_manager(user):
        return True
    return hasattr(type(record), 'owner_id') and record.owner_id is not None and record.owner_id == user.id
