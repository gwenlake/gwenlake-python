import json
import httpx
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, Iterator, AsyncIterator, Union, IO, Tuple, Mapping, Sequence, TypeVar
from urllib.parse import quote

from gwenlake.version import __version__
from gwenlake.constants import ORGANIZATION_HEADER, PROJECT_HEADER, DEFAULT_BASE_URL, DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT, DEFAULT_CONNECTION_LIMITS, GWENLAKE_TENANT_URL, KNOWN_ENDPOINTS, TENANT_NAME
from gwenlake.credentials import Credentials


# duplicate of the above but without our custom file support
HttpxFileContent = Union[IO[bytes], bytes]
HttpxFileTypes = Union[
    # file (or bytes)
    HttpxFileContent,
    # (filename, file (or bytes))
    Tuple[Optional[str], HttpxFileContent],
    # (filename, file (or bytes), content_type)
    Tuple[Optional[str], HttpxFileContent, Optional[str]],
    # (filename, file (or bytes), content_type, headers)
    Tuple[Optional[str], HttpxFileContent, Optional[str], Mapping[str, str]],
]
HttpxRequestFiles = Union[Mapping[str, HttpxFileTypes], Sequence[Tuple[str, HttpxFileTypes]]]


@dataclass
class RequestOptions:
    """One request to the API, as a resource describes it to the transport."""

    method: str
    url: str
    path_params: Optional[Dict[str, Any]] = field(default_factory=dict)
    params: Optional[Dict[str, Any]] = field(default_factory=dict)
    headers: Optional[Dict[str, Any]] = field(default_factory=dict)
    max_retries: Optional[int] = None
    timeout: Optional[float] = None
    json_data: Optional[Any] = None
    files: Optional[HttpxRequestFiles] = None
    follow_redirects: Optional[bool] = None


_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.RemoteProtocolError,  # server closed cleanly (FIN) before responding
    httpx.ReadError,            # connection reset (RST) while awaiting the response
    httpx.ConnectError,
    httpx.ConnectTimeout,
)


_HttpxClientT = TypeVar("_HttpxClientT", bound=Union[httpx.Client, httpx.AsyncClient])

