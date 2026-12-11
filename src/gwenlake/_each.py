import importlib.metadata
import inspect
import io
import json
import math
import os
import re
import sys
import time
import traceback
from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import PurePath
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import UUID

import httpx

from gwenlake.exceptions import GwenlakeException
from gwenlake.transforms import (
    TransformConnection,
    TransformInput,
    TransformModel,
    _output_id,
    _quote_ident,
    _read_dataframe,
    _require_pandas,
    _require_pyarrow,
    _require_pyarrow_parquet,
    _run_arrow,
    _select_clause,
    _sql_table,
    _step,
)

BATCH_KEYS = 100
BATCH_SECONDS = 300.0
BATCH_ROWS = 1_000_000
BREAKER = 10
ERROR_LENGTH = 4000
LABEL_LENGTH = 200
PUBLISH_ATTEMPTS = 3
MAX_PACKAGES = 5000
JOURNAL_PARAMETER = "journal"
COLUMN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
RESERVED_COLUMNS = frozenset({
    "status", "revision", "attempts", "error", "fingerprint", "upstream", "semantic_version", "key_columns",
    "build_id", "created_by", "transform_id", "function", "git_sha", "git_ref", "branch", "started_at", "ended_at",
    "published_at", "ordinal", "outputs", "rows", "heads", "packages", "done",
})
SCALARS = (str, bytes, bool, int, float, Decimal, date, datetime)
VARIADIC = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
RETRIED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError)


def key_columns(value: Any) -> List[str]:
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, (list, tuple)) or not names:
        raise TypeError(
            "@incremental(each=...) needs key=, the column(s) that identify an item: "
            'key="session" or key=["session", "camera"]'
        )
    seen: List[str] = []
    for name in names:
        if not isinstance(name, str) or not COLUMN_NAME.match(name):
            raise TypeError(f"Invalid key column {name!r}: letters, digits and '_' only, not starting with a digit")
        if name in RESERVED_COLUMNS:
            raise TypeError(
                f"The key column {name!r} has the name of a journal column: rename it. "
                f"Reserved: {', '.join(sorted(RESERVED_COLUMNS))}"
            )
        if name in seen:
            raise TypeError(f"The key column {name!r} is named twice")
        seen.append(name)
    return seen


def each_settings(each: Any, key: Any, max_attempts: Any, semantic_version: int) -> Dict[str, Any]:
    if not callable(each):
        raise TypeError(f"each= takes the function that lists the items, got {type(each).__name__}")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise TypeError(f"max_attempts is a positive integer, got {max_attempts!r}")
    if semantic_version < 1:
        raise TypeError(f"semantic_version is a positive integer, got {semantic_version!r}")
    return {"each": each, "key": key_columns(key), "max_attempts": max_attempts}


def _item_parameter(signature: inspect.Signature, bound: set) -> Optional[str]:
    free = [
        name for name, parameter in signature.parameters.items()
        if name not in bound and name != JOURNAL_PARAMETER and parameter.kind not in VARIADIC
        and parameter.default is inspect.Parameter.empty
    ]
    if len(free) > 1:
        raise TypeError(
            f"The body takes one item, and {', '.join(free)} name no Input, Model or Connection: "
            "keep one parameter for the item"
        )
    return free[0] if free else None


