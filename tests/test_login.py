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


def platform(*slugs, sessions=True, projects=()):
    """The API as `auth login` meets it: the user's organizations, and the
    route that opens a session — or not, on a platform from before sessions."""
    routes = {("GET", "/users/me"): {"email": "ada@example.com"},
              ("GET", "/organizations"): {"object": "list", "data": [{"id": f"res.organization.{s}", "slug": s} for s in slugs]},
              ("GET", "/filesystem/projects"): {"object": "list", "data": [{"id": f"res.project.{p}", "slug": p} for p in projects]},
              ("DELETE", "/users/me/sessions/{id}"): 204}
    if sessions:
        routes[("POST", "/users/me/sessions")] = (201, {"id": "ses.1", "token": "gs_secret", "expires_at": "2030-01-01T00:00:00+00:00"})
    return FakeApi(routes)


def signs_in(monkeypatch, api):
    seen = []
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.append(kw) or fake_client(api))
    return seen


def test_login_trades_the_sign_in_for_a_session_of_one_organization(auth, monkeypatch):
    api = platform("acme")
    seen = signs_in(monkeypatch, api)
    monkeypatch.setattr(cli, "probe_endpoint", lambda url, token: "https://acme.gwenlakeatlas.com/api/v1" if url == "acme" else None)
    assert CliRunner().invoke(cli.main, ["auth", "login", "--host", "nowhere.example"]).exit_code != 0 and not auth.calls
    result = CliRunner().invoke(cli.main, ["auth", "login", "--host", "acme"])
    assert result.exit_code == 0, result.output
    assert "ABCD-EFGH" in result.output and "Signed in as ada@example.com, in organization acme" in result.output
    assert ("browser", "https://auth.test/device?user_code=ABCD-EFGH") in auth.calls
    assert auth.calls[0][1]["client_id"] == "gwenlake-cli" and "offline_access" in auth.calls[0][1]["scope"]

    # the sign-in token is used to open the session — with nothing confining it — and not kept
    assert seen == [{"api_key": "access-0", "base_url": "https://acme.gwenlakeatlas.com/api/v1", "organization": "", "project": ""}]
    opened = next(c for c in api.calls if c["method"] == "POST")
    assert opened["json"]["organization"] == "acme" and opened["json"]["project"] is None and "gwenlake" in opened["json"]["name"]
    saved = profile(auth)
    assert saved["session_token"] == "gs_secret" and saved["session_expires_at"] == "1893456000"
    assert saved["organization"] == "acme" and "refresh_token" not in saved and "access_token" not in saved
    assert saved["base_url"] == "https://acme.gwenlakeatlas.com/api/v1" and "authority" not in saved
    assert auth.calls[-1][0].endswith("/revoke") and auth.calls[-1][1]["token"] == "refresh-1"
    assert (auth.path.stat().st_mode & 0o777) == 0o600
    listing = CliRunner().invoke(cli.main, ["config", "list"]).output
    assert "login" in listing and "acme" in listing and "gs_secret" not in listing

    # the session is the credential, bound by the platform: the profile's names are not sent again
    credentials = Credentials.from_profile("default")
    assert credentials.get_token().access_token == "gs_secret"
    assert (credentials.organization, credentials.project) == (None, None)


def test_no_browser_only_prints_the_address(auth, monkeypatch):
    signs_in(monkeypatch, platform("acme"))
    result = CliRunner().invoke(cli.main, ["auth", "login", "--no-browser", "-p", "work", "--authority", "https://sso.acme.example/realms/acme"])
    assert result.exit_code == 0, result.output
    assert not [c for c in auth.calls if c[0] == "browser"]
    assert auth.calls[0][0] == "/realms/acme/protocol/openid-connect/auth/device"
    assert profile(auth, "work")["authority"] == "https://sso.acme.example/realms/acme"


def test_an_expired_session_says_to_login_again(auth):
    auth.path.write_text(f"[default]\nsession_token = gs_old\nsession_expires_at = {int(time.time()) - 1}\n")
    with pytest.raises(GwenlakeException, match="expired.*gwenlake auth login"):
        Credentials.from_profile("default").get_token()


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


# -- the organization a session is opened for -----------------------------------

def test_login_takes_the_organization_asked_for_or_asks(auth, monkeypatch):
    api = platform("acme", "globex")
    signs_in(monkeypatch, api)
    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "globex"])
    assert result.exit_code == 0, result.output
    assert profile(auth)["organization"] == "globex" and api.calls[-1]["json"]["organization"] == "globex"

    # several organizations and nobody to ask: no session for a guess, and the one there was stays
    auth.pending = 0
    result = CliRunner().invoke(cli.main, ["auth", "login"])
    assert result.exit_code != 0 and "--organization" in result.output
    assert profile(auth)["organization"] == "globex"

    monkeypatch.setattr(cli, "_interactive", lambda: True)
    result = CliRunner().invoke(cli.main, ["auth", "login"], input="acme\n")
    assert result.exit_code == 0, result.output
    assert profile(auth)["organization"] == "acme"

    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "initech"])
    assert result.exit_code != 0 and "no organization 'initech'" in result.output
    assert profile(auth)["organization"] == "acme"


