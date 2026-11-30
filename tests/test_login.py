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


def platform(*slugs, projects=()):
    """The API as `auth login` meets it: who signed in, and — when a scope is
    asked for — the user's organizations and projects. `projects` are
    `(slug, organization slug)` pairs."""
    listed = [{"id": f"res.project.{o}.{p}", "slug": p, "organization_id": f"res.organization.{o}"} for p, o in projects]

    def of(request: httpx.Request) -> httpx.Response:
        asked = request.url.params.get("organization_id")
        return httpx.Response(200, json={"object": "list", "data": [p for p in listed if not asked or p["organization_id"] == asked]})

    return FakeApi({("GET", "/users/me"): {"email": "ada@example.com"},
                    ("GET", "/organizations"): {"object": "list", "data": [{"id": f"res.organization.{s}", "slug": s} for s in slugs]},
                    ("GET", "/filesystem/projects"): of})


def signs_in(monkeypatch, api):
    seen = []
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.append(kw) or fake_client(api))
    return seen


def test_login_keeps_the_session_in_the_profile(auth, monkeypatch):
    api = platform("acme", "globex")
    seen = signs_in(monkeypatch, api)
    monkeypatch.setattr(cli, "probe_endpoint", lambda url, token: "https://acme.gwenlakeatlas.com/api/v1" if url == "acme" else None)
    assert CliRunner().invoke(cli.main, ["auth", "login", "--host", "nowhere.example"]).exit_code != 0 and not auth.calls
    result = CliRunner().invoke(cli.main, ["auth", "login", "--host", "acme"])
    assert result.exit_code == 0, result.output
    assert "ABCD-EFGH" in result.output and "Signed in as ada@example.com (profile" in result.output
    assert ("browser", "https://auth.test/device?user_code=ABCD-EFGH") in auth.calls
    assert auth.calls[0][1]["client_id"] == "gwenlake-cli" and "offline_access" in auth.calls[0][1]["scope"]

    # the sign-in is checked against the API, then kept: nothing is traded, nothing revoked
    assert seen == [{"api_key": "access-0", "base_url": "https://acme.gwenlakeatlas.com/api/v1", "organization": "", "project": ""}]
    assert api.paths() == ["GET /users/me"]  # no scope asked for: several organizations, and no question
    saved = profile(auth)
    assert saved["refresh_token"] == "refresh-1" and saved["access_token"] == "access-0"
    assert "organization" not in saved and "project" not in saved and "session_token" not in saved
    assert saved["base_url"] == "https://acme.gwenlakeatlas.com/api/v1" and "authority" not in saved
    assert not [c for c in auth.calls if c[0].endswith("/revoke")]
    assert (auth.path.stat().st_mode & 0o777) == 0o600
    listing = CliRunner().invoke(cli.main, ["config", "list"]).output
    assert "login" in listing and "refresh-1" not in listing


def test_login_says_when_the_profile_already_holds_an_api_key(auth, monkeypatch):
    signs_in(monkeypatch, platform("acme"))
    assert "API key" not in CliRunner().invoke(cli.main, ["auth", "login"]).output

    auth.pending = 0
    auth.path.write_text("[default]\ntoken = sk-key\n")
    result = CliRunner().invoke(cli.main, ["auth", "login"])
    assert result.exit_code == 0, result.output
    assert "also holds an API key" in result.output and "sk-key" not in result.output
    saved = profile(auth)
    assert saved["token"] == "sk-key" and saved["refresh_token"] == "refresh-1"


def test_no_browser_only_prints_the_address(auth, monkeypatch):
    signs_in(monkeypatch, platform("acme"))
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
    auth.path.write_text("[default]\ntoken = sk-key\nbase_url = https://acme.gwenlakeatlas.com/api/v1\norganization = acme\n"
                         "refresh_token = refresh-1\naccess_token = a\nexpires_at = 1\n")
    result = CliRunner().invoke(cli.main, ["auth", "logout"])
    assert result.exit_code == 0, result.output
    assert auth.calls[-1][0].endswith("/revoke") and auth.calls[-1][1]["token"] == "refresh-1"
    # the scope is the profile's, not the session's: it stays, for the key
    assert profile(auth) == {"token": "sk-key", "base_url": "https://acme.gwenlakeatlas.com/api/v1", "organization": "acme"}
    assert Credentials.from_profile("default").get_token().access_token == "sk-key"
    assert CliRunner().invoke(cli.main, ["auth", "logout"]).exit_code != 0


def test_whoami_is_me(monkeypatch):
    monkeypatch.setattr(cli, "make_client", lambda **kw: fake_client(FakeApi({("GET", "/users/me"): {"email": "ada@example.com"}})))
    assert "ada@example.com" in CliRunner().invoke(cli.main, ["whoami"]).output


# -- the organization and the project a profile is kept to ------------------------

def test_login_may_keep_the_profile_to_an_organization_and_a_project(auth, monkeypatch):
    api = platform("acme", "globex", projects=(("sales", "acme"), ("ops", "acme"), ("ops", "globex")))
    signs_in(monkeypatch, api)

    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "globex"])
    assert result.exit_code == 0, result.output
    assert "kept to organization globex (profile" in result.output
    saved = profile(auth)
    assert saved["organization"] == "globex" and "project" not in saved and saved["refresh_token"] == "refresh-1"

    auth.pending = 0
    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "acme", "--project", "sales"])
    assert result.exit_code == 0, result.output
    assert "kept to organization acme, project sales" in result.output
    assert api.last()["query"] == {"organization_id": "res.organization.acme"}
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("acme", "sales")

    # a project named alone brings its organization
    result = CliRunner().invoke(cli.main, ["auth", "login", "--project", "sales"])
    assert result.exit_code == 0, result.output
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("acme", "sales")

    # with nobody to ask, what is not given stays: the scope is the profile's
    assert CliRunner().invoke(cli.main, ["auth", "login"]).exit_code == 0
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("acme", "sales")
    # another organization: the project of the former one goes
    assert CliRunner().invoke(cli.main, ["auth", "login", "--organization", "globex"]).exit_code == 0
    assert profile(auth)["organization"] == "globex" and "project" not in profile(auth)
    # an empty option says none
    assert CliRunner().invoke(cli.main, ["auth", "login", "--organization", ""]).exit_code == 0
    assert "organization" not in profile(auth) and "project" not in profile(auth)