def check_each(wrapped: Callable, settings: Dict[str, Any]) -> None:
    if getattr(wrapped, "kind", None) != "transform_df":
        raise TypeError(
            "@incremental(each=...) goes above @transform_df: the body computes one item and returns its rows"
        )
    name = getattr(wrapped, "__name__", repr(wrapped))
    signature = inspect.signature(wrapped)
    named = [parameter for parameter in signature.parameters if parameter in wrapped.outputs]
    if named:
        raise TypeError(
            f"{name} takes {', '.join(named)}: with each=, the body returns the rows of its Outputs "
            "(a DataFrame, or a dict keyed by their names) and the platform writes them"
        )
    _item_parameter(signature, set(wrapped.inputs) | set(wrapped.outputs) | set(wrapped.models) | set(wrapped.connections))
    each = settings["each"]
    try:
        parameters = inspect.signature(each).parameters
    except (TypeError, ValueError):
        return
    bound = set(wrapped.inputs) | set(wrapped.models) | set(wrapped.connections)
    unknown = [
        parameter for parameter, spec in parameters.items()
        if parameter not in bound and spec.kind not in VARIADIC and spec.default is inspect.Parameter.empty
    ]
    if unknown:
        raise TypeError(
            f"each={getattr(each, '__name__', each)!r} takes {', '.join(unknown)}, "
            f"which name no Input, Model or Connection of {name}"
        )


def _arrow_types() -> Dict[str, Any]:
    pa = _require_pyarrow()
    return {
        "string": pa.string(),
        "long": pa.int64(),
        "double": pa.float64(),
        "boolean": pa.bool_(),
        "date": pa.date32(),
        "timestamp": pa.timestamp("us"),
        "timestamptz": pa.timestamp("us", tz="UTC"),
    }


def _type_name(data_type: Any) -> str:
    pa = _require_pyarrow()
    if pa.types.is_timestamp(data_type):
        return "timestamptz" if data_type.tz else "timestamp"
    if pa.types.is_integer(data_type):
        return "long"
    if pa.types.is_floating(data_type):
        return "double"
    if pa.types.is_boolean(data_type):
        return "boolean"
    if pa.types.is_date(data_type):
        return "date"
    return "string"


def _plain(value: Any) -> Any:
    item = getattr(value, "item", None)
    if item is not None and type(value).__module__ == "numpy":
        return item()
    if isinstance(value, SCALARS) or value is None:
        return value
    return str(value)


def _mapping_like(item: Any) -> bool:
    return isinstance(item, Mapping) or (
        hasattr(item, "keys") and hasattr(item, "__getitem__") and not isinstance(item, (str, bytes))
    )


def _key_values(item: Any, key: List[str], position: int) -> List[Any]:
    if _mapping_like(item):
        missing = [name for name in key if name not in item]
        if missing:
            raise GwenlakeException(f"Item #{position} has no {', '.join(missing)}: each item carries the key {key}")
        values = [item[name] for name in key]
    elif not isinstance(item, SCALARS) and not isinstance(item, tuple) and all(hasattr(item, name) for name in key):
        values = [getattr(item, name) for name in key]
    elif isinstance(item, tuple) and all(hasattr(item, name) for name in key):
        values = [getattr(item, name) for name in key]
    elif isinstance(item, tuple):
        if len(item) != len(key):
            raise GwenlakeException(
                f"Item #{position} is a tuple of {len(item)} values, and the key has {len(key)} columns ({key})"
            )
        values = list(item)
    elif len(key) == 1:
        values = [item]
    else:
        raise GwenlakeException(
            f"Item #{position} ({type(item).__name__}) gives no value for the key {key}: "
            "list mappings, objects with these attributes, or tuples in the key's order"
        )
    values = [_plain(value) for value in values]
    for name, value in zip(key, values):
        if value is None or (isinstance(value, float) and math.isnan(value)):
            raise GwenlakeException(f"Item #{position} has no value for the key column '{name}'")
    return values


def _fingerprint(item: Any) -> Optional[str]:
    if _mapping_like(item):
        value = item.get("fingerprint") if hasattr(item, "get") else None
    elif not isinstance(item, SCALARS):
        value = getattr(item, "fingerprint", None)
    else:
        value = None
    value = _plain(value)
    return None if value is None else str(value)[:500]


def _infer_types(values: List[List[Any]], key: List[str]) -> Dict[str, str]:
    pa = _require_pyarrow()
    types: Dict[str, str] = {}
    for index, name in enumerate(key):
        try:
            column = pa.array([row[index] for row in values])
        except (pa.ArrowInvalid, pa.ArrowTypeError) as e:
            raise GwenlakeException(f"The key column '{name}' mixes types across items: {e}") from e
        types[name] = _type_name(column.type)
    return types


