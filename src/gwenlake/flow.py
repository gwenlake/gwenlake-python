import base64
import hashlib
import secrets
import time
import httpx
from typing import Any, Callable, Dict, List, Optional

from gwenlake.constants import GWENLAKE_AUTH_URL, GWENLAKE_CLI_CLIENT_ID
from gwenlake.exceptions import GwenlakeException
from gwenlake.token import OAuthToken, OAuthTokenResponse


class OAuthUtils:
    base_hostname = "auth.gwenlake.com"
    base_context_path = "/realms/gwenlake-api"
    authorize_request_path = "/authz/protection/permission"
    token_request_path = "/protocol/openid-connect/token"

    @staticmethod
    def get_token_uri(context_path: Optional[str] = None) -> str:
        return OAuthUtils.create_uri(context_path, OAuthUtils.token_request_path)

    @staticmethod
    def get_authorize_uri(context_path: Optional[str] = None) -> str:
        return OAuthUtils.create_uri(context_path, OAuthUtils.authorize_request_path)

    @staticmethod
    def create_uri(context_path: Optional[str], request_path: str) -> str:
        return (context_path or OAuthUtils.base_context_path) + request_path


class ClientOAuthFlowProvider:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        auth_context_path: Optional[str] = None,
        scopes: Optional[List[str]] = None,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self.auth_context_path = auth_context_path
        self.scopes = scopes

    @property
    def client_id(self) -> str:
        return self._client_id

    @property
    def client_secret(self) -> str:
        return self._client_secret

    def get_token(self, client: httpx.Client) -> OAuthToken:
        params = {
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "grant_type": "client_credentials",
        }
        scopes = self.get_scopes()
        if len(scopes) > 0:
            params["scope"] = " ".join(scopes)

        token_url = OAuthUtils.get_token_uri(self.auth_context_path)
        response = client.post(token_url, data=params)
        response.raise_for_status()
        return OAuthToken(token=OAuthTokenResponse(token_response=response.json()))

    def revoke_token(self, client: httpx.Client, access_token: str) -> None:
        body = {
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "token": access_token,
        }

        token_url = OAuthUtils.get_revoke_uri(self.auth_context_path)
        revoke_token_response = client.post(token_url, data=body)
        revoke_token_response.raise_for_status()

    def get_scopes(self) -> List[str]:
        if not self.scopes:
            return []
        return [*self.scopes, "offline_access"]


def _http() -> httpx.Client:
    """The client the sign-in flow talks to the OAuth server with (tests replace it)."""
    return httpx.Client(timeout=30)


class DeviceOAuthFlow:
    """A user signing in from a terminal: the OAuth2 device authorization grant
    (RFC 8628) with PKCE, against a public client. `start()` gives the page to
    open and the code shown on it, `wait()` polls until the user has approved,
    `refresh()` trades the refresh token for a new access token."""

    DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

    def __init__(self, authority: Optional[str] = None, client_id: Optional[str] = None,
                 scopes: Optional[List[str]] = None):
        self.authority = (authority or GWENLAKE_AUTH_URL).rstrip("/")
        self.client_id = client_id or GWENLAKE_CLI_CLIENT_ID
        # offline_access: a refresh token that outlives the browser session
        self.scopes = scopes or ["openid", "offline_access"]
        self._verifier: Optional[str] = None

    def _endpoint(self, path: str) -> str:
        return f"{self.authority}/protocol/openid-connect/{path}"

    def _post(self, path: str, data: Dict[str, Any]) -> httpx.Response:
        try:
            with _http() as client:
                return client.post(self._endpoint(path), data={"client_id": self.client_id, **data})
        except httpx.HTTPError as exc:
            raise GwenlakeException(f"cannot reach the sign-in server {self.authority}: {exc}")

    @staticmethod
    def _error(response: httpx.Response) -> Dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {"error": f"HTTP {response.status_code}"}

    def start(self) -> Dict[str, Any]:
        """Ask for a device code: `verification_uri_complete` is the page to
        open, `user_code` what it shows, `device_code` what `wait` polls with."""
        self._verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest()).rstrip(b"=").decode()
        response = self._post("auth/device", {"scope": " ".join(self.scopes), "code_challenge": challenge,
                                              "code_challenge_method": "S256"})
        if response.status_code != 200:
            error = self._error(response)
            raise GwenlakeException(f"sign-in refused by {self.authority} for client '{self.client_id}': "
                                    f"{error.get('error_description') or error.get('error')}")
        return response.json()

    def wait(self, device: Dict[str, Any], sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
        """Poll the token endpoint until the user has approved; the token response."""
        interval = int(device.get("interval") or 5)
        deadline = time.time() + int(device.get("expires_in") or 600)
        while time.time() < deadline:
            sleep(interval)
            response = self._post("token", {"grant_type": self.DEVICE_GRANT, "device_code": device["device_code"],
                                            "code_verifier": self._verifier or ""})
            if response.status_code == 200:
                return response.json()
            error = self._error(response)
            if error.get("error") == "authorization_pending":
                continue
            if error.get("error") == "slow_down":
                interval += 5
                continue
            raise GwenlakeException(f"sign-in failed: {error.get('error_description') or error.get('error')}")
        raise GwenlakeException("sign-in timed out: the code was not approved in time")

    def refresh(self, refresh_token: str) -> Dict[str, Any]:
        response = self._post("token", {"grant_type": "refresh_token", "refresh_token": refresh_token})
        if response.status_code != 200:
            error = self._error(response)
            raise GwenlakeException(f"the session has expired or was revoked "
                                    f"({error.get('error_description') or error.get('error')}): run `gwenlake auth login`")
        return response.json()

    def revoke(self, refresh_token: str) -> bool:
        """End the session on the server; False when it could not be told."""
        try:
            return self._post("revoke", {"token": refresh_token, "token_type_hint": "refresh_token"}).status_code == 200
        except GwenlakeException:
            return False