def test_login_asks_for_the_scope_in_a_terminal(auth, monkeypatch):
    """As `aws configure`: both are optional, Enter keeps what the profile
    has, `-` removes it, and a name that is nobody's is asked again."""
    signs_in(monkeypatch, platform("acme", "globex", projects=(("sales", "acme"), ("ops", "globex"))))
    monkeypatch.setattr(cli, "_interactive", lambda: True)

    result = CliRunner().invoke(cli.main, ["auth", "login"], input="\n\n")
    assert result.exit_code == 0, result.output
    assert "Your organizations: acme, globex" in result.output and "Organization [None]" in result.output
    assert "organization" not in profile(auth) and "project" not in profile(auth)

    auth.pending = 0
    result = CliRunner().invoke(cli.main, ["auth", "login"], input="initech\nacme\nsales\n")
    assert result.exit_code == 0, result.output
    assert "no organization 'initech' among yours" in result.output and "Your projects: sales" in result.output
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("acme", "sales")

    result = CliRunner().invoke(cli.main, ["auth", "login"], input="\n\n")
    assert "Organization [acme]" in result.output and "Project [sales]" in result.output
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("acme", "sales")

    # an option answers its question; the other is still asked
    result = CliRunner().invoke(cli.main, ["auth", "login", "--organization", "globex"], input="ops\n")
    assert result.exit_code == 0 and "Organization [" not in result.output, result.output
    assert (profile(auth)["organization"], profile(auth)["project"]) == ("globex", "ops")

    result = CliRunner().invoke(cli.main, ["auth", "login"], input="-\n\n")
    assert result.exit_code == 0, result.output
    assert "organization" not in profile(auth) and "project" not in profile(auth)


def test_a_scope_that_names_nothing_keeps_nothing(auth, monkeypatch):
    signs_in(monkeypatch, platform("acme", "globex", projects=(("sales", "acme"), ("ops", "acme"), ("ops", "globex"))))
    auth.path.write_text("[default]\ntoken = sk-key\n")
    for options, said in ((["--organization", "initech"], "no organization 'initech'"),
                          (["--organization", "globex", "--project", "sales"], "no project 'sales' in 'globex'"),
                          (["--project", "nope"], "no project 'nope'"),
                          (["--project", "ops"], "--organization")):
        auth.pending, auth.calls[:] = 0, []
        result = CliRunner().invoke(cli.main, ["auth", "login", *options])
        assert result.exit_code != 0 and said in result.output, result.output
        # the sign-in nothing keeps is ended, and the profile is as it was
        assert auth.calls[-1][0].endswith("/revoke") and auth.calls[-1][1]["token"] == "refresh-1"
        assert profile(auth) == {"token": "sk-key"}


def test_set_profile_sets_and_removes_the_scope(auth):
    assert CliRunner().invoke(cli.main, ["config", "set-profile", "work", "--token", "sk_test", "--organization", "acme", "--project", "sales"]).exit_code == 0
    assert profile(auth, "work") == {"token": "sk_test", "organization": "acme", "project": "sales"}
    assert CliRunner().invoke(cli.main, ["config", "set-profile", "work", "--project", ""]).exit_code == 0
    assert profile(auth, "work") == {"token": "sk_test", "organization": "acme"}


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
    # the scope is the profile's, whatever it signs in with: a key, or a session
    write_profile("default", {"token": "sk_test", "organization": "acme", "project": "sales"})
    assert sent(Gwenlake(profile="default")) == ("acme", "sales")
    write_profile("work", {"refresh_token": "refresh-1", "access_token": "access-0",
                           "expires_at": str(int(time.time()) + 300), "organization": "acme"})
    assert sent(Gwenlake(profile="work")) == ("acme", None)
    write_profile("open", {"token": "sk_test"})
    assert sent(Gwenlake(profile="open")) == (None, None)
    assert sent(Gwenlake(profile="work", organization="", project="")) == (None, None)
    assert sent(Gwenlake(profile="default", organization="globex", project="ops")) == ("globex", "ops")
    monkeypatch.setenv("GWENLAKE_ORGANIZATION", "initech")
    monkeypatch.setenv("GWENLAKE_PROJECT", "ops")
    assert sent(Gwenlake(profile="default")) == ("initech", "ops")
    assert sent(Gwenlake(api_key="sk_test", organization="", project="")) == (None, None)  # set aside, explicitly


def test_the_command_line_names_a_scope_before_the_command(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.append(kw) or fake_client(FakeApi({("GET", "/users/me"): {}})))
    assert CliRunner().invoke(cli.main, ["--organization", "acme", "--project", "sales", "whoami"]).exit_code == 0
    assert (seen[-1]["organization"], seen[-1]["project"]) == ("acme", "sales")
    assert CliRunner().invoke(cli.main, ["whoami"]).exit_code == 0
    assert (seen[-1]["organization"], seen[-1]["project"]) == (None, None)  # left to the environment and the profile
