"""`gwenlake auth login`: the device flow against a scripted OAuth server, the
session kept in a profile, renewed when the access token runs out."""

import configparser
import time
from urllib.parse import parse_qs

import httpx
import pytest
from click.testing import CliRunner

from gwenlake import cli, flow
from gwenlake.credentials import Credentials
from gwenlake.exceptions import GwenlakeException
from conftest import FakeApi, fake_client


class FakeAuth:
    """The OAuth server: the user approves after `pending` polls."""

    def __init__(self, pending=1):
        self.pending, self.calls, self.refreshes, self.valid = pending, [], 0, True

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((request.url.path, form))
        if request.url.path.endswith("/auth/device"):
            assert form["code_challenge_method"] == "S256" and form["code_challenge"]
            return httpx.Response(200, json={"device_code": "dev", "user_code": "ABCD-EFGH", "interval": 1, "expires_in": 60,
                                             "verification_uri": "https://auth.test/device",
                                             "verification_uri_complete": "https://auth.test/device?user_code=ABCD-EFGH"})
        if request.url.path.endswith("/revoke"):
            return httpx.Response(200)
        if form["grant_type"] == "refresh_token":
            if not self.valid:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token is not active"})
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": f"access-{self.refreshes}", "refresh_token": "refresh-2", "expires_in": 300})
        assert form["device_code"] == "dev" and form["code_verifier"]
        if self.pending:
            self.pending -= 1
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json={"access_token": "access-0", "refresh_token": "refresh-1", "expires_in": 300})


@pytest.fixture
def auth(monkeypatch, tmp_path):
    auth = FakeAuth()
    path = tmp_path / "credentials"
    monkeypatch.setattr(Credentials, "_default_config_path", staticmethod(lambda: str(path)))
    monkeypatch.setattr(flow, "_http", lambda: httpx.Client(transport=httpx.MockTransport(auth.handler)))
    monkeypatch.setattr(flow.time, "sleep", lambda s: None)
    monkeypatch.setattr("webbrowser.open", lambda url: auth.calls.append(("browser", url)))
    monkeypatch.delenv("GWENLAKE_API_KEY", raising=False)
    auth.path = path
    return auth


def profile(auth, name="default"):
    parser = configparser.ConfigParser()
    parser.read(auth.path)
    return dict(parser[name]) if parser.has_section(name) else None


def test_login_keeps_the_session_in_the_profile(auth, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.update(kw) or fake_client(FakeApi({("GET", "/users/me"): {"email": "ada@example.com"}})))
    monkeypatch.setattr(cli, "probe_endpoint", lambda url, token: "https://acme.gwenlakeatlas.com/api/v1" if url == "acme" else None)
    assert CliRunner().invoke(cli.main, ["auth", "login", "--host", "nowhere.example"]).exit_code != 0 and not auth.calls
    result = CliRunner().invoke(cli.main, ["auth", "login", "--host", "acme"])
    assert result.exit_code == 0, result.output
    assert "ABCD-EFGH" in result.output and "Signed in as ada@example.com" in result.output
    assert ("browser", "https://auth.test/device?user_code=ABCD-EFGH") in auth.calls
    assert auth.calls[0][1]["client_id"] == "gwenlake-cli" and "offline_access" in auth.calls[0][1]["scope"]
    saved = profile(auth)
    assert saved["refresh_token"] == "refresh-1" and saved["access_token"] == "access-0"
    assert saved["base_url"] == "https://acme.gwenlakeatlas.com/api/v1" and "authority" not in saved
    assert seen == {"profile": "default", "base_url": "https://acme.gwenlakeatlas.com/api/v1"}
    assert (auth.path.stat().st_mode & 0o777) == 0o600
    assert "login" in CliRunner().invoke(cli.main, ["config", "list"]).output


def test_no_browser_only_prints_the_address(auth, monkeypatch):
    monkeypatch.setattr(cli, "make_client", lambda **kw: fake_client(FakeApi({("GET", "/users/me"): {"email": "x"}})))
    result = CliRunner().invoke(cli.main, ["auth", "login", "--no-browser", "-p", "work", "--authority", "https://sso.acme.example/realms/acme"])
    assert result.exit_code == 0, result.output
    assert not [c for c in auth.calls if c[0] == "browser"]
    assert auth.calls[0][0] == "/realms/acme/protocol/openid-connect/auth/device"
    assert profile(auth, "work")["authority"] == "https://sso.acme.example/realms/acme"


def test_the_session_is_used_then_renewed(auth):
    auth.path.write_text(f"[default]\ntoken = sk-key\nrefresh_token = refresh-1\naccess_token = access-0\nexpires_at = {int(time.time()) + 300}\n")
    credentials = Credentials.from_profile("default")
    assert credentials.is_configured and credentials.get_token().access_token == "access-0" and auth.refreshes == 0
    # the access token has run out: one refresh, written back for the next process
    credentials._expires_at = time.time() - 1
    assert credentials.get_token().access_token == "access-1"
    assert credentials.get_token().access_token == "access-1" and auth.refreshes == 1
    saved = profile(auth)
    assert saved["access_token"] == "access-1" and saved["refresh_token"] == "refresh-2" and saved["token"] == "sk-key"


def test_an_ended_session_says_to_login_again(auth):
    auth.path.write_text("[default]\nrefresh_token = refresh-1\n")
    auth.valid = False
    with pytest.raises(GwenlakeException, match="gwenlake auth login"):
        Credentials.from_profile("default").get_token()


def test_logout_forgets_the_session_and_keeps_the_rest(auth):
    auth.path.write_text("[default]\ntoken = sk-key\nbase_url = https://acme.gwenlakeatlas.com/api/v1\nrefresh_token = refresh-1\naccess_token = a\nexpires_at = 1\n")
    result = CliRunner().invoke(cli.main, ["auth", "logout"])
    assert result.exit_code == 0, result.output
    assert auth.calls[-1][0].endswith("/revoke") and auth.calls[-1][1]["token"] == "refresh-1"
    assert profile(auth) == {"token": "sk-key", "base_url": "https://acme.gwenlakeatlas.com/api/v1"}
    assert Credentials.from_profile("default").get_token().access_token == "sk-key"
    assert CliRunner().invoke(cli.main, ["auth", "logout"]).exit_code != 0


def test_whoami_is_me(monkeypatch):
    monkeypatch.setattr(cli, "make_client", lambda **kw: fake_client(FakeApi({("GET", "/users/me"): {"email": "ada@example.com"}})))
    assert "ada@example.com" in CliRunner().invoke(cli.main, ["whoami"]).output