class BaseApiClient:

    _client: _HttpxClientT

    def __init__(
        self,
        *,
        base_url: str,
        credentials: Optional[Credentials] = None,
        user_token: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self._project = project
        self._base_url = base_url
        self._credentials = credentials
        self._user_token = user_token
        self._organization = organization
        self._max_retries = max_retries
        self._timeout = timeout

    def _create_url(self, request_info: RequestOptions) -> str:
        url = request_info.url
        path_params = request_info.path_params or {}

        for k, v in path_params.items():
            url = url.replace(f"{{{k}}}", quote(str(v), safe=""))

        return url

    def _create_headers(self, request_info: RequestOptions) -> Dict[str, Any]:
        headers = {"User-Agent": f"gwenlake/{__version__}"}
        if self._user_token:
            headers["x-user"] = self._user_token
        elif self._credentials is not None:
            headers["Authorization"] = "Bearer " + self._credentials.get_token().access_token
        if self._organization:
            headers[ORGANIZATION_HEADER] = self._organization
        if self._project:
            headers[PROJECT_HEADER] = self._project

        if request_info.headers:
            for key, value in request_info.headers.items():
                if value is None:
                    continue
                if isinstance(value, datetime):
                    headers[key] = value.astimezone(timezone.utc).isoformat()
                elif isinstance(value, (bytes, str)):
                    headers[key] = value
                else:
                    headers[key] = json.dumps(value)
        
        return headers

    def _build_request(self, request_info: RequestOptions) -> httpx.Request:
        return self._client.build_request(
            method=request_info.method,
            url=self._create_url(request_info),
            headers=self._create_headers(request_info),
            params=request_info.params,
            json=request_info.json_data,
            files=request_info.files,
            timeout=request_info.timeout or self._timeout,
        )

class ApiClient(BaseApiClient):

    _client: httpx.Client

    def __init__(
        self,
        *,
        base_url: str,
        credentials: Optional[Credentials] = None,
        user_token: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        super().__init__(
            base_url=base_url,
            credentials=credentials,
            user_token=user_token,
            organization=organization,
            project=project,
            max_retries=max_retries,
            timeout=timeout
        )
        transport = httpx.HTTPTransport(retries=self._max_retries)
        self._client = httpx.Client(
            base_url=base_url,
            transport=transport, 
            timeout=self._timeout,
            follow_redirects=True,
            limits=DEFAULT_CONNECTION_LIMITS,
        )

    def send(self, request_info: RequestOptions) -> Any:
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return self._client.send(request=request, stream=False)
            except _RETRYABLE_TRANSPORT_ERRORS:
                if attempt == attempts - 1:
                    raise

    def send_stream(self, request_info: RequestOptions) -> httpx.Response:
        """`send`, with the body left on the wire: the response is returned as
        soon as its headers are in, the caller reads it (`iter_bytes`, …) and
        must `close()` it. Transport errors are retried as `send` retries them,
        and only until the response arrives: a body that breaks off part-way is
        the caller's to resume, since only it knows how much it already has."""
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return self._client.send(request=request, stream=True)
            except _RETRYABLE_TRANSPORT_ERRORS:
                if attempt == attempts - 1:
                    raise

    def stream(self, request_info: RequestOptions) -> Iterator[str]:
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            yielded_any = False
            try:
                with self._client.send(request=request, stream=True) as response:
                    for line in response.iter_lines():
                        yielded_any = True
                        yield line
                return
            except _RETRYABLE_TRANSPORT_ERRORS:
                if yielded_any or attempt == attempts - 1:
                    raise

class AsyncApiClient(BaseApiClient):

    _client: httpx.AsyncClient

    def __init__(
        self,
        *,
        base_url: str,
        credentials: Optional[Credentials] = None,
        user_token: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        super().__init__(
            base_url=base_url,
            credentials=credentials,
            user_token=user_token,
            organization=organization,
            project=project,
            max_retries=max_retries,
            timeout=timeout
        )
        transport = httpx.AsyncHTTPTransport(retries=self._max_retries)
        self._client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=self._timeout,
            follow_redirects=True,
            limits=DEFAULT_CONNECTION_LIMITS,
        )

    async def send(self, request_info: RequestOptions) -> Any:
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return await self._client.send(request=request, stream=False)
            except _RETRYABLE_TRANSPORT_ERRORS:
                if attempt == attempts - 1:
                    raise

    async def send_stream(self, request_info: RequestOptions) -> httpx.Response:
        """`send`, with the body left on the wire — see `ApiClient.send_stream`.
        The caller must `aclose()` the response."""
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                return await self._client.send(request=request, stream=True)
            except _RETRYABLE_TRANSPORT_ERRORS:
                if attempt == attempts - 1:
                    raise

    async def stream(self, request_info: RequestOptions) -> AsyncIterator[str]:
        request = self._build_request(request_info)
        attempts = self._max_retries + 1 if request.method in _IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            yielded_any = False
            try:
                async with self._client.send(request=request, stream=True) as response:
                    async for line in response.iter_lines():
                        yielded_any = True
                        yield line
                return
            except _RETRYABLE_TRANSPORT_ERRORS:
                if yielded_any or attempt == attempts - 1:
                    raise


# ---------------------------------------------------------------------------
# High-level unified client
# ---------------------------------------------------------------------------

import os

from gwenlake.exceptions import GwenlakeException
from gwenlake.models import Models, AsyncModels
from gwenlake.chat import Chat, AsyncChat
from gwenlake.embeddings import Embeddings, AsyncEmbeddings
from gwenlake.datasets import Datasets, AsyncDatasets
from gwenlake.files import Files, AsyncFiles
from gwenlake.projects import Projects, AsyncProjects
from gwenlake.statements import Statements, AsyncStatements
from gwenlake.connections import Connections, AsyncConnections
from gwenlake.agents import Agents, AsyncAgents
from gwenlake.api_keys import ApiKeys, AsyncApiKeys
from gwenlake.applications import Applications, AsyncApplications
from gwenlake.builds import AsyncBuilds, Builds
from gwenlake.catalog_transforms import AsyncTransforms, Transforms
from gwenlake.filesystem import AsyncFilesystem, Filesystem
from gwenlake.flows import AsyncFlows, Flows
from gwenlake.lineage import AsyncLineage, Lineage
from gwenlake.mediasets import AsyncMediasets, Mediasets
from gwenlake.mlmodels import AsyncMLModels, MLModels
from gwenlake.ontologies import AsyncOntologies, Ontologies
from gwenlake.organizations import AsyncOrganizations, Organizations
from gwenlake.queries import AsyncQueries, Queries
from gwenlake.repositories import AsyncRepositories, Repositories
from gwenlake.schedules import AsyncSchedules, Schedules
from gwenlake.skills import AsyncSkills, Skills
from gwenlake.syncs import AsyncSyncs, Syncs
from gwenlake.tools import AsyncTools, Tools
from gwenlake.users import AsyncUsers, Users


# Single gateway: every resource (inference + catalog) is served under /v1, so
# the base URL carries the version and resource paths are version-agnostic
# (/models, /datasets, /filesystem/..., /sql/...).


def _resolve_credentials(
    api_key: Optional[str] = None,
    credentials: Optional[Credentials] = None,
    profile: Optional[str] = None,
) -> Credentials:
    """Resolve credentials from (in order): an explicit Credentials object, an
    api_key (or token), a named profile, the GWENLAKE_API_KEY env var, then the
    'default' profile in ~/.gwenlake/credentials."""
    if credentials is not None:
        return credentials
    if api_key is not None:
        return Credentials(token=api_key)
    if profile is not None:
        creds = Credentials.from_profile(profile)
        if creds is None or not creds.is_configured:
            raise GwenlakeException(
                f"No usable credentials for profile '{profile}' in ~/.gwenlake/credentials"
            )
        return creds

    env_key = os.environ.get("GWENLAKE_API_KEY")
    if env_key:
        return Credentials(token=env_key)

    creds = Credentials.from_profile("default")
    if creds is not None and creds.is_configured:
        return creds

    raise GwenlakeException(
        "No credentials provided. Pass api_key=..., credentials=... or profile=..., "
        "set the GWENLAKE_API_KEY environment variable, or configure ~/.gwenlake/credentials."
    )


#: Where a Gwenlake deployment serves its API, relative to a host: an Atlas
#: application host (`atlas.gwenlake.com`, `<tenant>.gwenlakeatlas.com`) under
#: `/api/v1`, a gateway in front of the API under `/v1`.
API_PREFIXES = ("/v1", "/api/v1")


def normalise_base_url(url: str) -> str:
    """An endpoint as the transport wants it. A short name of
    `KNOWN_ENDPOINTS` (`atlas`) is its URL and any other bare name is a tenant:
    `acme` -> `https://acme.gwenlakeatlas.com/api/v1`. Otherwise a scheme (https
    by default), no trailing slash, and the version prefix completed when it
    is missing: a bare host gets `/v1`, a host with `/api` gets `/api/v1`. Any
    other path is kept as given. `atlas.acme.example` -> `https://atlas.acme.example/v1`,
    `https://atlas.gwenlake.com/api` -> `https://atlas.gwenlake.com/api/v1`.
    A URL ending with a bare `/` keeps the API at the root of its host, as a
    catalog-service run locally without a gateway serves it:
    `http://localhost:8000/` stays `http://localhost:8000/`.
    Whether a tenant's host serves the API under `/v1` or `/api/v1` is the
    deployment's choice: `gwenlake config set-profile` probes both."""
    url = url.strip()
    at_root = url.endswith("/") and "/" not in url.partition("://")[2].rstrip("/")
    url = url.rstrip("/")
    if url.lower() in KNOWN_ENDPOINTS:
        return KNOWN_ENDPOINTS[url.lower()]
    if TENANT_NAME.fullmatch(url) and url.lower() != "localhost":
        return GWENLAKE_TENANT_URL.format(tenant=url.lower())
    if "://" not in url:
        url = "https://" + url
    scheme, _, rest = url.partition("://")
    host, _, path = rest.partition("/")
    if not path:
        return f"{scheme}://{host}/" if at_root else f"{scheme}://{host}/v1"
    if path == "api":
        return f"{scheme}://{host}/api/v1"
    return url


def candidate_base_urls(url: str) -> list:
    """The endpoints a host may serve the API at, the given form first."""
    first = normalise_base_url(url)
    scheme, _, rest = first.partition("://")
    host = rest.partition("/")[0]
    others = [f"{scheme}://{host}{prefix}" for prefix in API_PREFIXES]
    return [first] + [u for u in others if u != first]


def _resolve_base_url(base_url: Optional[str] = None, credentials: Optional[Credentials] = None) -> str:
    """The API endpoint, in order: the explicit `base_url`, `GWENLAKE_BASE_URL`,
    the endpoint of the credentials profile (`base_url`, or the tenant its
    `host` / `hostname` names), the default (`atlas.gwenlake.com/api/v1`). A
    tenant is reached by naming it, or its URL, in one of these."""
    chosen = (base_url or os.environ.get("GWENLAKE_BASE_URL")
              or (getattr(credentials, "base_url", None) if credentials is not None else None)
              or DEFAULT_BASE_URL)
    return normalise_base_url(chosen)


def _resolve_organization(organization: Optional[str] = None, credentials: Optional[Credentials] = None) -> Optional[str]:
    """The organization the client names with every request
    (`X-Gwenlake-Organization`): the explicit `organization`, else
    `GWENLAKE_ORGANIZATION`, else the one the profile says its session is for.
    `None` — or an explicit empty string, which sets the others aside — names
    none. The header only narrows, and never moves a session: one that is
    bound to another organization refuses the request, which is how a profile
    saying one thing and its session another is caught."""
    if organization is not None:
        return organization.strip() or None
    chosen = (os.environ.get("GWENLAKE_ORGANIZATION")
              or (getattr(credentials, "organization", None) if credentials is not None else None))
    return (chosen or "").strip() or None


def _resolve_project(project: Optional[str] = None, credentials: Optional[Credentials] = None) -> Optional[str]:
    """The project the client names with every request, resolved like the
    organization: the explicit `project`, else `GWENLAKE_PROJECT`, else the
    one the profile says its session is for."""
    if project is not None:
        return project.strip() or None
    chosen = (os.environ.get("GWENLAKE_PROJECT")
              or (getattr(credentials, "project", None) if credentials is not None else None))
    return (chosen or "").strip() or None


def _resolve_user_token(user_token: Optional[str] = None) -> Optional[str]:
    """A pre-validated `x-user` identity for internal, in-cluster callers.

    When set (constructor arg or `GWENLAKE_USER_TOKEN`), the client talks to the
    service directly as this identity — no api_key/credentials required. The
    catalog build runner injects it so transform code can call the API as the
    user who triggered the build without minting a real API key.
    """
    return user_token or os.environ.get("GWENLAKE_USER_TOKEN")


class Gwenlake:
    """Unified Gwenlake client exposing every API resource through a single
    authenticated transport: the inference APIs (models, chat, embeddings) and
    the Gwenlake Atlas catalog (projects, datasets, files, SQL, transforms,
    builds, schedules, lineage, repositories, models, agents...).

    `resolve(ref)` turns a ``"<project>.<dataset>"`` reference into a dataset id.

    `organization` (a slug; else ``GWENLAKE_ORGANIZATION``) confines the client
    to one organization of its user, and `project` (a slug of that
    organization; else ``GWENLAKE_PROJECT``) to one project of it."""

    def resolve(self, ref: str) -> str:
        """The dataset id behind ``"<project slug>.<dataset slug>"`` (ids pass through)."""
        return self.datasets.resolve(ref)

    models: Models
    chat: Chat
    embeddings: Embeddings
    datasets: Datasets
    files: Files
    projects: Projects
    statements: Statements
    connections: Connections
    schedules: Schedules
    transforms: Transforms
    builds: Builds
    lineage: Lineage
    repositories: Repositories
    queries: Queries
    ml_models: MLModels
    mediasets: Mediasets
    flows: Flows
    syncs: Syncs
    organizations: Organizations
    users: Users
    api_keys: ApiKeys
    filesystem: Filesystem
    agents: Agents
    ontologies: Ontologies
    skills: Skills
    tools: Tools
    applications: Applications

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        credentials: Optional[Credentials] = None,
        profile: Optional[str] = None,
        user_token: Optional[str] = None,
        base_url: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        timeout: Optional[float] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        # Internal x-user mode (in-cluster) bypasses api-key/OAuth resolution.
        self._user_token = _resolve_user_token(user_token)
        self._credentials = (
            None if self._user_token
            else _resolve_credentials(api_key=api_key, credentials=credentials, profile=profile)
        )
        self._base_url = _resolve_base_url(base_url, self._credentials)
        self._organization = _resolve_organization(organization, self._credentials)
        self._project = _resolve_project(project, self._credentials)
        self._client = ApiClient(
            base_url=self._base_url,
            credentials=self._credentials,
            user_token=self._user_token,
            organization=self._organization,
            project=self._project,
            max_retries=max_retries,
            timeout=timeout,
        )

        self.models = Models(self._client)
        self.chat = Chat(self._client)
        self.embeddings = Embeddings(self._client)
        self.datasets = Datasets(self._client)
        self.files = Files(self._client)
        self.projects = Projects(self._client)
        self.statements = Statements(self._client)
        self.connections = Connections(self._client)
        self.schedules = Schedules(self._client)
        self.transforms = Transforms(self._client)
        self.builds = Builds(self._client)
        self.lineage = Lineage(self._client)
        self.repositories = Repositories(self._client)
        self.queries = Queries(self._client)
        self.ml_models = MLModels(self._client)
        self.mediasets = Mediasets(self._client)
        self.flows = Flows(self._client)
        self.syncs = Syncs(self._client)
        self.organizations = Organizations(self._client)
        self.users = Users(self._client)
        self.api_keys = ApiKeys(self._client)
        self.filesystem = Filesystem(self._client)
        self.agents = Agents(self._client)
        self.ontologies = Ontologies(self._client)
        self.skills = Skills(self._client)
        self.tools = Tools(self._client)
        self.applications = Applications(self._client)


class AsyncGwenlake:
    """Asynchronous counterpart of :class:`Gwenlake`."""

    models: AsyncModels
    chat: AsyncChat
    embeddings: AsyncEmbeddings
    datasets: AsyncDatasets
    files: AsyncFiles
    projects: AsyncProjects
    statements: AsyncStatements
    connections: AsyncConnections

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        credentials: Optional[Credentials] = None,
        profile: Optional[str] = None,
        user_token: Optional[str] = None,
        base_url: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        timeout: Optional[float] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        # Internal x-user mode (in-cluster) bypasses api-key/OAuth resolution.
        self._user_token = _resolve_user_token(user_token)
        self._credentials = (
            None if self._user_token
            else _resolve_credentials(api_key=api_key, credentials=credentials, profile=profile)
        )
        self._base_url = _resolve_base_url(base_url, self._credentials)
        self._organization = _resolve_organization(organization, self._credentials)
        self._project = _resolve_project(project, self._credentials)
        self._client = AsyncApiClient(
            base_url=self._base_url,
            credentials=self._credentials,
            user_token=self._user_token,
            organization=self._organization,
            project=self._project,
            max_retries=max_retries,
            timeout=timeout,
        )

        self.models = AsyncModels(self._client)
        self.chat = AsyncChat(self._client)
        self.embeddings = AsyncEmbeddings(self._client)
        self.datasets = AsyncDatasets(self._client)
        self.files = AsyncFiles(self._client)
        self.projects = AsyncProjects(self._client)
        self.statements = AsyncStatements(self._client)
        self.connections = AsyncConnections(self._client)
        self.schedules = AsyncSchedules(self._client)
        self.transforms = AsyncTransforms(self._client)
        self.builds = AsyncBuilds(self._client)
        self.lineage = AsyncLineage(self._client)
        self.repositories = AsyncRepositories(self._client)
        self.queries = AsyncQueries(self._client)
        self.ml_models = AsyncMLModels(self._client)
        self.mediasets = AsyncMediasets(self._client)
        self.flows = AsyncFlows(self._client)
        self.syncs = AsyncSyncs(self._client)
        self.organizations = AsyncOrganizations(self._client)
        self.users = AsyncUsers(self._client)
        self.api_keys = AsyncApiKeys(self._client)
        self.filesystem = AsyncFilesystem(self._client)
        self.agents = AsyncAgents(self._client)
        self.ontologies = AsyncOntologies(self._client)
        self.skills = AsyncSkills(self._client)
        self.tools = AsyncTools(self._client)
        self.applications = AsyncApplications(self._client)
