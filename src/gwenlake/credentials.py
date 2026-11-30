import os
import configparser
import threading
import time
import logging
import httpx
from typing import Any, List, Optional, Dict
from dataclasses import dataclass, field

from gwenlake.constants import TENANT_NAME
from gwenlake.exceptions import GwenlakeException
from gwenlake.flow import ClientOAuthFlowProvider, DeviceOAuthFlow
from gwenlake.token import OAuthToken, OAuthTokenResponse


GWENLAKE_PROFILES = ".gwenlake"
TOKEN_REQUEST_PATH = "/protocol/openid-connect/token"


logger = logging.getLogger(__name__)


@dataclass
class SignInResponse:
    session: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SignOutResponse:
    pass


class Credentials:

    def __init__(
        self,
        *,
        token: Optional[str] = None,
        token_uri: Optional[str] = None,
        hostname: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        scopes: Optional[List[str]] = None,
        should_refresh: bool = True,
        base_url: Optional[str] = None,
        refresh_token: Optional[str] = None,
        authority: Optional[str] = None,
        expires_at: Optional[float] = None,
        profile: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        session_expires_at: Optional[float] = None,
    ):

        #: The organization these credentials are confined to (its slug), when
        #: the profile names one: `gwenlake auth login` writes it, the client
        #: sends it with every request (`X-Gwenlake-Organization`) and the
        #: catalog then grants nothing outside it. `None`: every organization
        #: the user belongs to.
        self.organization = organization
        #: The same, one level down: the project (its slug) the profile is
        #: confined to, sent as `X-Gwenlake-Project`. A project slug is unique
        #: in its organization only, hence the organization beside it.
        self.project = project
        # When `token` is a session `gwenlake auth login` opened for one
        # organization (`gs_...`): nothing renews it, so past this instant the
        # answer is to sign in again rather than a 401 without a reason.
        self._session_expires_at = float(session_expires_at or 0)
        self._token = OAuthToken(token=OAuthTokenResponse.from_token(token)) if token else None
        # A user's session (`gwenlake auth login`): `refresh_token` renews the access
        # token (`token`, good until `expires_at`), and what it becomes is
        # written back to `profile` so the next process starts from it.
        self._refresh_token = refresh_token
        self._expires_at = float(expires_at or 0)
        self._profile = profile
        self._login_lock = threading.Lock()
        self._login_flow = DeviceOAuthFlow(authority=authority, client_id=client_id) if refresh_token else None
        self._hostname = hostname
        #: The API endpoint these credentials are for, when the profile names
        #: one (a tenant deployed on its own host); `None` means the default.
        self.base_url = base_url
        self._token_uri = token_uri
        self._client_id = client_id
        self._client_secret = client_secret
        self._scopes = scopes
        
        if self._scopes is not None:
            if not isinstance(self._scopes, list):
                raise TypeError(f"The scopes must be a list, not {type(self._scopes)}.")

        self._client: Optional[httpx.Client] = None
        self._should_refresh = should_refresh
        self._stop_refresh_event = threading.Event()
        self._server_oauth_flow_provider = None

        if self._client_id and self._client_secret:
            self._server_oauth_flow_provider = ClientOAuthFlowProvider(
                client_id=self._client_id,
                client_secret=self._client_secret,
                scopes=self._scopes,
            )

    @property
    def token(self) -> str:
        return self._token.access_token
    
    @property
    def hostname(self) -> str:
        return self._hostname

    @property
    def token_uri(self) -> str:
        return self._token_uri

    @property
    def scopes(self) -> List[str]:
        if not self._server_oauth_flow_provider:
            return self._scopes or []
        return self._server_oauth_flow_provider.scopes or []

    @property
    def url(self) -> str:
        return self._get_oauth_client().base_url.host

    @property
    def is_configured(self) -> bool:
        """True when these credentials can produce a token (static token or OAuth2)."""
        return (self._token is not None or self._server_oauth_flow_provider is not None
                or self._login_flow is not None)

    def sign_out(self) -> SignOutResponse:
        self._revoke_token()
        self._token = None
        self._stop_refresh_event.set()
        return SignOutResponse()

    def get_token(self) -> OAuthToken:
        if self._session_expires_at and time.time() > self._session_expires_at:
            where = f" of profile '{self._profile}'" if self._profile else ""
            raise GwenlakeException(f"The session{where} has expired: sign in again with `gwenlake auth login`.")
        if self._login_flow is not None:
            with self._login_lock:
                if self._token is None or time.time() > self._expires_at - 30:
                    self._refresh_session()
            return self._token

        if self._token is None and self._server_oauth_flow_provider:
            self._token = self._server_oauth_flow_provider.get_token(self._get_oauth_client())

            if self._should_refresh:
                self._start_auto_refresh()

        return self._token

    def _refresh_session(self) -> None:
        data = self._login_flow.refresh(self._refresh_token)
        self._token = OAuthToken(token=OAuthTokenResponse(token_response=data))
        self._expires_at = time.time() + float(data.get("expires_in") or 60)
        self._refresh_token = data.get("refresh_token") or self._refresh_token
        if self._profile:
            try:
                write_profile(self._profile, session_values(data, self._refresh_token))
            except OSError as e:  # a read-only home: the session still works, a refresh at a time
                logger.debug("Could not save the session of profile '%s': %s", self._profile, e)

    def _revoke_token(self) -> None:
        if self._token and self._server_oauth_flow_provider:
            self._server_oauth_flow_provider.revoke_token(
                self._get_oauth_client(),
                self._token.access_token,
            )

    def _try_refresh_token(self) -> bool:
        if self._server_oauth_flow_provider:
            self._token = self._server_oauth_flow_provider.get_token(self._get_oauth_client())
        return True

    def _start_auto_refresh(self) -> None:
        def _auto_refresh_token() -> None:
            while True:
                timeout = self._token.expires_in - 60 if self._token else 10
                if self._stop_refresh_event.wait(timeout):
                    return
                if self._token:
                    self._try_refresh_token()

        refresh_thread = threading.Thread(target=_auto_refresh_token, daemon=True)
        refresh_thread.start()

    def _get_oauth_client(self) -> httpx.Client:
        if self._client is None:
            if self._hostname:
                self._client = httpx.Client(base_url=self._token_uri)
        return self._client
    
    @staticmethod
    def _default_config_path() -> str:
        base = os.getenv("APPDATA") if os.name == "nt" else None
        if not base:
            base = os.path.expanduser("~")
        return os.path.join(base, GWENLAKE_PROFILES, "credentials")

    @classmethod
    def from_profile(cls, profile: str = "default") -> Optional["Credentials"]:
        """Load credentials from the ``~/.gwenlake/credentials`` INI file.

        Each section is a named profile and may hold either a static ``token``
        (API key) or OAuth2 ``client_id``/``client_secret`` settings, plus an
        optional endpoint when the profile targets a tenant: ``host`` (or
        ``hostname``) holding the tenant's name, ``acme`` for
        ``https://acme.gwenlakeatlas.com/api/v1``, or ``base_url`` (or
        ``endpoint``) holding a URL, ``https://atlas.example.com/api/v1`` — a
        URL is accepted under any of these keys, ``base_url`` winning. Returns
        ``None`` when the file or the requested profile does not exist.

        ``organization`` holds the slug of the organization the profile is
        confined to (see :attr:`organization`), and ``project``, optionally,
        the slug of the one project of it the profile reaches.
        """
        config_path = cls._default_config_path()

        config = configparser.ConfigParser()
        try:
            read = config.read(config_path)
        except (IOError, configparser.Error) as e:
            logger.debug("Error loading credentials from %s: %s", config_path, e)
            return None

        if not read or not config.has_section(profile):
            logger.debug("Profile '%s' not found in %s", profile, config_path)
            return None

        info = config[profile]

        hostname = info.get("hostname")
        base_url = info.get("base_url") or info.get("endpoint") or info.get("host") or None
        # `hostname` names the tenant too. With client credentials it used to be
        # the OAuth server, given as a URL: that reading is kept, a bare name
        # being the tenant in every case.
        if hostname and (TENANT_NAME.fullmatch(hostname.strip()) or not info.get("client_id")):
            base_url, hostname = base_url or hostname, None
        token_uri = f"{hostname}{TOKEN_REQUEST_PATH}" if hostname else None

        organization = (info.get("organization") or "").strip() or None
        project = (info.get("project") or "").strip() or None

        scopes = info.get("scopes")
        if scopes:
            scopes = [s.strip() for s in scopes.split(",") if s.strip()]

        # A session opened by `gwenlake auth login` wins over the profile's API key
        # for as long as it is there (`gwenlake auth logout` removes it). It is
        # bound to its organization by the platform: `organization` / `project`
        # stay in the profile for whoever reads it, and are not sent again.
        if info.get("session_token"):
            try:
                session_expires_at = float(info.get("session_expires_at") or 0)
            except ValueError:
                session_expires_at = 0
            return cls(token=info.get("session_token"), base_url=base_url, profile=profile,
                       session_expires_at=session_expires_at)

        # The sign-in itself, kept when the platform opens no session (an older
        # one) or the user has no organization yet: good for every organization,
        # and confined by the `organization` / `project` named beside it only.
        if info.get("refresh_token"):
            try:
                expires_at = float(info.get("expires_at") or 0)
            except ValueError:
                expires_at = 0
            return cls(
                token=info.get("access_token") or None,
                expires_at=expires_at,
                refresh_token=info.get("refresh_token"),
                authority=info.get("authority") or None,
                # beside a client_secret, client_id is the one of client credentials
                client_id=(info.get("client_id") or None) if not info.get("client_secret") else None,
                base_url=base_url,
                profile=profile,
                organization=organization,
                project=project,
            )

        return cls(
            token=info.get("token"),
            hostname=hostname,
            token_uri=token_uri,
            # the API endpoint of the profile, completed by the client
            # (`normalise_base_url`): a tenant name, a host or a URL
            base_url=base_url,
            client_id=info.get("client_id"),
            client_secret=info.get("client_secret"),
            scopes=scopes,
            organization=organization,
            project=project,
        )