def _canonical(values: List[List[Any]], key: List[str], types: Dict[str, str]) -> List[Tuple]:
    pa = _require_pyarrow()
    targets = _arrow_types()
    columns = []
    for index, name in enumerate(key):
        target = targets.get(types.get(name) or "string", targets["string"])
        try:
            column = pa.array([row[index] for row in values])
            columns.append((column if column.type == target else column.cast(target)).to_pylist())
        except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError) as e:
            raise GwenlakeException(f"The key column '{name}' does not read as {types.get(name)}: {e}") from e
    return list(zip(*columns)) if columns else []


def _json_value(value: Any) -> Any:
    if type(value).__module__ == "numpy" and hasattr(value, "tolist"):
        value = value.tolist()
    if type(value).__name__ in ("NAType", "NaTType"):
        return None
    if isinstance(value, (UUID, PurePath)):
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if math.isnan(value) else value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_value(member) for member in value]
    if isinstance(value, dict):
        return {str(name): _json_value(member) for name, member in value.items()}
    raise TypeError(f"{type(value).__name__} is not a value a journal column can hold")


def _key_json(canonical: Tuple, key: List[str]) -> Dict[str, Any]:
    return {name: _json_value(value) for name, value in zip(key, canonical)}


def _label(canonical: Tuple, key: List[str]) -> str:
    text = ", ".join(f"{name}={value}" for name, value in zip(key, canonical))
    text = " ".join(text.split())
    return text if len(text) <= LABEL_LENGTH else text[: LABEL_LENGTH - 1] + "…"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error_text(error: BaseException) -> str:
    summary = f"{type(error).__name__}: {error}"[: ERROR_LENGTH // 4]
    trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    if len(summary) + 1 + len(trace) <= ERROR_LENGTH:
        return f"{summary}\n{trace}"
    return summary + "\n…\n" + trace[-(ERROR_LENGTH - len(summary) - 3):]


def _packages() -> Dict[str, str]:
    found: Dict[str, str] = {}
    for distribution in importlib.metadata.distributions():
        name = distribution.metadata["Name"] if distribution.metadata else None
        if not name:
            continue
        found[re.sub(r"[-_.]+", "-", name).lower()] = str(distribution.version)
    found["python"] = sys.version.split()[0]
    return dict(sorted(found.items())[:MAX_PACKAGES])


class Journal:
    def __init__(self, key: Dict[str, Any], key_columns: List[str], previous: Optional[Dict[str, Any]]):
        self.key = key
        self.previous = previous
        self._key_columns = key_columns
        self._columns: Dict[str, Any] = {}

    def __setitem__(self, name: str, value: Any) -> None:
        if not isinstance(name, str) or not COLUMN_NAME.match(name):
            raise ValueError(f"Invalid journal column {name!r}: letters, digits and '_' only, not starting with a digit")
        if name in RESERVED_COLUMNS or name in self._key_columns:
            raise ValueError(
                f"'{name}' is a column the journal keeps itself or a key column: pick another name. "
                f"Reserved: {', '.join(sorted(RESERVED_COLUMNS | set(self._key_columns)))}"
            )
        self._columns[name] = _json_value(value)

    def __getitem__(self, name: str) -> Any:
        return self._columns[name]

    def __contains__(self, name: object) -> bool:
        return name in self._columns

    def set(self, **columns: Any) -> None:
        for name, value in columns.items():
            self[name] = value

    def update(self, columns: Optional[Mapping] = None, **more: Any) -> None:
        for name, value in {**dict(columns or {}), **more}.items():
            self[name] = value

    def get(self, name: str, default: Any = None) -> Any:
        return self._columns.get(name, default)

    @property
    def columns(self) -> Dict[str, Any]:
        return dict(self._columns)


def _sql_literal(value: Any, sample: Any) -> str:
    kind = sample if sample is not None else value
    if isinstance(kind, bool):
        truth = value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "t", "yes")
        return "TRUE" if truth else "FALSE"
    if isinstance(kind, int):
        return str(int(value))
    if isinstance(kind, float):
        return repr(float(value))
    if isinstance(kind, datetime):
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if kind.tzinfo is not None:
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return f"TIMESTAMPTZ '{moment.astimezone(timezone.utc).isoformat(sep=' ')}'"
        if moment.tzinfo is not None:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        return f"TIMESTAMP '{moment.isoformat(sep=' ')}'"
    if isinstance(kind, date):
        if isinstance(value, datetime):
            day = value.date()
        elif isinstance(value, date):
            day = value
        else:
            day = date.fromisoformat(str(value)[:10])
        return f"DATE '{day.isoformat()}'"
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (date, datetime)):
        text = value.isoformat()
    else:
        text = str(value)
    return "'" + text.replace("'", "''") + "'"