def test_login_may_keep_the_session_to_one_project(auth, monkeypatch):
    api = platform("acme", "globex", projects=("sales",))
    signs_in(monkeypatch, api)

    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "acme", "--project", "sales"])
    assert result.exit_code == 0, result.output
    assert "organization acme, project sales only" in result.output
    assert next(c for c in api.calls if c["path"] == "/filesystem/projects")["query"] == {"organization_id": "res.organization.acme"}
    assert api.calls[-1]["json"]["project"] == "sales"
    saved = profile(auth)
    assert (saved["organization"], saved["project"]) == ("acme", "sales")

    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "acme", "--project", "nope"])
    assert result.exit_code != 0 and "no project 'nope'" in result.output

    # a session for the whole organization, after one for a project: the project goes
    assert CliRunner().invoke(cli.main, ["auth", "login", "--organization", "acme"]).exit_code == 0
    assert "project" not in profile(auth)


def test_logout_ends_the_session_on_the_platform(auth, monkeypatch):
    api = platform("acme")
    signs_in(monkeypatch, api)
    assert CliRunner().invoke(cli.main, ["auth", "login"]).exit_code == 0
    result = CliRunner().invoke(cli.main, ["auth", "logout"])
    assert result.exit_code == 0, result.output
    assert api.paths()[-1] == "DELETE /users/me/sessions/current"
    assert profile(auth) == {}
    assert CliRunner().invoke(cli.main, ["auth", "logout"]).exit_code != 0


def test_the_sessions_are_listed_and_ended(monkeypatch):
    api = FakeApi({("GET", "/users/me/sessions"): {"object": "list", "data": [{"id": "ses.1", "organization": "acme", "name": "laptop"}]},
                   ("DELETE", "/users/me/sessions/{id}"): 204})
    monkeypatch.setattr(cli, "make_client", lambda **kw: fake_client(api))
    listing = CliRunner().invoke(cli.main, ["auth", "sessions"]).output
    assert "ses.1" in listing and "acme" in listing
    assert CliRunner().invoke(cli.main, ["auth", "revoke", "ses.1"]).exit_code == 0
    assert api.paths()[-1] == "DELETE /users/me/sessions/ses.1"


# -- where the platform opens no session: the sign-in is kept, and named -----------

def test_a_platform_without_sessions_keeps_the_sign_in_named_after_the_organization(auth, monkeypatch):
    signs_in(monkeypatch, platform("acme", sessions=False, projects=("sales",)))
    result = CliRunner().invoke(cli.main, ["auth", "login", "--project", "sales"])
    assert result.exit_code == 0, result.output
    assert "does not open sessions" in result.output
    saved = profile(auth)
    assert saved["refresh_token"] == "refresh-1" and saved["access_token"] == "access-0" and "session_token" not in saved
    assert (saved["organization"], saved["project"]) == ("acme", "sales")
    credentials = Credentials.from_profile("default")
    assert (credentials.organization, credentials.project) == ("acme", "sales")
    assert not [c for c in auth.calls if c[0].endswith("/revoke")]


def test_a_user_without_an_organization_keeps_the_sign_in(auth, monkeypatch):
    signs_in(monkeypatch, platform())
    result = CliRunner().invoke(cli.main, ["auth", "login"])
    assert result.exit_code == 0, result.output
    saved = profile(auth)
    assert saved["refresh_token"] == "refresh-1" and "organization" not in saved


def test_the_client_sends_the_organization_and_project_it_is_told(auth, monkeypatch):
    from gwenlake import Gwenlake
    from gwenlake.credentials import write_profile

    def sent(client):
        api = FakeApi({("GET", "/users/me"): {}})
        client._client._client = httpx.Client(base_url="https://api.test/v1", transport=httpx.MockTransport(api.handler))
        client.users.me()
        headers = api.last()["headers"]
        return headers.get("x-gwenlake-organization"), headers.get("x-gwenlake-project")

    monkeypatch.delenv("GWENLAKE_ORGANIZATION", raising=False)
    monkeypatch.delenv("GWENLAKE_PROJECT", raising=False)
    write_profile("default", {"token": "sk_test", "organization": "acme", "project": "sales"})
    assert sent(Gwenlake(profile="default")) == ("acme", "sales")
    assert sent(Gwenlake(profile="default", organization="globex", project="")) == ("globex", None)
    assert sent(Gwenlake(profile="default", organization="")) == (None, "sales")  # set aside, explicitly
    assert sent(Gwenlake(api_key="sk_test")) == (None, None)
    monkeypatch.setenv("GWENLAKE_ORGANIZATION", "initech")
    monkeypatch.setenv("GWENLAKE_PROJECT", "ops")
    assert sent(Gwenlake(profile="default")) == ("initech", "ops")
    assert sent(Gwenlake(api_key="sk_test")) == ("initech", "ops")
