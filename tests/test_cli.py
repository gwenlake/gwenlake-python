"""The command line against the fake API, through click's runner."""

import json

import pyarrow as pa
import pytest
from click.testing import CliRunner

from gwenlake import cli
from conftest import FakeApi, fake_client

PROJECTS = {"object": "list", "data": [{"id": "res.project.p", "alias": "fleetsight", "name": "FleetSight", "updated_at": "2026-10-29T10:00:00Z"}]}
DATASETS = {"object": "list", "data": [{"id": "res.dataset.d", "alias": "aisdk_positions", "name": "AISDK positions", "type": "iceberg", "updated_at": "2026-10-29"}]}


@pytest.fixture
def api(monkeypatch):
    api = FakeApi({("GET", "/filesystem/projects"): PROJECTS, ("GET", "/datasets"): DATASETS})
    monkeypatch.setattr(cli, "make_client", lambda **kw: fake_client(api))
    return api


def run(*args, input=None):
    result = CliRunner().invoke(cli.main, list(args), input=input, catch_exceptions=False)
    return result


def test_listings_print_a_table_or_json(api):
    out = run("datasets", "list", "--project", "fleetsight").output
    assert "aisdk_positions" in out and out.splitlines()[0].startswith("id")
    assert api.calls[-1]["query"] == {"project_id": "res.project.p"}       # the slug was resolved
    out = run("--json", "projects", "list").output
    assert json.loads(out)[0]["alias"] == "fleetsight"


def test_projects_list_names_each_organization_by_its_slug(api):
    org = "res.organization.o"
    api.routes[("GET", "/filesystem/projects")] = {"object": "list", "data": [
        {**PROJECTS["data"][0], "organization_id": org},
        {"id": "res.project.q", "alias": "elsewhere", "name": "Elsewhere", "organization_id": "res.organization.unseen"}]}
    api.routes[("GET", "/organizations")] = {"object": "list", "data": [{"id": org, "slug": "acme", "name": "Acme"}]}
    lines = run("projects", "list").output.splitlines()
    assert lines[0].split()[:3] == ["id", "slug", "organization"]
    assert "acme" in lines[2] and "res.organization.unseen" in lines[3]    # an organization not listed keeps its id
    # --json is what the API answered
    assert "organization" not in json.loads(run("--json", "projects", "list").output)[0]
    # --organization takes the slug
    run("projects", "list", "--organization", "acme")
    assert [c for c in api.calls if c["path"] == "/filesystem/projects"][-1]["query"] == {"organization_id": org}
    assert "no organization 'nope'" in run("projects", "list", "--organization", "nope").output
    # the organizations cannot be listed: the projects still are
    api.routes[("GET", "/organizations")] = 403
    assert "fleetsight" in run("projects", "list").output


def test_a_listing_is_ordered_by_organization_then_project_then_slug(api):
    api.routes[("GET", "/organizations")] = {"object": "list", "data": [
        {"id": "res.organization.z", "slug": "acme"}, {"id": "res.organization.a", "slug": "zenith"}]}
    api.routes[("GET", "/filesystem/projects")] = {"object": "list", "data": [
        {"id": "res.project.1", "slug": "sales", "organization_id": "res.organization.z"},
        {"id": "res.project.2", "slug": "ops", "organization_id": "res.organization.z"},
        {"id": "res.project.3", "slug": "alpha", "organization_id": "res.organization.a"}]}
    api.routes[("GET", "/datasets")] = {"object": "list", "data": [
        {"id": "res.dataset.1", "slug": "orders", "project_id": "res.project.3"},
        {"id": "res.dataset.2", "slug": "visits", "project_id": "res.project.1"},
        {"id": "res.dataset.3", "slug": "leads", "project_id": "res.project.1"},
        {"id": "res.dataset.4", "alias": "trucks", "project_id": "res.project.2"}]}

    lines = run("datasets", "list").output.splitlines()

    # several projects: each row names its own, by its slug, and they come by
    # organization (acme before zenith), then project, then dataset
    assert lines[0].split()[:3] == ["id", "project", "slug"]
    assert [line.split()[1:3] for line in lines[2:]] == [
        ["ops", "trucks"], ["sales", "leads"], ["sales", "visits"], ["alpha", "orders"]]
    assert [p["slug"] for p in json.loads(run("--json", "projects", "list").output)] == ["sales", "ops", "alpha"]
    assert [line.split()[1] for line in run("projects", "list").output.splitlines()[2:]] == ["ops", "sales", "alpha"]


def test_a_listing_within_one_project_has_no_project_column(api):
    lines = run("datasets", "list", "--project", "fleetsight").output.splitlines()
    assert lines[0].split()[:2] == ["id", "slug"] and "project" not in lines[0].split()


def test_a_dataset_is_named_project_dot_dataset(api):
    api.routes[("GET", "/datasets/{id}")] = {"id": "res.dataset.d", "alias": "aisdk_positions"}
    result = run("datasets", "get", "fleetsight.aisdk_positions")
    assert result.exit_code == 0 and api.paths()[-1] == "GET /datasets/res.dataset.d"
    result = run("datasets", "get", "fleetsight.nope")
    assert result.exit_code == 1 and "No dataset 'nope'" in result.output