class _InputReader:
    def __init__(self, client: Any, spec: Any, key: List[str]):
        self.client = client
        self.spec = spec
        self.key = key
        self.table: Optional[str] = None
        self.probe: Any = None
        self.sample: Optional[Dict[str, Any]] = None
        self.shared: Optional[List[str]] = None
        self.whole: Any = None

    def _probe(self) -> None:
        pa = _require_pyarrow()
        self.table = _sql_table(self.client, self.spec.ref)
        try:
            self.probe = _run_arrow(self.client, f"SELECT * FROM '{self.table}' LIMIT 1")
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 400 and "has no table yet" in error.response.text:
                self.probe = pa.table({})
            else:
                raise
        rows = self.probe.to_pylist()
        self.sample = rows[0] if rows else None
        self.shared = [name for name in self.key if name in (self.sample or {})]

    def _empty(self) -> Any:
        names = self.probe.column_names
        wanted = [name for name in (self.spec.columns or names) if name in names]
        if not wanted and self.spec.columns:
            return _require_pandas().DataFrame(columns=list(self.spec.columns))
        return self.probe.select(wanted).slice(0, 0).to_pandas()

    def frame(self, key: Dict[str, Any]) -> Any:
        if self.shared is None:
            self._probe()
        if self.sample is None:
            return self._empty()
        if not self.shared:
            if self.whole is None:
                self.whole = _read_dataframe(self.client, self.spec.ref, **self.spec.read_options())
            return self.whole
        condition = " AND ".join(
            f"{_quote_ident(name)} = {_sql_literal(key[name], self.sample.get(name))}" for name in self.shared
        )
        statement = f"SELECT {_select_clause(self.spec.columns)} FROM '{self.table}' WHERE {condition}"
        rows = _run_arrow(self.client, statement)
        return rows.to_pandas() if rows.num_rows else self._empty()


def _items(each: Callable, client: Any, inputs: Dict[str, Any], models: Dict[str, Any],
           connections: Dict[str, Any]) -> List[Any]:
    try:
        parameters = inspect.signature(each).parameters
    except (TypeError, ValueError):
        parameters = {}
    arguments: Dict[str, Any] = {}
    for name in parameters:
        if name in inputs:
            arguments[name] = TransformInput(client, inputs[name].ref, **inputs[name].read_options())
        elif name in models:
            arguments[name] = models[name]
        elif name in connections:
            arguments[name] = connections[name]
    listed = each(**arguments)
    if listed is None:
        return []
    if hasattr(listed, "to_dict") and hasattr(listed, "columns"):
        return listed.to_dict("records")
    if hasattr(listed, "to_pylist") and hasattr(listed, "schema"):
        return listed.to_pylist()
    if isinstance(listed, (str, bytes)) or _mapping_like(listed):
        raise GwenlakeException(
            f"each={getattr(each, '__name__', each)!r} returned a {type(listed).__name__}: it returns the list of items"
        )
    return list(listed)


