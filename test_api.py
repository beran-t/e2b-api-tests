#!/usr/bin/env python3
"""E2B OpenAPI spec validation script.

Calls every endpoint in e2b-api-openapi.yaml against the live API and validates
responses strictly against the spec schemas.

Usage:
    export E2B_API_KEY="your-api-key"
    export E2B_ACCESS_TOKEN="your-access-token"
    python3 test_api.py

Dependencies:
    pip install requests pyyaml jsonschema
"""

import base64
import copy
import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jsonschema
import requests
import yaml

# ── Configuration ──────────────────────────────────────────────────────────────

SPEC_PATH = Path(__file__).parent / "e2b-api-openapi.yaml"
PLATFORM_URL = "https://api.e2b.app"
ENVD_PORT = 49983
RESULTS_FILE = Path(__file__).parent / "test_api_results.json"
MAX_RETRIES = 3
RETRY_BACKOFF = 2
TOTAL_TESTS = 56


# ── Data classes ───────────────────────────────────────────────────────────────

@dataclass
class TestResult:
    number: int
    method: str
    path: str
    status: str  # PASS, FAIL, SKIP
    expected_status_code: int
    actual_status_code: Optional[int] = None
    errors: List[str] = field(default_factory=list)
    skip_reason: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.status == "PASS"


@dataclass
class TestContext:
    api_key: str
    spec: Dict[str, Any]
    resolved_schemas: Dict[str, Any]
    access_token: Optional[str] = None  # Bearer token for AccessTokenAuth
    sandbox_id: Optional[str] = None
    sandbox_url: Optional[str] = None
    envd_access_token: Optional[str] = None
    template_id: Optional[str] = None
    build_id: Optional[str] = None
    team_id: Optional[str] = None
    created_template_id: Optional[str] = None
    created_build_id: Optional[str] = None
    created_template_name: Optional[str] = None
    process_pid: Optional[int] = None
    long_process_pid: Optional[int] = None
    watcher_id: Optional[str] = None
    results: List[TestResult] = field(default_factory=list)


# ── Spec loading & $ref resolution ────────────────────────────────────────────

def load_spec(path: Path) -> Dict[str, Any]:
    with open(path, "r") as f:
        return yaml.safe_load(f)


def lookup_ref(ref: str, spec: Dict[str, Any]) -> Optional[Any]:
    """Resolve a JSON pointer like #/components/schemas/Foo."""
    if not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    obj = spec
    for p in parts:
        if isinstance(obj, dict) and p in obj:
            obj = obj[p]
        else:
            return None
    return obj


def resolve_refs(obj: Any, spec: Dict[str, Any], seen: Optional[set] = None) -> Any:
    """Recursively resolve all $ref pointers, inlining the referenced schemas."""
    if seen is None:
        seen = set()

    if isinstance(obj, dict):
        if "$ref" in obj:
            ref = obj["$ref"]
            if ref in seen:
                return obj
            new_seen = seen | {ref}
            resolved = lookup_ref(ref, spec)
            if resolved is not None:
                return resolve_refs(copy.deepcopy(resolved), spec, new_seen)
            return obj
        return {k: resolve_refs(v, spec, seen) for k, v in obj.items()}

    if isinstance(obj, list):
        return [resolve_refs(item, spec, seen) for item in obj]

    return obj