#: What a session adds to a profile, and `gwenlake auth logout` takes away:
#: the session the platform opened for one organization, or — where it opens
#: none — the sign-in itself.
BOUND_SESSION_KEYS = ("session_token", "session_expires_at")
SESSION_KEYS = ("refresh_token", "access_token", "expires_at")

#: The organization a session was opened for, beside it in the profile — and
#: the project, when it was opened for one project only.
ORGANIZATION_KEY = "organization"
PROJECT_KEY = "project"


def session_values(token_response: Dict[str, Any], refresh_token: Optional[str] = None) -> Dict[str, str]:
    """The profile keys of a session, from a token endpoint's answer."""
    return {
        "refresh_token": token_response.get("refresh_token") or refresh_token or "",
        "access_token": token_response["access_token"],
        "expires_at": str(int(time.time() + float(token_response.get("expires_in") or 60))),
    }


def write_profile(name: str, values: Optional[Dict[str, Optional[str]]] = None, remove: tuple = ()) -> str:
    """Set (and remove) keys of a profile of the credentials file, created
    readable by its owner only; `None` values are left as they are. The path."""
    path = Credentials._default_config_path()
    parser = configparser.ConfigParser()
    parser.read(path)
    if not parser.has_section(name):
        parser.add_section(name)
    for key in remove:
        parser.remove_option(name, key)
    for key, value in (values or {}).items():
        if value is not None:
            parser[name][key] = value
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        parser.write(handle)
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - Windows
        pass
    return path
