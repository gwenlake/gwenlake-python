# Gwenlake Python Library

The Gwenlake Python library gives applications written in Python access to the
Gwenlake APIs (inference: models, chat completions, embeddings) and to
**Gwenlake Atlas**, the data platform: projects, datasets, files, SQL,
transforms, builds, schedules, lineage, repositories, models, agents. One
`Gwenlake` client wraps every resource behind one authenticated transport, and
the `gwenlake` command (alias `glk`) offers the same from the terminal.

## Documentation

The full documentation is at **[docs.gwenlake.com/atlas](https://docs.gwenlake.com/atlas)**:

- [Quickstart](https://docs.gwenlake.com/atlas/quickstart): install, sign in, a first query
- [Authentication](https://docs.gwenlake.com/atlas/authentication): signing in from the terminal, API keys, profiles, OAuth2 clients
- [Command line](https://docs.gwenlake.com/atlas/cli): the `gwenlake` command, its resources and endpoints
- [API reference](https://docs.gwenlake.com/atlas/api-reference/introduction): the REST API behind the library
- [Changelog](https://docs.gwenlake.com/atlas/changelog): what changed in the platform and the library

This README is a tour of the library; the guides there go further on each resource.

## Installation

```sh
pip install -U gwenlake
```

Or install the latest development version straight from GitHub:

```sh
pip install -U git+https://github.com/gwenlake/gwenlake-python
```

## Authentication

The client authenticates with a Bearer token, resolved in this order:

1. an explicit `api_key` / `credentials` passed to the client,
2. a named `profile`,
3. the `GWENLAKE_API_KEY` environment variable,
4. the `default` profile in `~/.gwenlake/credentials`.

```bash
export GWENLAKE_API_KEY='sk-...'
```

```python
from gwenlake import Gwenlake

# uses GWENLAKE_API_KEY, or the default ~/.gwenlake/credentials profile
client = Gwenlake()

# or pass the key explicitly
client = Gwenlake(api_key="sk-...")

# or pick a profile from ~/.gwenlake/credentials
client = Gwenlake(profile="myteam")
```

The `~/.gwenlake/credentials` file is an INI file with one section per profile,
holding a static `token` (API key), OAuth2 `client_id` / `client_secret`, or the
session of `gwenlake auth login` (below).

### Signing in through the browser

Instead of an API key, a user can sign in from the terminal:

```sh
gwenlake auth login         # opens the browser; the session goes to the default profile
gwenlake whoami             # who the session (or the key) belongs to
gwenlake auth logout        # ends the session and forgets it
```

`auth login` runs the OAuth2 device flow (with PKCE): it prints an address and a
code, opens the address in the browser, and waits for the sign-in to be
approved there (check that the page shows the same code). It then says who is
signed in:

```text
To sign in, open:

    https://auth.gwenlake.com/realms/gwenlake/device?user_code=WDJB-MJHT

and check that the page shows the code WDJB-MJHT.
Waiting for the sign-in to be approved...
Signed in as jane@acme.example (profile 'default' of /home/jane/.gwenlake/credentials).
```

The session is kept in the profile, so there is nothing to export, and it is
renewed by itself. The library reads it like any other profile:

```python
client = Gwenlake()                 # the session of the default profile
client = Gwenlake(profile="acme")   # the one of `gwenlake auth login --profile acme`
```

| Option | |
| --- | --- |
| `--profile NAME` | the profile that keeps the session (default: `default`) |
| `--host NAME` | the platform to sign in to when it is not the default: a tenant's name (`acme`), a host or a URL; remembered by the profile |
| `--no-browser` | only print the address — a remote shell, a container: open it on any device |
| `--organization SLUG` | keep the profile to one of your organizations, without being asked (`""`: none) |
| `--project SLUG` | keep the profile to one project, without being asked (`""`: none) |
| `--authority URL`, `--client-id ID` | a platform with its own identity provider: its OpenID issuer and the OAuth client of the command line there (also `GWENLAKE_AUTH_URL`, `GWENLAKE_AUTH_CLIENT_ID`); remembered by the profile |

```sh
gwenlake auth login --host acme --profile acme  # another platform, in its own profile
gwenlake --profile acme datasets list
gwenlake auth login --no-browser                # a remote shell: only prints the address
gwenlake auth logout --profile acme
```

The session is yours: it reaches every organization you belong to. A profile
can be kept to **one organization**, or to **one project**, both optional.
Once signed in, `auth login` asks, the way `aws configure` does — Enter keeps
the value in brackets, `-` removes it:

```text
The profile may be kept to one organization, or one project (optional: Enter keeps the value in brackets, - removes it).
Your organizations: acme, globex
Organization [None]: acme
Your projects: ops, sales
Project [None]:
Signed in as jane@acme.example, kept to organization acme (profile 'default' of /home/jane/.gwenlake/credentials).
```

An option answers its question in advance, and without a terminal nothing is
asked: what is not given stays as the profile has it.

```sh
gwenlake auth login --organization acme                    # one of your organizations
gwenlake auth login --organization acme --project sales --profile sales
gwenlake config set-profile default --organization acme    # the same, without signing in again
gwenlake config set-profile default --organization ""      # and back to all of them
```

```ini
[default]
refresh_token = ...
access_token = ...
expires_at = 1893456000
organization = acme
project = sales
```

For one command, the same before the command — `gwenlake --organization acme
datasets list`, `gwenlake --organization acme --project sales builds list` —
or `GWENLAKE_ORGANIZATION` / `GWENLAKE_PROJECT`; these win over the profile.

`organization` and `project` (slugs) are keys of the profile, not of the
session: they apply the same beside an API key, and stay after
`auth logout`. A client names them with every request
(`X-Gwenlake-Organization`, `X-Gwenlake-Project`), and the platform then
answers for nothing outside — and refuses a name you are not a member of. They
only narrow what the credential reaches. A client can say the same for
itself, which wins over the profile: `Gwenlake(organization="acme",
project="sales")`, or `GWENLAKE_ORGANIZATION` / `GWENLAKE_PROJECT`; an empty
string sets the profile's aside.

Which credentials win:

- in a profile that also holds an API key (`token`), the session wins until
  `gwenlake auth logout`, which revokes the session and leaves the key;
- `GWENLAKE_API_KEY` still comes before the `default` profile: unset it, or pass
  `--profile default`, to use the session (`auth login` says so when it is set);
- `gwenlake config list` shows `login` in the `auth` column of a profile holding
  a session.

A session is a person's. A service, a scheduled job or CI should keep using an
API key or an OAuth2 client. More in the documentation:
[Authentication](https://docs.gwenlake.com/atlas/authentication#signing-in-from-the-terminal).

## Projects

```python
projects = client.projects.list()
for p in projects:
    print(p["slug"], p["id"])

project = client.projects.get("res.project.…")
```

## Datasets

```python
datasets = client.datasets.list()
for d in datasets:
    print(d["slug"], d["id"])

dataset = client.datasets.get("res.dataset.…")
```

## Files

Files live inside a dataset.

```python
dataset_id = "res.dataset.…"

# list files
for f in client.files.list(dataset_id):
    print(f["filename"], f["file_size"])

# upload a local file (optionally into a subdirectory with path=...)
client.files.upload(dataset_id, "report.pdf")
client.files.upload(dataset_id, "report.pdf", path="docs")

# download a file
content = client.files.download(dataset_id, "report.pdf")

# presigned URL / delete
url = client.files.presigned_url(dataset_id, "report.pdf")
client.files.delete(dataset_id, "report.pdf")
```

## SQL

Run SQL against a dataset (DuckDB), referencing it as
`'<project_slug>.<dataset_slug>'`. With `format="json"` the rows are returned
under `data`:

```python
result = client.statements.create(
    statement="SELECT * FROM 'flights.flight-data' LIMIT 10",
    format="json",
)
for row in result["data"]:
    print(row)
```

Pass a `connection_id` to run the statement against a connection's native engine
(PostgreSQL, S3, …) instead of a dataset.

### Read a result whole, export it

`statements.create` answers one request, capped at 1000 rows unless the
statement carries its own `LIMIT`. To read a result whole, the library pages
it (`LIMIT`/`OFFSET` around your statement) and gives it back as Arrow, as a
DataFrame, or written to a file whose format follows its extension:

```python
table = client.statements.read_all("SELECT * FROM 'fleetsight.aisdk_positions' WHERE zone = 'brest'")
df = client.statements.to_dataframe("SELECT * FROM 'fleetsight.aisdk_vessels'")

client.statements.to_file("SELECT * FROM 'fleetsight.aisdk_positions'", "positions.parquet")
client.statements.to_file("SELECT mmsi, name FROM 'fleetsight.aisdk_vessels'", "vessels.csv")
client.statements.to_file("SELECT * FROM 'fleetsight.aisdk_vessels'", "vessels.jsonl")   # or .json, one array
client.statements.to_file("SELECT * FROM 'fleetsight.aisdk_vessels'", sys.stdout.buffer, format="parquet")   # a stream: format= required

for page in client.statements.iter_arrow("SELECT * FROM 'fleetsight.aisdk_positions'", page_rows=100_000):
    ...   # pyarrow.Table, 100 000 rows at a time
```

## Atlas resources

Every route of the Atlas catalog has a method, under the resource it belongs
to. Datasets are referred to by id, or by `"<project>.<dataset>"` through
`client.resolve(ref)`.

| Attribute | Covers |
| --- | --- |
| `client.projects`, `client.filesystem` | projects, folders, search, move/rename/restore of any resource |
| `client.datasets`, `client.files` | datasets (create, update, summary, branches, `delete_rows`, maintenance, search) and their files |
| `client.statements`, `client.queries` | ad hoc SQL, stored SQL queries and their versions |
| `client.transforms` | the producers of the lineage (`set_parameters`, `execute`, `functions`) |
| `client.builds` | builds (`run`, `plan`, `wait`, `run_and_wait`, `logs`, `cancel`) and asynchronous tasks |
| `client.schedules` | cron schedules (`time_trigger`, `build_action`, `trigger`, `enable`) |
| `client.lineage` | the lineage graph, data branches of a lineage cone, workflow positions |
| `client.repositories` | repositories, `scan_lineage`, and the git routes (tree, file, commit, branches) |
| `client.connections` | connections, their files, `query`, `test`, credentials |
| `client.ml_models`, `client.mediasets`, `client.syncs`, `client.flows` | ML models, mediasets, syncs, flows |
| `client.agents`, `client.skills`, `client.tools`, `client.ontologies`, `client.applications` | agents and what they use |
| `client.organizations`, `client.users`, `client.api_keys` | the tenant, you, the keys |

```python
dataset = client.resolve("fleetsight.aisdk_positions")

batch = client.builds.run_and_wait(dataset, target_only=True)       # build it, follow it
print(client.builds.logs(batch["builds"][-1]["id"])["logs"])

from gwenlake.schedules import build_action, time_trigger
client.schedules.create({"name": "Nightly refresh", "project_id": project_id,
                         "trigger": time_trigger("0 6 * * *", "Europe/Paris"),
                         "action": build_action(dataset), "enabled": True})

scan = client.repositories.scan_lineage(repository_id, wait=True)    # re-read the code's producers
print(scan["result"]["transforms_found"], scan["result"]["warnings"])

client.transforms.set_parameters(transform_id, {"listen_seconds": 600})
```

`tests/test_openapi_coverage.py` checks that every route of the catalog's
OpenAPI description has a method; a route left out on purpose is listed there.

## Command line

Installing the library adds `gwenlake` (and the shorter `glk`): the same
resources in noun-verb form, printing tables or, with `--json`, the API's answer
(reference: [Command line](https://docs.gwenlake.com/atlas/cli)).

```sh
gwenlake auth login                                               # sign in through the browser, once
gwenlake me
gwenlake projects list                                            # each with its organization's slug; --organization acme
gwenlake datasets list --project fleetsight
gwenlake datasets summary fleetsight.aisdk_positions
gwenlake sql "SELECT zone, count(*) FROM 'fleetsight.aisstream_positions' GROUP BY 1"
gwenlake sql "SELECT * FROM 'fleetsight.aisdk_vessels'" --out vessels.parquet       # or .csv, .json, .jsonl
gwenlake datasets export fleetsight.aisdk_positions --out positions.csv --where "zone = 'brest'"
gwenlake builds run fleetsight.aisstream_vessels --wait          # each step on stderr; --follow adds the logs
gwenlake builds run fleetsight.aisstream_vessels --dry-run       # the builds it would run, in order; starts nothing
gwenlake builds run fleetsight.vessels fleetsight.positions      # several targets, one batch each
gwenlake builds list --project fleetsight --status failed --since 1d   # also --trigger schedule
gwenlake builds logs build.58d2bddbad62 --follow                  # -f: new lines until the build ends
gwenlake builds retry build.58d2bddbad62 --wait                   # its target again, on the same data branch
gwenlake builds propagate fleetsight.aisdk_positions --wait       # everything downstream of it, not itself
gwenlake builds cancel build.58d2bddbad62 --batch                 # every build of its batch still pending or running
gwenlake schedules create --project fleetsight --name "Nightly" --cron "0 6 * * *" --time-zone Europe/Paris --target fleetsight.aisdk_quality_by_day
gwenlake repositories scan res.repository.… --wait
gwenlake transforms set-parameters res.transform.… listen_seconds=600
gwenlake files upload fleetsight.aisdk_positions_raw day.parquet --mode APPEND
```

`-o` is the short form of `--out`. `-o -` writes the result to stdout, so it can
travel through a pipe or ssh; give `--format` then (there is no extension to
read it from). Only the data goes to stdout, the row count goes to stderr:

```sh
gwenlake sql "SELECT * FROM 'fleetsight.aisdk_vessels'" -o - --format parquet > vessels.parquet
gwenlake datasets export fleetsight.aisdk_positions -o - --format jsonl | jq .zone
ssh server sh <<'EOF' > runs.parquet
gwenlake sql "SELECT * FROM 'fleetsight.aisdk_ingestion_runs'" --profile fleetsight -o - --format parquet
EOF
```

Credentials: `--api-key`, `--profile NAME` (a section of `~/.gwenlake/credentials`),
`GWENLAKE_API_KEY` (a `.env` in the current directory is read), or the `default`
profile. A profile holds an API key or the session of `gwenlake auth login`
(see [Signing in through the browser](#signing-in-through-the-browser)).

## Endpoints

| Short name | URL | Serves |
| --- | --- | --- |
| `atlas` (default) | `https://atlas.gwenlake.com/api/v1` | the Gwenlake APIs and the Atlas catalog |
| a tenant's name, `acme` | `https://acme.gwenlakeatlas.com/api/v1` | the platform of one tenant |
| a host or a URL | `https://atlas.acme.example/v1` or `/api/v1` | a platform on its own host; given a bare host, the prefix is probed |

The endpoint is `base_url=` on the client or `--base-url` on the command line,
else `GWENLAKE_BASE_URL`, else the one of the credentials profile, else
`atlas`. A profile names its tenant with `host` (or `hostname`), or gives a URL
with `base_url`:

```ini
[acme]
token = sk-...
host = acme                 # https://acme.gwenlakeatlas.com/api/v1

[elsewhere]
token = sk-...
base_url = https://atlas.acme.example/api/v1
```

The constants live in `gwenlake.constants` (`GWENLAKE_ATLAS_URL`,
`GWENLAKE_TENANT_URL`, `KNOWN_ENDPOINTS`), and `gwenlake config endpoints`
prints them with the one in use.

```sh
gwenlake config set-profile acme --token sk-... --hostname acme
gwenlake config set-profile elsewhere --token sk-... --base-url https://atlas.acme.example/api/v1
gwenlake --profile acme datasets list
gwenlake config list        # the profiles, secrets masked
```

`gwenlake <resource> --help` lists the commands of a resource.

## Transforms

A transforms layer (`gwenlake.transforms`) lets you write
dataset-to-dataset transformations as decorated functions. Datasets (and
models) are addressed as `"<project_slug>.<slug>"` — the same handle used in
SQL.

`transform_df` — the function receives each `Input` as a `pandas.DataFrame` and
**returns** the DataFrame to write to the (single) `Output`. The result is
written automatically (snapshot/replace by default):

```python
from gwenlake.transforms import transform_df, Input, Output

@transform_df(
    raw_data=Input("Project_A.users"),
    processed_data=Output("Project_A.users_filtered"),
)
def process(raw_data):
    df = raw_data[raw_data["age"] >= 18].copy()
    df["name_upper"] = df["name"].str.upper()
    return df

process(client)   # reads, computes, writes
```

With several `Output`s, return a dict keyed by their keyword names; each
DataFrame is written to the matching dataset:

```python
@transform_df(
    raw=Input("Project_A.contacts"),
    valid=Output("Project_A.contacts_valid"),
    rejected=Output("Project_A.contacts_rejected"),
)
def split(raw):
    ok = raw["email"].str.contains("@")
    return {"valid": raw[ok], "rejected": raw[~ok]}
```

`transform` — the lower-level form: the function receives `TransformInput` /
`TransformOutput` objects and reads/writes explicitly. Use it for non-tabular
data (images, PDFs, …) via `.filesystem()`:

```python
from gwenlake.transforms import transform, Input, Output

@transform(
    my_input=Input("Project_A.users"),
    my_output=Output("Project_A.users_distinct"),
)
def dedupe_users(my_input, my_output):
    df = my_input.dataframe()
    # mode="replace" (default) clears the dataset first; "append" keeps existing files
    my_output.write_dataframe(df.drop_duplicates(), mode="replace")

@transform(
    images=Input("Project_A.scans"),
    thumbnails=Output("Project_A.scans_processed"),
)
def process_files(images, thumbnails):
    src, dst = images.filesystem(), thumbnails.filesystem()
    for entry in src.ls():
        data = src.read(entry["filename"])          # raw bytes (PDF, image, …)
        with dst.open(f"copy/{entry['filename']}", "wb") as f:
            f.write(data)
```

### Connections

A **connection** is a datasource a project declares once (an SMB share, a
bucket, a SharePoint library). A `file` sync copies what it holds into a
dataset; a transform that declares the connection as a `Connection(...)` input
reads it **itself** — walks the directory, picks the files it wants, lays its
output out as it likes. `.filesystem()` is read-only and goes through the
catalog as the build's own identity, so the connection's credentials never
reach the code:

```python
import shutil
from gwenlake.transforms import transform, Connection, Output

@transform(
    share=Connection("Ops.drop-folder"),          # "<project>.<connection slug>"
    out=Output("Ops.collected"),
)
def collect(share, out):
    fs_in, fs_out = share.filesystem(), out.filesystem()
    for f in fs_in.ls(glob="**/*.pdf"):           # f["path"] = "2024/q3/report.pdf"
        with fs_in.open(f["path"], "rb") as src, fs_out.open(f["path"], "wb") as dst:
            shutil.copyfileobj(src, dst)
```

`ls(path=, glob=)` lists recursively (paths relative to the connection's root;
`*` stays within a directory, `**` descends — the same rule as a sync's
`path_glob`), `read(path)` / `open(path, "rb")` fetch one file. The dataset
`FileSystem.ls` takes the same `glob=` so an output can be walked the same way.
The catalog scanner reads `Connection(...)` like `Input(...)`, so the lineage
shows the connection feeding the output. `client.connections` exposes the
same calls directly (`list`, `get`, `list_files`, `iter_files`, `download`).

### Incremental transforms

A transform that must not redo what it has already done keeps its memory in
one of its **own Outputs** — a log of the files it has processed — and reads
it back on the next run. An Output can never be an Input of the same
transform (that is a cycle in the lineage), so `@incremental` — stacked
above `@transform` / `@transform_df` — gives the Output a `"previous"`
reading mode and makes writes **add** to it:

```python
import pandas as pd
from gwenlake.transforms import incremental, transform, Connection, Output

@incremental(semantic_version=1)
@transform(
    share=Connection("Ops.drop-folder"),
    pages=Output("Ops.pages"),
    log=Output("Ops.processed"),
)
def ingest(share, pages, log):
    done = set(log.dataframe("previous", schema=["path"])["path"])   # empty on the first run
    new = [f for f in share.filesystem().ls(glob="**/*.pdf") if f["path"] not in done]
    if not new:
        return
    pages.write_dataframe(parse(new))                                  # appended
    log.write_dataframe(pd.DataFrame({"path": [f["path"] for f in new]}))   # last: a failure re-processes, never forgets
```

`dataframe("previous", schema)` is the output as the last successful run left
it (read it **before** the run's first write; an empty frame of `schema` while
there is none), `dataframe("current")` re-reads it, `filesystem("previous")`
is the same for files. Writes default to `modify` (`set_mode("replace")` or
`mode="replace"` snapshots instead). Bump `semantic_version` to start over on
the next build. An **Iceberg** input also answers `dataframe("added")` inside a build — the
rows appended since the last successful run, read from the table's own
snapshot history up to the point pinned before the run — and
`dataframe("previous")`, the table as the last run saw it. A files dataset or
a connection keeps no history: those are always read whole, and `"added"` is
refused rather than quietly answered with everything — the log Output is what
remembers. A table rewritten in between (snapshot, delete, upsert) has no
delta either; the catalog says so, and the run reads it whole or bumps
`semantic_version`.

### Models

A **model** is a catalog resource whose artifacts live in the git repository the
code lives in (`/models` in the catalog). `train` produces one, and `Model(...)`
binds one a transform loads — conventionally as `model=`:

```python
import joblib
from gwenlake.transforms import train, transform_df, Input, Model, Output

@train(
    training_set=Input("Project_A.churn_training"),
    output=Output("Project_A.churn"),          # an Output of @train is a MODEL
)
def fit(training_set, output):
    clf = fit_classifier(training_set)         # training_set is a DataFrame
    joblib.dump(clf, output.file("model.pkl")) # write under the model's directory
    return {"auc": 0.91}                       # returned dict -> the model's metrics

@transform_df(
    customers=Input("Project_A.customers"),
    model=Model("Project_A.churn"),            # a model this transform loads
    output=Output("Project_A.churn_scores"),
)
def predict(customers, model):
    clf = joblib.load(model.file("model.pkl"))
    return customers.assign(churn=clf.predict(customers))
```

Models are a catalog resource served by api-catalog. `model.path` never needs
an API call during a build.

`output.path` (and `model.path`) is the model's directory **in the checkout**:
during a build the engine sets it, commits whatever the training run wrote
there, and pins that commit as the model's version. `model.parameters`,
`model.version` and `model.update(metrics=..., version=...)` cover the model
card. Lineage follows: `datasets -> train -> model -> transform -> dataset`.

**Large datasets** — page through with `LIMIT/OFFSET` instead of loading
everything at once. `iter_dataframes()` yields `pandas.DataFrame` chunks and
`write_dataframes()` streams them back out as `part-00000.parquet`, …:

```python
@transform(
    big_dataset=Input("Project_A.events"),
    result=Output("Project_A.events_clean"),
)
def transform_in_chunks(big_dataset, result):
    chunks = (
        chunk[chunk["valid"]]
        for chunk in big_dataset.iter_dataframes(chunk_size=50_000, order_by="id")
    )
    result.write_dataframes(chunks, mode="replace")
```

Pass `order_by=` for a deterministic page split. The transforms layer is
synchronous.

## Async

Every resource is also available on `AsyncGwenlake`:

```python
import asyncio
from gwenlake import AsyncGwenlake

async def main():
    client = AsyncGwenlake()
    print(await client.projects.list())

asyncio.run(main())
```

See [`examples/`](examples/) for runnable scripts.