def _ipc(table):
    sink = pa.BufferOutputStream()
    with pa.ipc.new_file(sink, table.schema) as w:
        w.write_table(table)
    return sink.getvalue().to_pybytes()


def test_sql_prints_rows_or_writes_a_file(api, tmp_path):
    table = pa.table({"zone": ["brest", "gulf_of_lion"], "n": [3, 5]})
    api.routes[("POST", "/sql/statements")] = _ipc(table)
    out = run("sql", "SELECT zone, count(*) n FROM 'fleetsight.aisdk_positions' GROUP BY 1", "--limit", "10").output
    assert "brest" in out and "gulf_of_lion" in out
    assert api.last()["json"]["limit"] == 10 and api.last()["json"]["format"] == "pyarrow"
    target = tmp_path / "zones.parquet"
    result = run("sql", "SELECT 1 LIMIT 1", "--out", str(target))
    assert result.exit_code == 0 and "2 rows written" in result.output and target.exists()


def test_sql_writes_to_stdout(api):
    import io
    import pyarrow.parquet as pq

    api.routes[("POST", "/sql/statements")] = _ipc(pa.table({"zone": ["brest", "gulf_of_lion"]}))
    result = CliRunner().invoke(cli.main, ["sql", "SELECT 1", "-o", "-", "--format", "parquet"], catch_exceptions=False)
    assert result.exit_code == 0 and "2 rows written to stdout" in result.stderr
    assert pq.read_table(io.BytesIO(result.stdout_bytes)).column("zone").to_pylist() == ["brest", "gulf_of_lion"]
    result = CliRunner().invoke(cli.main, ["sql", "SELECT 1", "-o", "-"])
    assert result.exit_code != 0 and "--format" in result.output


def test_export_writes_a_whole_dataset(api, tmp_path):
    table = pa.table({"id": [1, 2]})
    api.routes[("POST", "/sql/statements")] = _ipc(table)
    target = tmp_path / "positions.csv"
    result = run("datasets", "export", "fleetsight.aisdk_positions", "--out", str(target), "--where", "zone = 'brest'")
    assert result.exit_code == 0
    assert api.last()["json"]["statement"].startswith("SELECT * FROM (SELECT * FROM 'fleetsight.aisdk_positions' WHERE zone = 'brest') AS __page LIMIT 50000 OFFSET 0")
    assert target.read_text().splitlines()[0] == '"id"'


def test_builds_run_resolves_the_target_and_waits(api, monkeypatch):
    monkeypatch.setattr("gwenlake._resource.time.sleep", lambda s: None)
    api.routes[("POST", "/orchestration/builds")] = {"group_id": "g", "target_id": "res.dataset.d", "builds": [{"id": "build.1", "status": "PENDING"}]}
    api.routes[("GET", "/orchestration/builds/{id}")] = {"id": "build.1", "status": "SUCCESS", "target_id": "res.dataset.d"}
    result = run("builds", "run", "fleetsight.aisdk_positions", "--target-only", "--wait")
    assert result.exit_code == 0 and "SUCCESS" in result.output
    posted = [c for c in api.calls if (c["method"], c["path"]) == ("POST", "/orchestration/builds")]
    assert posted[-1]["json"] == {"target_id": "res.dataset.d", "target_only": True}
    api.routes[("GET", "/orchestration/builds/{id}")] = {"id": "build.1", "status": "FAILED", "error_message": "boom"}
    assert run("builds", "run", "fleetsight.aisdk_positions", "--wait").exit_code == 1


def test_schedules_create_builds_the_trigger_and_action(api):
    api.routes[("POST", "/schedules")] = {"id": "res.schedule.s"}
    result = run("schedules", "create", "--project", "fleetsight", "--name", "Nightly", "--cron", "0 6 * * *",
                 "--time-zone", "Europe/Paris", "--target", "fleetsight.aisdk_positions")
    assert result.exit_code == 0
    assert api.last()["json"] == {"name": "Nightly", "project_id": "res.project.p", "enabled": True,
                                  "trigger": {"type": "time", "cron": "0 6 * * *", "time_zone": "Europe/Paris"},
                                  "action": {"type": "build", "target_ids": ["res.dataset.d"]}}


def test_transform_parameters_accept_json_values(api):
    api.routes[("GET", "/transforms/{id}")] = {"id": "res.transform.t", "config": {"function": "f"}}
    api.routes[("PATCH", "/transforms/{id}")] = {"id": "res.transform.t"}
    run("transforms", "set-parameters", "res.transform.t", "listen_seconds=600", 'zones=[{"slug":"x"}]', "api_key=abc")
    assert api.last()["json"]["config"]["parameters"] == {"listen_seconds": 600, "zones": [{"slug": "x"}], "api_key": "abc"}