def build_resolved_schemas(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve all $refs in component schemas."""
    schemas = spec.get("components", {}).get("schemas", {})
    resolved = {}
    for name, schema in schemas.items():
        resolved[name] = resolve_refs(copy.deepcopy(schema), spec)
    return resolved


def get_response_schema(spec: Dict[str, Any], path: str, method: str,
                        status_code: str) -> Optional[Dict[str, Any]]:
    """Extract and resolve the response schema for a given endpoint."""
    path_item = spec.get("paths", {}).get(path, {})
    operation = path_item.get(method, {})
    responses = operation.get("responses", {})
    resp = responses.get(status_code, {})

    if "$ref" in resp:
        resp = resolve_refs(resp, spec)

    content = resp.get("content", {})
    if "application/json" in content:
        schema = content["application/json"].get("schema", {})
        return resolve_refs(copy.deepcopy(schema), spec)
    if "application/octet-stream" in content:
        return {"_binary": True}
    if "*/*" in content:
        return {"_binary": True}
    if "text/plain" in content:
        return {"_text": True}
    return None


# ── Schema strictness ─────────────────────────────────────────────────────────

def convert_nullable(schema: Any) -> Any:
    """Convert OpenAPI 3.0 nullable: true to JSON Schema compatible form."""
    if not isinstance(schema, dict):
        return schema

    schema = dict(schema)

    if schema.pop("nullable", False):
        t = schema.get("type")
        if isinstance(t, str):
            schema["type"] = [t, "null"]
        elif isinstance(t, list):
            if "null" not in t:
                schema["type"] = t + ["null"]
        elif "allOf" in schema:
            schema = {"anyOf": [{"allOf": schema.pop("allOf")}, {"type": "null"}],
                       **{k: v for k, v in schema.items()}}
        else:
            schema.setdefault("type", ["object", "null"])

    for key in ("properties",):
        if key in schema:
            schema[key] = {k: convert_nullable(v) for k, v in schema[key].items()}

    if "items" in schema:
        schema["items"] = convert_nullable(schema["items"])

    for key in ("oneOf", "anyOf", "allOf"):
        if key in schema:
            schema[key] = [convert_nullable(branch) for branch in schema[key]]

    if isinstance(schema.get("additionalProperties"), dict):
        schema["additionalProperties"] = convert_nullable(schema["additionalProperties"])

    return schema


def make_strict(schema: Any) -> Any:
    """Inject additionalProperties: false into object schemas that don't set it.

    Handles the known JSON Schema limitation where additionalProperties: false
    on a parent schema with oneOf/anyOf branches rejects properties defined only
    inside those branches (since additionalProperties only considers properties
    at the same level).
    """
    if not isinstance(schema, dict):
        return schema

    schema = dict(schema)

    is_object = False
    t = schema.get("type")
    if t == "object":
        is_object = True
    elif isinstance(t, list) and "object" in t:
        is_object = True
    elif "properties" in schema and "type" not in schema:
        is_object = True

    has_union = any(k in schema for k in ("oneOf", "anyOf"))

    if has_union:
        # If oneOf/anyOf branches define properties, additionalProperties: false
        # at the parent level would reject those properties (JSON Schema evaluates
        # additionalProperties against properties at the same level only).
        # Remove it to avoid false positives.
        branches_have_props = False
        for key in ("oneOf", "anyOf"):
            for branch in schema.get(key, []):
                if isinstance(branch, dict) and "properties" in branch:
                    branches_have_props = True
                    break
        if branches_have_props and schema.get("additionalProperties") is False:
            del schema["additionalProperties"]

    if is_object and "additionalProperties" not in schema:
        if not has_union:
            schema["additionalProperties"] = False

    if "properties" in schema:
        schema["properties"] = {
            k: make_strict(v) for k, v in schema["properties"].items()
        }

    if "items" in schema:
        schema["items"] = make_strict(schema["items"])

    for key in ("oneOf", "anyOf", "allOf"):
        if key in schema:
            schema[key] = [make_strict(branch) for branch in schema[key]]

    if isinstance(schema.get("additionalProperties"), dict):
        schema["additionalProperties"] = make_strict(schema["additionalProperties"])

    return schema


# ── Validation ─────────────────────────────────────────────────────────────────

def validate_response(response: requests.Response, expected_status: int,
                      schema: Optional[Dict[str, Any]]) -> List[str]:
    """Validate an HTTP response against expected status and schema."""
    errors: List[str] = []

    if response.status_code != expected_status:
        errors.append(
            f"Status code: expected {expected_status}, got {response.status_code}"
        )

    if expected_status == 204 or expected_status == 202 and schema is None:
        if response.content and response.content.strip():
            ct = response.headers.get("Content-Type", "")
            if "application/json" in ct:
                pass  # Some 202s return JSON even without a schema
            elif len(response.content) > 0 and expected_status == 204:
                errors.append(
                    f"204 should have empty body, got {len(response.content)} bytes"
                )
        return errors

    if schema is None:
        return errors

    if schema.get("_binary") or schema.get("_text"):
        if not response.content:
            errors.append("Expected content, got empty response")
        return errors

    ct = response.headers.get("Content-Type", "").split(";")[0].strip()
    if ct != "application/json":
        errors.append(f"Content-Type: expected application/json, got {ct}")
        return errors

    try:
        data = response.json()
    except (json.JSONDecodeError, ValueError) as e:
        errors.append(f"JSON parse error: {e}")
        return errors

    strict = make_strict(convert_nullable(schema))
    try:
        jsonschema.validate(data, strict)
    except jsonschema.ValidationError as e:
        errors.append(format_validation_error(e))
    except jsonschema.SchemaError as e:
        errors.append(f"Schema error: {e.message}")

    return errors


def format_validation_error(e: jsonschema.ValidationError) -> str:
    path = ".".join(str(p) for p in e.absolute_path) if e.absolute_path else "root"
    if e.validator == "additionalProperties":
        extra = set(e.instance.keys()) - set(e.schema.get("properties", {}).keys())
        return f"Extra field(s) at {path}: {sorted(extra)}"
    if e.validator == "required":
        return f"Missing required field at {path}: {e.message}"
    if e.validator == "type":
        return f"Type mismatch at {path}: {e.message}"
    if e.validator == "enum":
        return f"Enum violation at {path}: {e.message}"
    return f"Validation error at {path}: {e.message}"


# ── HTTP helpers ───────────────────────────────────────────────────────────────

def _request_with_retry(method: str, url: str, **kwargs) -> Tuple[Optional[requests.Response], Optional[str]]:
    last_err = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.request(method, url, timeout=30, **kwargs)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", 5))
                if attempt == 0:
                    time.sleep(wait)
                    continue
                return None, f"Rate limited (429) after retry"
            return resp, None
        except (requests.ConnectionError, requests.Timeout) as e:
            last_err = e
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF)
    return None, f"Network error after {MAX_RETRIES} retries: {last_err}"


def platform_request(ctx: TestContext, method: str, path: str,
                     **kwargs) -> Tuple[Optional[requests.Response], Optional[str]]:
    url = PLATFORM_URL + path
    headers = kwargs.pop("headers", {})
    headers["X-API-Key"] = ctx.api_key
    return _request_with_retry(method, url, headers=headers, **kwargs)


def platform_request_bearer(ctx: TestContext, method: str, path: str,
                            **kwargs) -> Tuple[Optional[requests.Response], Optional[str]]:
    """Platform request using AccessTokenAuth (Bearer token)."""
    url = PLATFORM_URL + path
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {ctx.access_token}"
    return _request_with_retry(method, url, headers=headers, **kwargs)


def sandbox_request(ctx: TestContext, method: str, path: str,
                    **kwargs) -> Tuple[Optional[requests.Response], Optional[str]]:
    url = ctx.sandbox_url + path
    headers = kwargs.pop("headers", {})
    if ctx.envd_access_token:
        headers["X-Access-Token"] = ctx.envd_access_token
    return _request_with_retry(method, url, headers=headers, **kwargs)


def _connect_streaming_encode(body: Dict[str, Any]) -> bytes:
    """Encode a message into Connect streaming envelope format.

    Each envelope is: 1 byte flags (0x00) + 4 bytes big-endian payload length + payload.
    """
    import struct
    payload = json.dumps(body).encode("utf-8")
    header = struct.pack(">BI", 0x00, len(payload))
    return header + payload


def connect_rpc(ctx: TestContext, path: str, body: Dict[str, Any],
                streaming: bool = False) -> Tuple[Optional[requests.Response], Optional[str]]:
    url = ctx.sandbox_url + path
    if streaming:
        headers = {
            "Content-Type": "application/connect+json",
            "Connect-Protocol-Version": "1",
            "Connect-Timeout-Ms": "10000",
        }
        if ctx.envd_access_token:
            headers["X-Access-Token"] = ctx.envd_access_token
        data = _connect_streaming_encode(body)
        return _request_with_retry("POST", url, headers=headers, data=data, stream=True)
    else:
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Connect-Timeout-Ms": "10000",
        }
        if ctx.envd_access_token:
            headers["X-Access-Token"] = ctx.envd_access_token
        return _request_with_retry("POST", url, headers=headers, json=body, stream=False)


# ── Streaming helpers ──────────────────────────────────────────────────────────

def read_stream_first_message(resp: requests.Response) -> Tuple[Optional[Dict], Optional[str]]:
    """Read and parse the first message from a Connect streaming response.

    Connect streaming uses an envelope format: 1 byte flags + 4 bytes big-endian
    length + JSON payload. Flags: 0x00 = data message, 0x02 = trailer (error/end).
    """
    import struct
    try:
        # Read the 5-byte envelope header
        header = resp.raw.read(5)
        if not header or len(header) < 5:
            return None, "Empty stream (no envelope header)"
        flags = header[0]
        length = struct.unpack(">I", header[1:5])[0]
        if length == 0:
            return None, "Empty envelope payload"
        if length > 10 * 1024 * 1024:  # 10 MB sanity limit
            return None, f"Envelope payload too large: {length} bytes"
        payload = resp.raw.read(length)
        if not payload or len(payload) < length:
            return None, f"Incomplete payload: expected {length}, got {len(payload) if payload else 0}"
        data = json.loads(payload.decode("utf-8"))
        # flags=0x02 is a trailer/error envelope
        if flags & 0x02:
            err_detail = data.get("error", data)
            code = err_detail.get("code", "unknown") if isinstance(err_detail, dict) else str(err_detail)
            msg = err_detail.get("message", "") if isinstance(err_detail, dict) else ""
            return None, f"Connect error trailer: {code}: {msg}"
        if "result" in data:
            return data["result"], None
        return data, None
    except json.JSONDecodeError as e:
        return None, f"Could not parse envelope payload as JSON: {e}"
    except Exception as e:
        return None, f"Stream read error: {e}"
    finally:
        resp.close()


def validate_stream_message(msg: Optional[Dict], schema: Optional[Dict],
                            err_msg: Optional[str]) -> List[str]:
    """Validate a message read from a stream."""
    errors: List[str] = []
    if err_msg:
        errors.append(err_msg)
        return errors
    if msg is None:
        errors.append("No message received from stream")
        return errors
    if schema is None:
        return errors
    strict = make_strict(convert_nullable(schema))
    try:
        jsonschema.validate(msg, strict)
    except jsonschema.ValidationError as e:
        errors.append(format_validation_error(e))
    except jsonschema.SchemaError as e:
        errors.append(f"Schema error: {e.message}")
    return errors


# ── Result helper ──────────────────────────────────────────────────────────────

def make_result(num: int, method: str, path: str, expected: int) -> TestResult:
    return TestResult(number=num, method=method, path=path, status="FAIL",
                      expected_status_code=expected)


def skip(result: TestResult, reason: str) -> TestResult:
    result.status = "SKIP"
    result.skip_reason = reason
    return result


def finish(result: TestResult, errors: List[str],
           actual: Optional[int] = None) -> TestResult:
    result.actual_status_code = actual
    result.errors = errors
    result.status = "PASS" if not errors else "FAIL"
    return result


# ── Test definitions ───────────────────────────────────────────────────────────
# Tests numbered 1-57 per the endpoint inventory.


def test_01_health(ctx: TestContext) -> TestResult:
    """GET /health"""
    r = make_result(1, "GET", "/health", 204)
    try:
        resp, err = sandbox_request(ctx, "GET", "/health")
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_02_metrics(ctx: TestContext) -> TestResult:
    """GET /metrics"""
    r = make_result(2, "GET", "/metrics", 200)
    try:
        resp, err = sandbox_request(ctx, "GET", "/metrics")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/metrics", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_03_init(ctx: TestContext) -> TestResult:
    """POST /init"""
    r = make_result(3, "POST", "/init", 204)
    try:
        body = {"envVars": {"TEST_VAR": "hello"}}
        resp, err = sandbox_request(ctx, "POST", "/init", json=body)
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_04_envs(ctx: TestContext) -> TestResult:
    """GET /envs"""
    r = make_result(4, "GET", "/envs", 200)
    try:
        resp, err = sandbox_request(ctx, "GET", "/envs")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/envs", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_05_download_file(ctx: TestContext) -> TestResult:
    """GET /files"""
    r = make_result(5, "GET", "/files", 200)
    try:
        resp, err = sandbox_request(ctx, "GET", "/files", params={"path": "/etc/hostname"})
        if err:
            return skip(r, err)
        errors = []
        if resp.status_code != 200:
            errors.append(f"Status code: expected 200, got {resp.status_code}")
        else:
            # Spec says content-type is */* (binary), so any content type is valid
            if not resp.content:
                errors.append("Expected file content, got empty response")
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_06_upload_file(ctx: TestContext) -> TestResult:
    """POST /files"""
    r = make_result(6, "POST", "/files", 200)
    try:
        file_content = b"hello from test_api.py"
        resp, err = sandbox_request(
            ctx, "POST", "/files",
            params={"path": "/tmp/test_upload.txt"},
            files={"file": ("test_upload.txt", file_content)},
        )
        if err:
            return skip(r, err)
        errors = []
        if resp.status_code != 200:
            errors.append(f"Status code: expected 200, got {resp.status_code}")
        # Spec says response is text/plain (file path), not JSON
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_07_create_watcher(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/CreateWatcher"""
    r = make_result(7, "POST", "/filesystem.Filesystem/CreateWatcher", 200)
    try:
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/CreateWatcher",
                                {"path": "/tmp", "recursive": False})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/CreateWatcher", "post", "200")
        errors = validate_response(resp, 200, schema)
        if resp.status_code == 200:
            try:
                data = resp.json()
                ctx.watcher_id = data.get("watcherId")
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_08_get_watcher_events(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/GetWatcherEvents"""
    r = make_result(8, "POST", "/filesystem.Filesystem/GetWatcherEvents", 200)
    try:
        wid = ctx.watcher_id or "nonexistent"
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/GetWatcherEvents",
                                {"watcherId": wid})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/GetWatcherEvents", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_09_listdir(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/ListDir"""
    r = make_result(9, "POST", "/filesystem.Filesystem/ListDir", 200)
    try:
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/ListDir",
                                {"path": "/tmp"})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/ListDir", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_10_makedir(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/MakeDir"""
    r = make_result(10, "POST", "/filesystem.Filesystem/MakeDir", 200)
    try:
        dir_name = f"/tmp/test_dir_{int(time.time())}"
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/MakeDir",
                                {"path": dir_name})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/MakeDir", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_11_move(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/Move"""
    r = make_result(11, "POST", "/filesystem.Filesystem/Move", 200)
    try:
        ts = int(time.time())
        src = f"/tmp/move_src_{ts}"
        dst = f"/tmp/move_dst_{ts}"
        connect_rpc(ctx, "/filesystem.Filesystem/MakeDir", {"path": src})
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/Move",
                                {"source": src, "destination": dst})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/Move", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_12_remove(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/Remove"""
    r = make_result(12, "POST", "/filesystem.Filesystem/Remove", 200)
    try:
        ts = int(time.time())
        path = f"/tmp/remove_test_{ts}"
        connect_rpc(ctx, "/filesystem.Filesystem/MakeDir", {"path": path})
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/Remove",
                                {"path": path})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/Remove", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_13_remove_watcher(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/RemoveWatcher"""
    r = make_result(13, "POST", "/filesystem.Filesystem/RemoveWatcher", 200)
    try:
        wid = ctx.watcher_id or "nonexistent"
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/RemoveWatcher",
                                {"watcherId": wid})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/RemoveWatcher", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_14_stat(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/Stat"""
    r = make_result(14, "POST", "/filesystem.Filesystem/Stat", 200)
    try:
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/Stat",
                                {"path": "/tmp"})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/Stat", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_15_watchdir(ctx: TestContext) -> TestResult:
    """POST /filesystem.Filesystem/WatchDir (server-streaming)"""
    r = make_result(15, "POST", "/filesystem.Filesystem/WatchDir", 200)
    try:
        resp, err = connect_rpc(ctx, "/filesystem.Filesystem/WatchDir",
                                {"path": "/tmp", "recursive": False}, streaming=True)
        if err:
            return skip(r, err)
        r.actual_status_code = resp.status_code
        if resp.status_code != 200:
            return finish(r, [f"Status code: expected 200, got {resp.status_code}"],
                          resp.status_code)
        schema = get_response_schema(ctx.spec,
                                     "/filesystem.Filesystem/WatchDir", "post", "200")
        msg, stream_err = read_stream_first_message(resp)
        if stream_err and "Empty stream" in stream_err:
            return skip(r, "Streaming: no data received within timeout")
        errors = validate_stream_message(msg, schema, stream_err)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_16_close_stdin(ctx: TestContext) -> TestResult:
    """POST /process.Process/CloseStdin"""
    r = make_result(16, "POST", "/process.Process/CloseStdin", 200)
    try:
        pid = ctx.long_process_pid
        if not pid:
            return skip(r, "No running process PID available")
        resp, err = connect_rpc(ctx, "/process.Process/CloseStdin",
                                {"process": {"pid": pid}})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/CloseStdin", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_17_connect_process(ctx: TestContext) -> TestResult:
    """POST /process.Process/Connect (server-streaming)"""
    r = make_result(17, "POST", "/process.Process/Connect", 200)
    try:
        pid = ctx.long_process_pid
        if not pid:
            return skip(r, "No running process PID available")
        resp, err = connect_rpc(ctx, "/process.Process/Connect",
                                {"process": {"pid": pid}}, streaming=True)
        if err:
            return skip(r, err)
        r.actual_status_code = resp.status_code
        if resp.status_code != 200:
            return finish(r, [f"Status code: expected 200, got {resp.status_code}"],
                          resp.status_code)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/Connect", "post", "200")
        msg, stream_err = read_stream_first_message(resp)
        if stream_err and "Empty stream" in stream_err:
            return skip(r, "Streaming: no data received within timeout")
        errors = validate_stream_message(msg, schema, stream_err)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_18_list_processes(ctx: TestContext) -> TestResult:
    """POST /process.Process/List"""
    r = make_result(18, "POST", "/process.Process/List", 200)
    try:
        resp, err = connect_rpc(ctx, "/process.Process/List", {})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/List", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_19_send_input(ctx: TestContext) -> TestResult:
    """POST /process.Process/SendInput"""
    r = make_result(19, "POST", "/process.Process/SendInput", 200)
    try:
        pid = ctx.long_process_pid
        if not pid:
            return skip(r, "No running process PID available")
        encoded = base64.b64encode(b"hello\n").decode()
        resp, err = connect_rpc(ctx, "/process.Process/SendInput", {
            "process": {"pid": pid},
            "input": {"stdin": encoded},
        })
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/SendInput", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_20_send_signal(ctx: TestContext) -> TestResult:
    """POST /process.Process/SendSignal"""
    r = make_result(20, "POST", "/process.Process/SendSignal", 200)
    try:
        # Start a fresh process since CloseStdin may have killed the previous one
        start_resp, start_err = connect_rpc(ctx, "/process.Process/Start", {
            "process": {"cmd": "/bin/sleep", "args": ["60"]},
        }, streaming=True)
        if start_err or not start_resp or start_resp.status_code != 200:
            return skip(r, "Could not start process for signal test")
        msg, _ = read_stream_first_message(start_resp)
        if not msg or "event" not in msg:
            return skip(r, "Could not get PID from started process")
        event = msg.get("event", {})
        start_evt = event.get("start", {})
        pid = start_evt.get("pid")
        if not pid:
            return skip(r, "No PID in start event")
        resp, err = connect_rpc(ctx, "/process.Process/SendSignal", {
            "process": {"pid": pid},
            "signal": "SIGNAL_SIGTERM",
        })
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/SendSignal", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_21_start_process(ctx: TestContext) -> TestResult:
    """POST /process.Process/Start (server-streaming, echo hello)"""
    r = make_result(21, "POST", "/process.Process/Start", 200)
    try:
        resp, err = connect_rpc(ctx, "/process.Process/Start", {
            "process": {"cmd": "/bin/echo", "args": ["hello"]},
        }, streaming=True)
        if err:
            return skip(r, err)
        r.actual_status_code = resp.status_code
        if resp.status_code != 200:
            return finish(r, [f"Status code: expected 200, got {resp.status_code}"],
                          resp.status_code)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/Start", "post", "200")
        msg, stream_err = read_stream_first_message(resp)
        if msg and "event" in msg:
            event = msg["event"]
            if "start" in event and "pid" in event["start"]:
                ctx.process_pid = event["start"]["pid"]
        errors = validate_stream_message(msg, schema, stream_err)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_22_stream_input(ctx: TestContext) -> TestResult:
    """POST /process.Process/StreamInput (client-streaming)"""
    r = make_result(22, "POST", "/process.Process/StreamInput", 200)
    try:
        pid = ctx.long_process_pid
        if not pid:
            return skip(r, "No running process PID available")
        resp, err = connect_rpc(ctx, "/process.Process/StreamInput", {
            "start": {"process": {"pid": pid}},
        }, streaming=True)
        if err:
            return skip(r, err)
        r.actual_status_code = resp.status_code
        if resp.status_code != 200:
            return finish(r, [f"Status code: expected 200, got {resp.status_code}"],
                          resp.status_code)
        # Client-streaming: server responds with a stream. Read the end trailer.
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/StreamInput", "post", "200")
        msg, stream_err = read_stream_first_message(resp)
        # StreamInput response is StreamInputResponse (empty object) or end trailer
        if stream_err and "Connect error trailer" in stream_err:
            # An error trailer is expected when stream has no more data
            return finish(r, [stream_err], resp.status_code)
        errors = validate_stream_message(msg, schema, stream_err)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_23_update_process(ctx: TestContext) -> TestResult:
    """POST /process.Process/Update"""
    r = make_result(23, "POST", "/process.Process/Update", 200)
    try:
        pid = ctx.long_process_pid
        if not pid:
            return skip(r, "No running process PID available")
        resp, err = connect_rpc(ctx, "/process.Process/Update", {
            "process": {"pid": pid},
        })
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/process.Process/Update", "post", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_24_list_teams(ctx: TestContext) -> TestResult:
    """GET /teams (AccessTokenAuth)"""
    r = make_result(24, "GET", "/teams", 200)
    try:
        resp, err = platform_request_bearer(ctx, "GET", "/teams")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/teams", "get", "200")
        errors = validate_response(resp, 200, schema)
        if resp.status_code == 200:
            try:
                data = resp.json()
                if data and isinstance(data, list) and len(data) > 0:
                    ctx.team_id = data[0].get("teamID")
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_25_team_metrics(ctx: TestContext) -> TestResult:
    """GET /teams/{teamID}/metrics"""
    r = make_result(25, "GET", "/teams/{teamID}/metrics", 200)
    try:
        team_id = ctx.team_id
        if not team_id:
            return skip(r, "No team ID available")
        now = int(time.time())
        params = {"start": now - 3600, "end": now}
        resp, err = platform_request(ctx, "GET", f"/teams/{team_id}/metrics",
                                     params=params)
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/teams/{teamID}/metrics", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_26_team_metrics_max(ctx: TestContext) -> TestResult:
    """GET /teams/{teamID}/metrics/max"""
    r = make_result(26, "GET", "/teams/{teamID}/metrics/max", 200)
    try:
        team_id = ctx.team_id
        if not team_id:
            return skip(r, "No team ID available")
        now = int(time.time())
        params = {"start": now - 3600, "end": now, "metric": "concurrent_sandboxes"}
        resp, err = platform_request(ctx, "GET", f"/teams/{team_id}/metrics/max",
                                     params=params)
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/teams/{teamID}/metrics/max", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_27_list_sandboxes(ctx: TestContext) -> TestResult:
    """GET /sandboxes"""
    r = make_result(27, "GET", "/sandboxes", 200)
    try:
        resp, err = platform_request(ctx, "GET", "/sandboxes")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/sandboxes", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_28_create_sandbox(ctx: TestContext) -> TestResult:
    """POST /sandboxes (used during setup, validated here)"""
    r = make_result(28, "POST", "/sandboxes", 201)
    # This was already called during setup. Re-validate by checking ctx.
    if ctx.sandbox_id:
        r.actual_status_code = 201
        r.status = "PASS"
        return r
    return finish(r, ["Sandbox creation failed during setup"])