def _arrow_rows(frame: Any, name: str) -> Any:
    pa = _require_pyarrow()
    if frame is None:
        return None
    if isinstance(frame, pa.Table):
        return frame
    if hasattr(frame, "columns") and hasattr(frame, "to_parquet"):
        return pa.Table.from_pandas(frame, preserve_index=False)
    raise TypeError(f"Output {name}: expected a pandas.DataFrame or a pyarrow.Table, got {type(frame).__name__}")


def _frames(result: Any, outputs: Dict[str, Any], function: str) -> Dict[str, Any]:
    if result is None:
        return {}
    if isinstance(result, dict):
        unknown = sorted(set(result) - set(outputs))
        if unknown:
            raise TypeError(
                f"{function} returned keys matching no Output: {unknown} (declared: {', '.join(outputs)})"
            )
        return {name: frame for name, frame in result.items() if frame is not None}
    if len(outputs) == 1:
        return {next(iter(outputs)): result}
    raise TypeError(
        f"{function} declares {len(outputs)} Outputs, so it returns a dict keyed by their names "
        f"({', '.join(outputs)}), got {type(result).__name__}"
    )


def _with_key(table: Any, raw: List[Any], canonical: Tuple, key: List[str], types: Dict[str, str],
              output: str) -> Any:
    pa = _require_pyarrow()
    import pyarrow.compute as pc

    targets = _arrow_types()
    for name, value, expected in zip(key, raw, canonical):
        target = targets[types[name]]
        if name in table.column_names:
            column = table.column(name)
            try:
                found = pc.unique(column if column.type == target else column.cast(target)).to_pylist()
            except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError) as e:
                raise ValueError(f"Output {output}: the column '{name}' does not read as {types[name]}: {e}") from e
            if found != [expected]:
                shown = ", ".join(str(member) for member in found[:3])
                raise ValueError(
                    f"Output {output}: the rows carry {name} = {shown}, and this item's key is {name} = {expected}"
                )
        else:
            table = table.append_column(name, pa.repeat(pa.scalar(value), table.num_rows))
    return table


class _Batch:
    def __init__(self, client: Any, build_id: str):
        self.client = client
        self.build_id = build_id
        self.entries: List[Dict[str, Any]] = []
        self.rows: Dict[str, List[Any]] = {}
        self.row_count = 0
        self.started: Optional[float] = None
        self.broken = False

    def add(self, entry: Dict[str, Any], tables: Dict[str, Any]) -> None:
        if not self.entries:
            self.started = time.monotonic()
        self.entries.append(entry)
        for output, table in tables.items():
            self.rows.setdefault(output, []).append(table)
            self.row_count += table.num_rows

    def full(self) -> bool:
        if not self.entries:
            return False
        return (
            len(self.entries) >= BATCH_KEYS or self.row_count >= BATCH_ROWS
            or time.monotonic() - (self.started or 0) >= BATCH_SECONDS
        )

    def _parquet(self, output: str) -> bytes:
        pa = _require_pyarrow()
        pq = _require_pyarrow_parquet()
        try:
            table = pa.concat_tables(self.rows[output], promote_options="permissive")
        except (pa.ArrowInvalid, pa.ArrowTypeError) as e:
            raise GwenlakeException(f"The rows of this batch for {output} do not share one schema: {e}") from e
        buffer = io.BytesIO()
        pq.write_table(table, buffer)
        return buffer.getvalue()

    def flush(self, progress: Dict[str, int]) -> Optional[Dict[str, Any]]:
        if not self.entries:
            return None
        self.broken = True
        files: List[Any] = [
            ("entries", (None, json.dumps(self.entries))),
            ("progress", (None, json.dumps(progress))),
        ]
        for output in self.rows:
            files.append((output, (f"{output}.parquet", self._parquet(output), "application/vnd.apache.parquet")))
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            try:
                result = self.client.builds.journal_publish(self.build_id, files=files)
                break
            except RETRIED:
                if attempt == PUBLISH_ATTEMPTS:
                    raise
                time.sleep(2 ** attempt)
        self.entries, self.rows, self.row_count, self.started = [], {}, 0, None
        self.broken = False
        return result


