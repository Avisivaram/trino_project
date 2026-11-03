import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from ldap3 import Connection, Server
from ldap3.core.exceptions import LDAPBindError, LDAPException
from ldap3.utils.conv import escape_filter_chars
from ldap3.utils.dn import escape_rdn

logger = logging.getLogger(__name__)


class LDAPBackend:
    """Authenticate against an LDAP server using ldap3.

    Users are created locally on first successful bind. Returns None (so the
    next backend, e.g. the local 'admin' account, gets a try) when LDAP is not
    configured, the user is not found, or the bind fails.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        if not settings.LDAP_SERVER_URI or not username or not password:
            return None
        # Local accounts (e.g. the default admin) are never sent to LDAP.
        User = get_user_model()
        local = User.objects.filter(**{User.USERNAME_FIELD: username}).first()
        if local is not None and local.has_usable_password():
            return None

        try:
            server = Server(
                settings.LDAP_SERVER_URI,
                use_ssl=settings.LDAP_USE_SSL,
                connect_timeout=settings.LDAP_TIMEOUT,
            )
            user_dn = self._find_user_dn(server, username)
            if not user_dn:
                return None
            # An empty password would be an anonymous bind and "succeed".
            with Connection(server, user=user_dn, password=password, receive_timeout=settings.LDAP_TIMEOUT) as conn:
                if not conn.bound:
                    return None
        except LDAPBindError:
            return None
        except LDAPException:
            logger.exception("LDAP authentication error for %s", username)
            return None

        user, created = User.objects.get_or_create(**{User.USERNAME_FIELD: username})
        if created:
            user.set_unusable_password()
            user.save()
        return user if self.user_can_authenticate(user) else None

    def _find_user_dn(self, server, username):
        if settings.LDAP_USER_DN_TEMPLATE:
            return settings.LDAP_USER_DN_TEMPLATE.format(username=escape_rdn(username))
        if not settings.LDAP_USER_SEARCH_BASE:
            return None
        bind_kwargs = {}
        if settings.LDAP_BIND_DN:
            bind_kwargs = {"user": settings.LDAP_BIND_DN, "password": settings.LDAP_BIND_PASSWORD}
        flt = settings.LDAP_USER_SEARCH_FILTER.format(username=escape_filter_chars(username))
        with Connection(server, auto_bind=True, receive_timeout=settings.LDAP_TIMEOUT, **bind_kwargs) as conn:
            conn.search(settings.LDAP_USER_SEARCH_BASE, flt, attributes=[])
            if len(conn.entries) != 1:
                return None
            return conn.entries[0].entry_dn

    def user_can_authenticate(self, user):
        return getattr(user, "is_active", True)

    def get_user(self, user_id):
        User = get_user_model()
        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return None
        return user if self.user_can_authenticate(user) else None