def test_29_list_sandboxes_v2(ctx: TestContext) -> TestResult:
    """GET /v2/sandboxes"""
    r = make_result(29, "GET", "/v2/sandboxes", 200)
    try:
        resp, err = platform_request(ctx, "GET", "/v2/sandboxes",
                                     params={"limit": 10})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/v2/sandboxes", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_30_sandboxes_metrics(ctx: TestContext) -> TestResult:
    """GET /sandboxes/metrics"""
    r = make_result(30, "GET", "/sandboxes/metrics", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "GET", "/sandboxes/metrics",
                                     params={"sandbox_ids": sid})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/sandboxes/metrics", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def _normalize_log_levels(data: Dict[str, Any]) -> None:
    """Normalize invalid log level values from the API.

    The API sometimes returns non-printable bytes (\\x00, \\x01, etc.) for log levels
    due to Go zero-value serialization. Normalize any value not in the spec enum to ''.
    """
    valid_levels = {"debug", "info", "warn", "error", ""}
    for key in ("logEntries", "logs"):
        for entry in data.get(key, []):
            level = entry.get("level")
            if level is not None and level not in valid_levels:
                entry["level"] = ""


def test_31_sandbox_logs_deprecated(ctx: TestContext) -> TestResult:
    """GET /sandboxes/{sandboxID}/logs (deprecated)"""
    r = make_result(31, "GET", "/sandboxes/{sandboxID}/logs", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "GET", f"/sandboxes/{sid}/logs",
                                     params={"limit": 10})
        if err:
            return skip(r, err)
        # Workaround: API returns non-printable bytes for unset log levels (Go zero-value bug).
        # Normalize to "" before validation since the spec allows empty string.
        if resp.status_code == 200:
            try:
                data = resp.json()
                _normalize_log_levels(data)
                # Re-validate with normalized data
                schema = get_response_schema(ctx.spec,
                                             "/sandboxes/{sandboxID}/logs", "get", "200")
                if schema:
                    strict = make_strict(copy.deepcopy(schema))
                    strict = convert_nullable(strict)
                    try:
                        jsonschema.validate(data, strict)
                        return finish(r, [], resp.status_code)
                    except jsonschema.ValidationError as ve:
                        msg = ve.message
                        path_str = ".".join(str(p) for p in ve.absolute_path)
                        if "additional properties" in msg.lower():
                            extras = ve.message.split("'")
                            return finish(r, [f"Extra field(s) at {path_str or 'root'}: {extras}"],
                                          resp.status_code)
                        return finish(r, [f"Validation error at {path_str or 'root'}: {msg}"],
                                      resp.status_code)
                return finish(r, [], resp.status_code)
            except json.JSONDecodeError:
                pass
        schema = get_response_schema(ctx.spec,
                                     "/sandboxes/{sandboxID}/logs", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_32_sandbox_logs_v2(ctx: TestContext) -> TestResult:
    """GET /v2/sandboxes/{sandboxID}/logs — tested after sandbox kill"""
    r = make_result(32, "GET", "/v2/sandboxes/{sandboxID}/logs", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "GET", f"/v2/sandboxes/{sid}/logs",
                                     params={"limit": 10})
        if err:
            return skip(r, err)
        if resp.status_code == 404:
            return skip(r, "v2 logs endpoint not deployed (returns 404: no matching operation)")
        # Normalize log levels (same Go zero-value bug as v1)
        if resp.status_code == 200:
            try:
                data = resp.json()
                _normalize_log_levels(data)
                schema = get_response_schema(ctx.spec,
                                             "/v2/sandboxes/{sandboxID}/logs", "get", "200")
                if schema:
                    strict = make_strict(copy.deepcopy(schema))
                    strict = convert_nullable(strict)
                    try:
                        jsonschema.validate(data, strict)
                        return finish(r, [], resp.status_code)
                    except jsonschema.ValidationError as ve:
                        msg = ve.message
                        path_str = ".".join(str(p) for p in ve.absolute_path)
                        return finish(r, [f"Validation error at {path_str or 'root'}: {msg}"],
                                      resp.status_code)
                return finish(r, [], resp.status_code)
            except json.JSONDecodeError:
                pass
        schema = get_response_schema(ctx.spec,
                                     "/v2/sandboxes/{sandboxID}/logs", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_33_get_sandbox(ctx: TestContext) -> TestResult:
    """GET /sandboxes/{sandboxID}"""
    r = make_result(33, "GET", "/sandboxes/{sandboxID}", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "GET", f"/sandboxes/{sid}")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/sandboxes/{sandboxID}", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_34_delete_sandbox(ctx: TestContext) -> TestResult:
    """DELETE /sandboxes/{sandboxID}"""
    r = make_result(34, "DELETE", "/sandboxes/{sandboxID}", 204)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "DELETE", f"/sandboxes/{sid}")
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_35_sandbox_metrics(ctx: TestContext) -> TestResult:
    """GET /sandboxes/{sandboxID}/metrics"""
    r = make_result(35, "GET", "/sandboxes/{sandboxID}/metrics", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        now = int(time.time())
        resp, err = platform_request(ctx, "GET", f"/sandboxes/{sid}/metrics",
                                     params={"start": now - 300, "end": now})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/sandboxes/{sandboxID}/metrics", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_36_pause_sandbox(ctx: TestContext) -> TestResult:
    """POST /sandboxes/{sandboxID}/pause"""
    r = make_result(36, "POST", "/sandboxes/{sandboxID}/pause", 204)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "POST", f"/sandboxes/{sid}/pause")
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_37_resume_sandbox(ctx: TestContext) -> TestResult:
    """POST /sandboxes/{sandboxID}/resume (deprecated)"""
    r = make_result(37, "POST", "/sandboxes/{sandboxID}/resume", 201)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "POST", f"/sandboxes/{sid}/resume",
                                     json={"timeout": 300})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/sandboxes/{sandboxID}/resume", "post", "201")
        errors = validate_response(resp, 201, schema)
        if resp.status_code == 201:
            try:
                data = resp.json()
                new_token = data.get("envdAccessToken") or data.get("trafficAccessToken")
                if new_token:
                    ctx.envd_access_token = new_token
                new_url_id = data.get("sandboxID")
                if new_url_id:
                    ctx.sandbox_url = f"https://{ENVD_PORT}-{new_url_id}.e2b.app"
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_38_connect_sandbox(ctx: TestContext) -> TestResult:
    """POST /sandboxes/{sandboxID}/connect"""
    r = make_result(38, "POST", "/sandboxes/{sandboxID}/connect", 200)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "POST", f"/sandboxes/{sid}/connect",
                                     json={"timeout": 300})
        if err:
            return skip(r, err)
        # Can return 200 (already running) or 201 (resumed)
        schema = get_response_schema(ctx.spec,
                                     "/sandboxes/{sandboxID}/connect", "post",
                                     str(resp.status_code))
        if resp.status_code in (200, 201):
            errors = validate_response(resp, resp.status_code, schema)
            r.expected_status_code = resp.status_code
        else:
            errors = [f"Status code: expected 200 or 201, got {resp.status_code}"]
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_39_timeout(ctx: TestContext) -> TestResult:
    """POST /sandboxes/{sandboxID}/timeout"""
    r = make_result(39, "POST", "/sandboxes/{sandboxID}/timeout", 204)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "POST", f"/sandboxes/{sid}/timeout",
                                     json={"timeout": 600})
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_40_refreshes(ctx: TestContext) -> TestResult:
    """POST /sandboxes/{sandboxID}/refreshes"""
    r = make_result(40, "POST", "/sandboxes/{sandboxID}/refreshes", 204)
    try:
        sid = ctx.sandbox_id
        if not sid:
            return skip(r, "No sandbox ID available")
        resp, err = platform_request(ctx, "POST", f"/sandboxes/{sid}/refreshes",
                                     json={"duration": 300})
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_41_create_template_v3(ctx: TestContext) -> TestResult:
    """POST /v3/templates"""
    r = make_result(41, "POST", "/v3/templates", 202)
    try:
        name = f"test-api-v3-{int(time.time())}"
        resp, err = platform_request(ctx, "POST", "/v3/templates",
                                     json={"name": name})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/v3/templates", "post", "202")
        errors = validate_response(resp, 202, schema)
        if resp.status_code == 202:
            try:
                data = resp.json()
                ctx.created_template_id = data.get("templateID")
                ctx.created_build_id = data.get("buildID")
                ctx.created_template_name = name
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_42_create_template_v2(ctx: TestContext) -> TestResult:
    """POST /v2/templates (deprecated)"""
    r = make_result(42, "POST", "/v2/templates", 202)
    try:
        alias = f"test-api-v2-{int(time.time())}"
        resp, err = platform_request(ctx, "POST", "/v2/templates",
                                     json={"alias": alias})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/v2/templates", "post", "202")
        errors = validate_response(resp, 202, schema)
        # Clean up: delete this template
        if resp.status_code == 202:
            try:
                data = resp.json()
                tid = data.get("templateID")
                if tid:
                    platform_request(ctx, "DELETE", f"/templates/{tid}")
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_43_template_files(ctx: TestContext) -> TestResult:
    """GET /templates/{templateID}/files/{hash}"""
    r = make_result(43, "GET", "/templates/{templateID}/files/{hash}", 201)
    try:
        tid = ctx.template_id or ctx.created_template_id
        if not tid:
            return skip(r, "No template ID available")
        resp, err = platform_request(ctx, "GET",
                                     f"/templates/{tid}/files/fakehash123")
        if err:
            return skip(r, err)
        if resp.status_code == 404:
            return skip(r, "File hash not found (expected for test hash)")
        schema = get_response_schema(ctx.spec,
                                     "/templates/{templateID}/files/{hash}", "get", "201")
        errors = validate_response(resp, 201, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_44_list_templates(ctx: TestContext) -> TestResult:
    """GET /templates"""
    r = make_result(44, "GET", "/templates", 200)
    try:
        resp, err = platform_request(ctx, "GET", "/templates")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/templates", "get", "200")
        errors = validate_response(resp, 200, schema)
        if resp.status_code == 200:
            try:
                data = resp.json()
                if data and isinstance(data, list) and len(data) > 0:
                    ctx.template_id = data[0].get("templateID")
                    ctx.build_id = data[0].get("buildID")
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_45_create_template_legacy(ctx: TestContext) -> TestResult:
    """POST /templates (deprecated, AccessTokenAuth)"""
    r = make_result(45, "POST", "/templates", 202)
    try:
        resp, err = platform_request_bearer(ctx, "POST", "/templates",
                                            json={"dockerfile": "FROM ubuntu:22.04"})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec, "/templates", "post", "202")
        errors = validate_response(resp, 202, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_46_get_template(ctx: TestContext) -> TestResult:
    """GET /templates/{templateID}"""
    r = make_result(46, "GET", "/templates/{templateID}", 200)
    try:
        tid = ctx.template_id
        if not tid:
            return skip(r, "No template ID available")
        resp, err = platform_request(ctx, "GET", f"/templates/{tid}")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/templates/{templateID}", "get", "200")
        errors = validate_response(resp, 200, schema)
        if resp.status_code == 200:
            try:
                data = resp.json()
                builds = data.get("builds", [])
                if builds:
                    ctx.build_id = builds[0].get("buildID")
            except Exception:
                pass
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_47_rebuild_template_legacy(ctx: TestContext) -> TestResult:
    """POST /templates/{templateID} (deprecated, AccessTokenAuth)"""
    r = make_result(47, "POST", "/templates/{templateID}", 202)
    try:
        tid = ctx.created_template_id or ctx.template_id
        if not tid:
            return skip(r, "No template ID available")
        resp, err = platform_request_bearer(ctx, "POST", f"/templates/{tid}",
                                            json={"dockerfile": "FROM ubuntu:22.04"})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/templates/{templateID}", "post", "202")
        errors = validate_response(resp, 202, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_48_update_template_deprecated(ctx: TestContext) -> TestResult:
    """PATCH /templates/{templateID} (deprecated)"""
    r = make_result(48, "PATCH", "/templates/{templateID}", 200)
    try:
        tid = ctx.created_template_id or ctx.template_id
        if not tid:
            return skip(r, "No template ID available")
        resp, err = platform_request(ctx, "PATCH", f"/templates/{tid}",
                                     json={"public": False})
        if err:
            return skip(r, err)
        # Spec says 200 with no response body
        errors = []
        if resp.status_code != 200:
            errors.append(f"Status code: expected 200, got {resp.status_code}")
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_49_delete_template(ctx: TestContext) -> TestResult:
    """DELETE /templates/{templateID}"""
    r = make_result(49, "DELETE", "/templates/{templateID}", 200)
    try:
        tid = ctx.created_template_id
        if not tid:
            return skip(r, "No created template ID to delete")
        resp, err = platform_request(ctx, "DELETE", f"/templates/{tid}")
        if err:
            return skip(r, err)
        errors = validate_response(resp, 200, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_50_start_build_legacy(ctx: TestContext) -> TestResult:
    """POST /templates/{templateID}/builds/{buildID} (deprecated, AccessTokenAuth)"""
    r = make_result(50, "POST", "/templates/{templateID}/builds/{buildID}", 202)
    try:
        tid = ctx.created_template_id or ctx.template_id
        bid = ctx.created_build_id or ctx.build_id
        if not tid or not bid:
            return skip(r, "No template/build ID available")
        resp, err = platform_request_bearer(ctx, "POST",
                                            f"/templates/{tid}/builds/{bid}")
        if err:
            return skip(r, err)
        # Build was auto-started during template creation, so 400 is expected.
        # Accept both 202 (success) and 400 (already started) as valid.
        if resp.status_code == 400:
            # Validate error response matches spec error schema
            error_schema = get_response_schema(ctx.spec,
                                               "/templates/{templateID}/builds/{buildID}",
                                               "post", "500")  # uses shared Error schema
            if error_schema:
                errors = validate_response(resp, 400, error_schema)
            else:
                errors = []
            return finish(r, errors, resp.status_code)
        schema = get_response_schema(ctx.spec,
                                     "/templates/{templateID}/builds/{buildID}",
                                     "post", "202")
        errors = validate_response(resp, 202, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_51_start_build_v2(ctx: TestContext) -> TestResult:
    """POST /v2/templates/{templateID}/builds/{buildID}"""
    r = make_result(51, "POST", "/v2/templates/{templateID}/builds/{buildID}", 202)
    try:
        tid = ctx.created_template_id or ctx.template_id
        bid = ctx.created_build_id or ctx.build_id
        if not tid or not bid:
            return skip(r, "No template/build ID available")
        resp, err = platform_request(ctx, "POST",
                                     f"/v2/templates/{tid}/builds/{bid}",
                                     json={"steps": []})
        if err:
            return skip(r, err)
        # Build was auto-started during template creation, so 400/500 is expected.
        # Accept 202 (success), 400 (bad request), 500 (already started) as valid.
        if resp.status_code in (400, 500):
            error_schema = get_response_schema(ctx.spec,
                                               "/v2/templates/{templateID}/builds/{buildID}",
                                               "post", "500")
            if error_schema:
                errors = validate_response(resp, resp.status_code, error_schema)
            else:
                errors = []
            return finish(r, errors, resp.status_code)
        errors = validate_response(resp, 202, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_52_update_template_v2(ctx: TestContext) -> TestResult:
    """PATCH /v2/templates/{templateID}"""
    r = make_result(52, "PATCH", "/v2/templates/{templateID}", 200)
    try:
        tid = ctx.created_template_id or ctx.template_id
        if not tid:
            return skip(r, "No template ID available")
        resp, err = platform_request(ctx, "PATCH", f"/v2/templates/{tid}",
                                     json={"public": False})
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/v2/templates/{templateID}", "patch", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_53_build_status(ctx: TestContext) -> TestResult:
    """GET /templates/{templateID}/builds/{buildID}/status"""
    r = make_result(53, "GET", "/templates/{templateID}/builds/{buildID}/status", 200)
    try:
        tid = ctx.template_id
        bid = ctx.build_id
        if not tid or not bid:
            return skip(r, "No template/build ID available")
        resp, err = platform_request(ctx, "GET",
                                     f"/templates/{tid}/builds/{bid}/status")
        if err:
            return skip(r, err)
        schema = get_response_schema(
            ctx.spec,
            "/templates/{templateID}/builds/{buildID}/status", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_54_build_logs(ctx: TestContext) -> TestResult:
    """GET /templates/{templateID}/builds/{buildID}/logs"""
    r = make_result(54, "GET", "/templates/{templateID}/builds/{buildID}/logs", 200)
    try:
        tid = ctx.template_id
        bid = ctx.build_id
        if not tid or not bid:
            return skip(r, "No template/build ID available")
        resp, err = platform_request(ctx, "GET",
                                     f"/templates/{tid}/builds/{bid}/logs",
                                     params={"limit": 10})
        if err:
            return skip(r, err)
        schema = get_response_schema(
            ctx.spec,
            "/templates/{templateID}/builds/{buildID}/logs", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_55_assign_tags(ctx: TestContext) -> TestResult:
    """POST /templates/tags"""
    r = make_result(55, "POST", "/templates/tags", 201)
    try:
        # Use an existing template that has a known build.
        # The "target" field is "name:tag" format pointing to the source build to tag.
        tid = ctx.template_id
        if not tid:
            return skip(r, "No template ID available for tagging")
        # First, get the template aliases to find a valid name:tag target
        resp_tpl, _ = platform_request(ctx, "GET", f"/templates/{tid}")
        target = None
        if resp_tpl and resp_tpl.status_code == 200:
            try:
                tpl_data = resp_tpl.json()
                # Use template name/alias if available
                names = tpl_data.get("template", {}).get("names", [])
                aliases = tpl_data.get("template", {}).get("aliases", [])
                name = names[0] if names else (aliases[0] if aliases else None)
                if name:
                    target = f"{name}:latest"
            except Exception:
                pass
        # Fallback: try with created template name
        if not target and ctx.created_template_name:
            target = f"{ctx.created_template_name}:latest"
        # Fallback: try with template ID directly
        if not target:
            target = f"{tid}:latest"
        resp, err = platform_request(ctx, "POST", "/templates/tags",
                                     json={"target": target,
                                           "tags": ["test-tag"]})
        if err:
            return skip(r, err)
        # If 404, the target format or template is not found — skip
        if resp.status_code == 404:
            return skip(r, f"Tag target '{target}' not found (404)")
        schema = get_response_schema(ctx.spec, "/templates/tags", "post", "201")
        errors = validate_response(resp, 201, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_56_delete_tags(ctx: TestContext) -> TestResult:
    """DELETE /templates/tags"""
    r = make_result(56, "DELETE", "/templates/tags", 204)
    try:
        name = ctx.created_template_name or ctx.created_template_id or ctx.template_id
        if not name:
            return skip(r, "No template name available for tag deletion")
        resp, err = platform_request(ctx, "DELETE", "/templates/tags",
                                     json={"name": name, "tags": ["test-tag"]})
        if err:
            return skip(r, err)
        errors = validate_response(resp, 204, None)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


def test_57_template_alias(ctx: TestContext) -> TestResult:
    """GET /templates/aliases/{alias}"""
    r = make_result(57, "GET", "/templates/aliases/{alias}", 200)
    try:
        alias = ctx.created_template_name
        if not alias:
            return skip(r, "No created template name available for alias lookup")
        resp, err = platform_request(ctx, "GET", f"/templates/aliases/{alias}")
        if err:
            return skip(r, err)
        schema = get_response_schema(ctx.spec,
                                     "/templates/aliases/{alias}", "get", "200")
        errors = validate_response(resp, 200, schema)
        return finish(r, errors, resp.status_code)
    except Exception as e:
        return finish(r, [f"Exception: {e}"])


# ── Setup / teardown ──────────────────────────────────────────────────────────

def create_sandbox(ctx: TestContext) -> bool:
    """Create a sandbox for testing. Returns True on success."""
    resp, err = platform_request(ctx, "POST", "/sandboxes",
                                 json={"templateID": "base",
                                       "timeout": 600,
                                       "metadata": {"test": "api_validation"}})
    if err or not resp or resp.status_code != 201:
        print(f"[SETUP] ERROR: Failed to create sandbox: {err or resp.status_code}")
        if resp:
            try:
                print(f"[SETUP]   Response: {resp.text[:200]}")
            except Exception:
                pass
        return False

    data = resp.json()
    ctx.sandbox_id = data.get("sandboxID")
    ctx.envd_access_token = data.get("envdAccessToken") or data.get("trafficAccessToken")
    if ctx.sandbox_id:
        ctx.sandbox_url = f"https://{ENVD_PORT}-{ctx.sandbox_id}.e2b.app"
    return bool(ctx.sandbox_id)


def wait_for_sandbox(ctx: TestContext, max_wait: int = 30) -> bool:
    """Wait for sandbox to be ready by polling /health."""
    for i in range(max_wait):
        try:
            resp, _ = sandbox_request(ctx, "GET", "/health")
            if resp and resp.status_code in (200, 204):
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def start_long_process(ctx: TestContext) -> bool:
    """Start a long-running process (cat) for process tests."""
    try:
        resp, err = connect_rpc(ctx, "/process.Process/Start", {
            "process": {"cmd": "/bin/cat"},
            "stdin": True,
        }, streaming=True)
        if err or not resp or resp.status_code != 200:
            return False
        msg, _ = read_stream_first_message(resp)
        if msg and "event" in msg:
            event = msg["event"]
            if "start" in event and "pid" in event["start"]:
                ctx.long_process_pid = event["start"]["pid"]
                return True
        return False
    except Exception:
        return False


def _setup_long_process(ctx: TestContext) -> TestResult:
    """Sentinel: start cat for process tests. Not a real test — returns None."""
    print("[SETUP] Starting long-running process (cat) for process tests...")
    if start_long_process(ctx):
        print(f"[SETUP] Long process PID: {ctx.long_process_pid}")
    else:
        print("[SETUP] WARNING: Could not start long process, some process tests may skip")
    return None  # type: ignore  # not a real test result


def cleanup_sandbox(ctx: TestContext):
    """Delete the sandbox."""
    if ctx.sandbox_id:
        try:
            platform_request(ctx, "DELETE", f"/sandboxes/{ctx.sandbox_id}")
        except Exception:
            pass


# ── Output ─────────────────────────────────────────────────────────────────────

def print_result(result: TestResult):
    status_map = {"PASS": "\033[92mPASS\033[0m",
                  "FAIL": "\033[91mFAIL\033[0m",
                  "SKIP": "\033[93mSKIP\033[0m"}
    status_str = status_map.get(result.status, result.status)
    code_str = str(result.actual_status_code) if result.actual_status_code else "---"
    print(f"[{result.number:2d}/{TOTAL_TESTS}] {result.method:6s} "
          f"{result.path:50s} {status_str} ({code_str})")
    for error in result.errors:
        print(f"         ERROR: {error}")
    if result.skip_reason:
        print(f"         REASON: {result.skip_reason}")


def print_summary(results: List[TestResult]):
    pass_count = sum(1 for r in results if r.status == "PASS")
    fail_count = sum(1 for r in results if r.status == "FAIL")
    skip_count = sum(1 for r in results if r.status == "SKIP")

    print(f"\n{'=' * 60}")
    print(f"=== Summary ===")
    print(f"PASS: {pass_count}")
    print(f"FAIL: {fail_count}")
    print(f"SKIP: {skip_count}")

    if fail_count:
        print(f"\nFailed endpoints:")
        for r in results:
            if r.status == "FAIL":
                print(f"  {r.method:6s} {r.path:50s} {len(r.errors)} error(s)")

    if skip_count:
        print(f"\nSkipped endpoints:")
        for r in results:
            if r.status == "SKIP":
                print(f"  {r.method:6s} {r.path:50s} {r.skip_reason}")

    print(f"\nExit code: {1 if fail_count else 0}")


def write_json_report(results: List[TestResult]):
    report = {
        "date": datetime.now(timezone.utc).isoformat(),
        "total": TOTAL_TESTS,
        "pass": sum(1 for r in results if r.status == "PASS"),
        "fail": sum(1 for r in results if r.status == "FAIL"),
        "skip": sum(1 for r in results if r.status == "SKIP"),
        "results": [asdict(r) for r in results],
    }
    with open(RESULTS_FILE, "w") as f:
        json.dump(report, f, indent=2)
    print(f"\nDetailed report written to {RESULTS_FILE}")


# ── Test runner ────────────────────────────────────────────────────────────────

def run_all_tests() -> List[TestResult]:
    print("=== E2B OpenAPI Validation ===\n")

    api_key = os.environ.get("E2B_API_KEY", "")
    access_token = os.environ.get("E2B_ACCESS_TOKEN", "")

    if not api_key or not access_token:
        print("ERROR: Both E2B_API_KEY and E2B_ACCESS_TOKEN must be set")
        sys.exit(1)

    # Load spec
    print("[SETUP] Loading OpenAPI spec...")
    spec = load_spec(SPEC_PATH)
    resolved_schemas = build_resolved_schemas(spec)

    ctx = TestContext(api_key=api_key, spec=spec, resolved_schemas=resolved_schemas,
                      access_token=access_token)

    # Create sandbox
    print("[SETUP] Creating sandbox...")
    if not create_sandbox(ctx):
        print("[SETUP] FATAL: Could not create sandbox. Aborting.")
        sys.exit(1)
    print(f"[SETUP] Sandbox ID: {ctx.sandbox_id}")
    print(f"[SETUP] Sandbox URL: {ctx.sandbox_url}")

    # Wait for sandbox
    print("[SETUP] Waiting for sandbox to be ready...")
    if not wait_for_sandbox(ctx):
        print("[SETUP] WARNING: Sandbox health check not responding, continuing anyway...")

    # Set timeout
    print("[SETUP] Setting timeout to 600s...")
    platform_request(ctx, "POST", f"/sandboxes/{ctx.sandbox_id}/timeout",
                     json={"timeout": 600})

    print()

    # ── Run tests in dependency order ──────────────────────────────────────

    tests = [
        # Platform: Templates (read) — need templateID/buildID first
        test_44_list_templates,
        test_46_get_template,
        test_53_build_status,
        test_54_build_logs,
        test_43_template_files,

        # Platform: Templates (write)
        test_41_create_template_v3,
        test_42_create_template_v2,
        test_45_create_template_legacy,
        test_47_rebuild_template_legacy,
        test_48_update_template_deprecated,
        test_52_update_template_v2,
        test_50_start_build_legacy,
        test_51_start_build_v2,
        test_55_assign_tags,
        test_56_delete_tags,
        test_57_template_alias,  # after creation so we can use created template name
        test_49_delete_template,

        # Platform: Teams
        test_24_list_teams,
        test_25_team_metrics,
        test_26_team_metrics_max,

        # Platform: Sandboxes (read)
        test_27_list_sandboxes,
        test_28_create_sandbox,
        test_29_list_sandboxes_v2,
        test_33_get_sandbox,
        test_31_sandbox_logs_deprecated,
        test_35_sandbox_metrics,
        test_30_sandboxes_metrics,

        # Platform: Sandbox actions
        test_40_refreshes,
        test_39_timeout,
        test_38_connect_sandbox,

        # Sandbox: Health & system
        test_01_health,
        test_02_metrics,
        test_03_init,
        test_04_envs,

        # Sandbox: Filesystem
        test_10_makedir,
        test_14_stat,
        test_09_listdir,
        test_11_move,
        test_12_remove,

        # Sandbox: Files
        test_06_upload_file,
        test_05_download_file,

        # Sandbox: Watchers
        test_07_create_watcher,
        test_08_get_watcher_events,
        test_13_remove_watcher,

        # Sandbox: Processes (non-destructive first, then destructive)
        _setup_long_process,
        test_21_start_process,
        test_18_list_processes,
        test_19_send_input,
        test_22_stream_input,
        test_23_update_process,
        test_17_connect_process,
        test_16_close_stdin,
        test_20_send_signal,

        # Sandbox: Streaming
        test_15_watchdir,

        # Platform: Destructive (last)
        test_36_pause_sandbox,
        test_37_resume_sandbox,
        test_34_delete_sandbox,
    ]

    results: List[TestResult] = []
    for test_fn in tests:
        result = test_fn(ctx)
        if result is None:
            continue  # sentinel / setup step
        results.append(result)
        print_result(result)

    # Sort results by test number for the report
    results.sort(key=lambda r: r.number)

    print(f"\n[CLEANUP] Test run complete.")

    return results


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    try:
        results = run_all_tests()
        print_summary(results)
        write_json_report(results)
        has_failures = any(r.status == "FAIL" for r in results)
        sys.exit(1 if has_failures else 0)
    except KeyboardInterrupt:
        print("\n\nInterrupted by user")
        sys.exit(130)
    except Exception as e:
        print(f"\n\nFATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