def _refusal(error: httpx.HTTPStatusError) -> str:
    try:
        body = error.response.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    return f"{error.response.status_code} {detail or error.response.text or error}"


def _follows(opened: Dict[str, Any], key: List[str], types: Dict[str, str],
             function: str) -> List[Tuple[List[str], List[int], Dict[Tuple, int]]]:
    follows = []
    for group in opened.get("upstream") or []:
        datasets = [str(dataset) for dataset in group.get("datasets") or []]
        names = ", ".join(str(slug) for slug in group.get("slugs") or datasets)
        columns = [str(column) for column in group.get("key") or []]
        if not group.get("followed") or not set(columns) <= set(key):
            print(f"{function}: not following {names}: {group.get('reason') or 'its journal has another key'}",
                  flush=True)
            continue
        rows = [row for row in group.get("rows") or [] if isinstance(row, list) and len(row) == len(columns) + 1]
        try:
            values = _canonical([row[:-1] for row in rows], columns, {name: types[name] for name in columns})
        except GwenlakeException as error:
            print(f"{function}: not following {names}: {error}", flush=True)
            continue
        revisions = {value: int(row[-1]) for value, row in zip(values, rows)}
        follows.append((datasets, [key.index(column) for column in columns], revisions))
        print(
            f"{function}: follows the journal of {names} on {group.get('branch')}"
            f"{' (key ' + ', '.join(columns) + ')' if columns else ''}: {len(revisions)} key(s) published there",
            flush=True,
        )
    return follows


def _upstream(value: Tuple, follows: List[Tuple[List[str], List[int], Dict[Tuple, int]]]) -> Dict[str, int]:
    found: Dict[str, int] = {}
    for datasets, positions, revisions in follows:
        revision = revisions.get(tuple(value[position] for position in positions))
        if revision is not None:
            for dataset in datasets:
                found[dataset] = revision
    return found


def _targets(client: Any, outputs: Dict[str, Any], opened: List[str]) -> Dict[str, str]:
    targets: Dict[str, str] = {}
    for name, spec in outputs.items():
        resolved = _output_id(client, spec.ref)
        if resolved not in opened:
            raise GwenlakeException(
                f"Output {name} ({spec.ref}) is not an output of this build's transform as the catalog knows it "
                f"({', '.join(opened)}): push the code and let the repository scan pick it up, then build again"
            )
        targets[name] = resolved
    return targets