def test_config_profiles_are_written_to_the_credentials_file(monkeypatch, tmp_path):
    path = tmp_path / "credentials"
    monkeypatch.setattr(cli.Credentials, "_default_config_path", staticmethod(lambda: str(path)))
    probed = []
    monkeypatch.setattr(cli, "probe_endpoint", lambda url, token: probed.append((url, token)) or "https://atlas.client.example/api/v1")
    result = run("config", "set-profile", "client", "--token", "sk-1234567890abcdef", "--base-url", "atlas.client.example")
    assert result.exit_code == 0 and path.exists() and probed == [("atlas.client.example", "sk-1234567890abcdef")]
    assert "[client]" in path.read_text() and "base_url = https://atlas.client.example/api/v1" in path.read_text()
    result = run("config", "set-profile", "client", "--base-url", "atlas.client.example/api", "--no-probe")
    assert result.exit_code == 0 and "base_url = https://atlas.client.example/api/v1" in path.read_text()
    monkeypatch.setattr(cli, "probe_endpoint", lambda url, token: None)
    result = run("config", "set-profile", "client", "--base-url", "nowhere.example")
    assert result.exit_code == 1 and "no API found" in result.output
    out = run("config", "list").output
    assert "client" in out and "sk-123...cdef" in out and "sk-1234567890abcdef" not in out
    assert run("config", "remove-profile", "client").exit_code == 0 and "[client]" not in path.read_text()
    assert run("config", "path").output.strip() == str(path)

    from gwenlake.credentials import Credentials
    (tmp_path / "credentials").write_text("[tenant]\ntoken = t\nbase_url = https://tenant/v1\n\n[acme]\ntoken = t\nhost = atlas.acme.example\n")
    monkeypatch.setattr(Credentials, "_default_config_path", staticmethod(lambda: str(path)))
    assert Credentials.from_profile("tenant").base_url == "https://tenant/v1"
    assert Credentials.from_profile("acme").base_url == "atlas.acme.example"            # completed by the client:
    from gwenlake.client import _resolve_base_url
    monkeypatch.delenv("GWENLAKE_BASE_URL", raising=False)
    assert _resolve_base_url(None, Credentials.from_profile("acme")) == "https://atlas.acme.example/v1"

    # `host` or `hostname` naming a tenant: its endpoint on gwenlakeatlas.com
    (tmp_path / "credentials").write_text(
        "[a]\ntoken = t\nhost = acme\n\n[b]\ntoken = t\nhostname = acme\n\n"
        "[c]\ntoken = t\nhostname = https://atlas.acme.example/api/v1\n\n"
        "[d]\ntoken = t\nhostname = acme\nbase_url = https://explicit/v1\n\n"
        "[oauth]\nclient_id = i\nclient_secret = s\nhostname = https://auth.gwenlake.com\n\n"
        "[oauth-tenant]\nclient_id = i\nclient_secret = s\nhostname = acme\n")
    resolved = {name: _resolve_base_url(None, Credentials.from_profile(name)) for name in ("a", "b", "c", "d", "oauth", "oauth-tenant")}
    assert resolved == {"a": "https://acme.gwenlakeatlas.com/api/v1", "b": "https://acme.gwenlakeatlas.com/api/v1",
                        "c": "https://atlas.acme.example/api/v1", "d": "https://explicit/v1",
                        "oauth": "https://atlas.gwenlake.com/api/v1",          # a URL beside client credentials: the OAuth server
                        "oauth-tenant": "https://acme.gwenlakeatlas.com/api/v1"}
    assert Credentials.from_profile("oauth").hostname == "https://auth.gwenlake.com"


def test_the_endpoint_can_be_given_on_the_command_line(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.update(kw) or fake_client(FakeApi({("GET", "/users/me"): {"email": "x"}})))
    assert run("--base-url", "https://atlas.client.example/v1", "--profile", "client", "me").exit_code == 0
    assert seen == {"profile": "client", "api_key": None, "base_url": "https://atlas.client.example/v1",
                    "organization": None, "project": None}


def test_the_global_options_also_follow_the_command(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "make_client", lambda **kw: seen.update(kw) or fake_client(FakeApi({("GET", "/users/me"): {"email": "x"}})))
    result = run("me", "--profile", "client", "--base-url", "https://atlas.client.example/v1", "--json")
    assert result.exit_code == 0 and '"email": "x"' in result.output
    assert seen == {"profile": "client", "api_key": None, "base_url": "https://atlas.client.example/v1",
                    "organization": None, "project": None}
    assert run("config", "list", "-p", "client").exit_code == 0


def test_config_endpoints_lists_the_known_ones(monkeypatch):
    monkeypatch.delenv("GWENLAKE_BASE_URL", raising=False)
    out = run("config", "endpoints").output
    assert "atlas     https://atlas.gwenlake.com/api/v1" in out and "https://<tenant>.gwenlakeatlas.com/api/v1" in out
    assert "current: https://atlas.gwenlake.com/api/v1" in out
    assert "current: https://acme.gwenlakeatlas.com/api/v1" in run("--base-url", "acme", "config", "endpoints").output
    out = run("--base-url", "atlas", "config", "endpoints").output
    assert "current: https://atlas.gwenlake.com/api/v1" in out