def run_each(client: Any, fn: Callable, inputs: Dict[str, Any], outputs: Dict[str, Any], models: Dict[str, Any],
             connections: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, int]:
    build_id = (os.environ.get("CATALOG_BUILD_ID") or "").strip()
    if not build_id:
        raise GwenlakeException(
            f"{fn.__name__} processes its items one key at a time, with a journal the platform keeps: it runs in "
            "a build only. To try it, run a build on a data branch."
        )
    key = settings["key"]
    signature = inspect.signature(fn)
    item_parameter = _item_parameter(signature, set(inputs) | set(outputs) | set(models) | set(connections))
    model_handles = {name: TransformModel(client, spec.ref) for name, spec in models.items()}
    connection_handles = {name: TransformConnection(client, spec.ref) for name, spec in connections.items()}

    _step("List items")
    items = _items(settings["each"], client, inputs, model_handles, connection_handles)
    raw = [_key_values(item, key, position) for position, item in enumerate(items, start=1)]
    counts = {"items": len(items), "todo": 0, "skipped": 0, "parked": 0, "upstream": 0, "processed": 0,
              "succeeded": 0, "failed": 0, "untracked": 0}
    if not items:
        print(f"{fn.__name__}: each= listed no item, nothing to do.", flush=True)
        return counts
    types = _infer_types(raw, key)

    _step("Open journal")
    try:
        opened = client.builds.journal_open(
            build_id, key=key, key_types=types, semantic_version=settings["semantic_version"],
            packages=_packages(), max_attempts=settings["max_attempts"],
        )
    except httpx.HTTPStatusError as error:
        raise GwenlakeException(f"The journal of {fn.__name__} did not open: {_refusal(error)}") from error
    batch = _Batch(client, build_id)
    selection = opened.get("selection")
    chosen: Optional[Dict[Tuple, None]] = None
    try:
        types = {name: (opened.get("key_types") or {}).get(name) or types[name] for name in key}
        canonical = _canonical(raw, key, types)
        seen: Dict[Tuple, int] = {}
        for position, value in enumerate(canonical, start=1):
            if value in seen:
                raise GwenlakeException(
                    f"Items #{seen[value]} and #{position} share the key {_label(value, key)}: each item needs its own key"
                )
            seen[value] = position
        listed = opened.get("keys") or []
        known_keys = _canonical([[(entry.get("key") or {}).get(name) for name in key] for entry in listed], key, types)
        known = dict(zip(known_keys, listed))
        targets = _targets(client, outputs, list(opened.get("outputs") or []))
        follows = _follows(opened, key, types, fn.__name__)
        retry = bool(opened.get("retry_failed"))
        git_sha = opened.get("git_sha")
        max_attempts = int(opened.get("max_attempts") or settings["max_attempts"])
        counts["untracked"] = int(opened.get("untracked") or 0)
        missing: List[Tuple] = []
        if selection is not None:
            picked = [entry or {} for entry in selection.get("keys") or []]
            chosen = dict.fromkeys(
                _canonical([[entry.get(name) for name in key] for entry in picked], key, types) if picked else []
            )
            missing = [value for value in chosen if value not in seen]
            counts["selected"] = len(chosen)
            counts["missing"] = len(missing)

        todo = []
        for item, values, value in zip(items, raw, canonical):
            fingerprint = _fingerprint(item)
            state = known.get(value)
            upstream = _upstream(value, follows)
            if chosen is not None:
                if value in chosen:
                    todo.append((item, values, value, fingerprint, state, upstream))
                continue
            if state is not None and state.get("fingerprint") == fingerprint:
                parked = (
                    state.get("status") == "FAILED" and not retry and state.get("git_sha") == git_sha
                    and int(state.get("attempts") or 0) >= max_attempts
                )
                if (state.get("upstream") or {}) == upstream:
                    if state.get("done"):
                        counts["skipped"] += 1
                        continue
                    if parked:
                        counts["parked"] += 1
                        continue
                elif state.get("done") or parked:
                    counts["upstream"] += 1
            todo.append((item, values, value, fingerprint, state, upstream))
        counts["todo"] = len(todo)
        where = (
            f"journal {opened.get('mode')} on {opened.get('write_branch')}, "
            f"semantic_version {opened.get('semantic_version')}"
        )
        if chosen is not None:
            origin = "the saved query" if selection.get("source") == "sql_query" else "the reprocess query"
            examples = ", ".join(_label(value, key) for value in missing[:3])
            print(
                f"{fn.__name__}: {counts['selected']} key(s) selected by {origin}, {counts['todo']} of them listed by "
                f"each= and processed again whatever their state"
                f"{f', {len(missing)} no longer listed by each= and left as they are (e.g. {examples})' if missing else ''}"
                f"; {where}",
                flush=True,
            )
        else:
            changed = f" ({counts['upstream']} of them because an upstream key changed)" if counts["upstream"] else ""
            print(
                f"{fn.__name__}: {counts['items']} items, {counts['todo']} to process{changed}, {counts['skipped']} "
                f"already done, {counts['parked']} failed {max_attempts} time(s) and set aside"
                f"{' (retrying failed keys)' if retry else ''}; {where}",
                flush=True,
            )

        readers = {name: _InputReader(client, spec, key) for name, spec in inputs.items()}
        streak = 0
        for item, values, value, fingerprint, state, upstream in todo:
            label = _label(value, key)
            _step(label)
            key_dict = dict(zip(key, value))
            journal = Journal(dict(zip(key, values)), key, state)
            started = _now()
            tables: Dict[str, Any] = {}
            try:
                arguments: Dict[str, Any] = {}
                for name in signature.parameters:
                    if name in readers:
                        arguments[name] = readers[name].frame(key_dict)
                    elif name in model_handles:
                        arguments[name] = model_handles[name]
                    elif name in connection_handles:
                        arguments[name] = connection_handles[name]
                    elif name == item_parameter:
                        arguments[name] = item
                    elif name == JOURNAL_PARAMETER:
                        arguments[name] = journal
                result = fn(**arguments)
                for name, frame in _frames(result, outputs, fn.__name__).items():
                    table = _arrow_rows(frame, name)
                    if table is None or table.num_rows == 0:
                        continue
                    tables[targets[name]] = _with_key(table, values, value, key, types, name)
            except Exception as error:
                streak += 1
                counts["processed"] += 1
                counts["failed"] += 1
                text = _error_text(error)
                print(f"{label}: FAILED\n{text}", file=sys.stderr, flush=True)
                batch.add({
                    "key": _key_json(value, key), "status": "FAILED", "error": text, "fingerprint": fingerprint,
                    "upstream": upstream, "started_at": started, "ended_at": _now(), "columns": journal.columns,
                }, {})
                if streak >= BREAKER:
                    _publish(batch, counts)
                    raise GwenlakeException(
                        f"{BREAKER} keys failed in a row, the last one {label} ({type(error).__name__}: {error}). "
                        "The build stops here: the keys published so far stay, and the journal holds the errors."
                    ) from error
            else:
                streak = 0
                counts["processed"] += 1
                counts["succeeded"] += 1
                batch.add({
                    "key": _key_json(value, key), "status": "SUCCESS", "fingerprint": fingerprint,
                    "upstream": upstream, "started_at": started, "ended_at": _now(), "columns": journal.columns,
                }, tables)
            if batch.full():
                _publish(batch, counts)
        _publish(batch, counts)
    except BaseException:
        if not batch.broken:
            try:
                _publish(batch, counts)
            except Exception as error:
                print(f"Could not publish the last keys: {error}", file=sys.stderr, flush=True)
        try:
            client.builds.journal_close(build_id, complete=False, counts=counts)
        except Exception as error:
            print(f"Could not close the journal: {error}", file=sys.stderr, flush=True)
        raise

    _step("Close journal")
    closed = client.builds.journal_close(build_id, complete=True, counts=counts) or {}
    if chosen is not None:
        print(
            f"{fn.__name__}: {counts['succeeded']} reprocessed, {counts['failed']} failed, "
            f"{counts['missing']} selected key(s) not listed by each=",
            flush=True,
        )
        return counts
    print(
        f"{fn.__name__}: {counts['succeeded']} succeeded, {counts['failed']} failed, {counts['skipped']} already done, "
        f"{counts['parked']} set aside"
        f"{', ' + str(counts['upstream']) + ' redone because an upstream key changed' if counts['upstream'] else ''}"
        f"{'; semantic_version ' + str(opened.get('semantic_version')) + ' now published' if closed.get('switched') else ''}",
        flush=True,
    )
    return counts


def _publish(batch: _Batch, counts: Dict[str, int]) -> None:
    pending = len(batch.entries)
    result = batch.flush(counts)
    if result is None:
        return
    counts["untracked"] += int(result.get("untracked") or 0)
    print(f"Published {pending} key(s).", flush=True)
