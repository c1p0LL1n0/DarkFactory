"""The HTTP layer of the Exposure stage-1 service.

A request is checked in the spec's order (§4): the token, what the caller may do, the
ids in the path, the body, a repeated key (§12), stale_time (§3), then the state the
request needs. The first failure is the response. Every state-changing response is
durable (flushed to SQLite) before it is sent, so every response stays true across a
restart that gives the process no chance to shut down.
"""

from __future__ import annotations

import json
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .dashboard import DASHBOARD_HTML
from .model import ApiError, Model, is_id, FEED, SCANNER, OPS
from .versions import ECOSYSTEMS

MAX_BODY = 128 * 1024 * 1024      # generous: an export of the largest quarter is well below
INTEGER_RE = re.compile(r"[0-9]+")
TEAM_PREFIX = "team:"


def canonical(obj) -> str:
    """A strict canonical form of a parsed JSON body, for the §12 body comparison."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def error_body(exc: ApiError) -> dict:
    return {"error": {"code": exc.code, "message": exc.message}}


class Handler(BaseHTTPRequestHandler):
    """One request per call; all model access happens under the server's lock."""

    protocol_version = "HTTP/1.1"
    server_version = "exposure-stage1"
    sys_version = ""
    timeout = 30                 # a stalled client must not hold a thread forever
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):  # keep the service quiet
        pass

    def handle(self):
        try:
            super().handle()
        except (OSError, TimeoutError):
            pass                 # a disconnected or timed-out client is not an error

    # ---- verbs ---------------------------------------------------------------------------

    def do_GET(self):
        self._run("GET")

    def do_HEAD(self):
        self._run("HEAD")

    def do_POST(self):
        self._run("POST")

    def _run(self, method: str) -> None:
        kind = "json"
        try:
            result = self._process(method)
            if len(result) == 3:
                status, payload, kind = result
            else:
                status, payload = result
        except ApiError as exc:
            status, payload = exc.status, error_body(exc)
        except Exception:        # never leak a traceback, never hang the connection
            traceback.print_exc()
            status, payload = 500, {"error": {"code": "internal_error",
                                              "message": "the service failed to handle this"}}
        try:
            self._send(status, payload, head=method == "HEAD", kind=kind)
        except OSError:
            pass                 # the client went away mid-response

    # ---- request processing ----------------------------------------------------------------

    def _process(self, method: str):
        split = urlsplit(self.path)
        path = split.path
        segments = path.split("/")[1:]
        raw_body = self._read_body() if method == "POST" else None

        # Route matching: unknown paths are 404; a known path with a wrong verb is 405.
        route = _match(method if method != "HEAD" else "GET", segments)
        if route is None:
            route = _match("GET", segments) or _match("POST", segments)
            if route is not None:
                raise ApiError(405, "method_not_allowed", f"{method} is not allowed here")
            raise ApiError(404, "not_found", f"no route for {path}")
        name, params = route

        if name == "health":
            return 200, {"status": "ok"}

        if name == "dashboard":
            return 200, DASHBOARD_HTML, "html"

        if name in ("reset", "export", "import"):
            return self._test_endpoint(name, raw_body)

        # Every other endpoint needs a known token (§5).
        caller = self._caller()

        if name in ("releases", "advisories", "advisories_exploited", "advisories_amendments",
                    "advisories_withdrawal", "acceptances", "scans", "changes",
                    "tokens", "plans", "yanks", "freezes"):
            return self._idempotent_post(name, caller, params, raw_body)

        # Reads.
        if name == "deployment_get":
            self._require(caller, ("ops", "team"))
            query = parse_qs(split.query, keep_blank_values=True)
            with self.server.lock:
                dep = self.server.model.deployments.get(params["deployment_id"])
                if dep is None:
                    raise ApiError(404, "not_found",
                                   f"unknown deployment {params['deployment_id']}")
                if caller.startswith(TEAM_PREFIX) and \
                        dep["team_id"] != caller[len(TEAM_PREFIX):]:
                    raise ApiError(404, "not_found",
                                   f"unknown deployment {params['deployment_id']}")
                as_of = self._as_of(self.server.model, query.get("as_of", [None])[0])
                row = self.server.model.deployment_at(params["deployment_id"], as_of) \
                    if as_of is not None else self.server.model.deployment_row(dep)
            return 200, {"deployment": row}

        if name == "exposures":
            self._require(caller, ("ops", "team"))
            return 200, self._list_exposures(caller, parse_qs(split.query,
                                                              keep_blank_values=True))

        if name == "summary":
            self._require(caller, ("ops",))
            query = parse_qs(split.query, keep_blank_values=True)
            with self.server.lock:
                as_of = self._as_of(self.server.model, query.get("as_of", [None])[0])
                known = self._known(self.server.model, query.get("known", [None])[0], as_of)
                summary = self.server.model.get_summary(as_of, known)
            return 200, summary

        if name == "advisory_get":
            self._require(caller, ("ops",))
            with self.server.lock:
                advisory = self.server.model.advisories.get(params["advisory_id"])
                if advisory is None:
                    raise ApiError(404, "not_found",
                                   f"unknown advisory {params['advisory_id']}")
                row = self.server.model.advisory_row(advisory)
            return 200, {"advisory": row}

        raise ApiError(500, "internal_error", "unhandled route")  # pragma: no cover

    # ---- auth ------------------------------------------------------------------------------

    def _caller(self) -> str:
        header = self.headers.get("Authorization")
        if header is None:
            raise ApiError(401, "unauthenticated", "this endpoint needs an Authorization header")
        parts = header.split(" ", 1)
        token = parts[1] if len(parts) == 2 and parts[0] == "Bearer" and parts[1] else ""
        with self.server.lock:
            caller = self.server.model.token_caller.get(token) if token else None
        if caller is None:
            raise ApiError(401, "unauthenticated", "unknown token")
        return caller

    @staticmethod
    def _require(caller: str, allowed) -> None:
        for role in allowed:
            if role == "team":
                if caller.startswith(TEAM_PREFIX):
                    return
            elif caller == role:
                return
        raise ApiError(403, "forbidden", "this caller may not make this call")

    # ---- body and idempotency key -----------------------------------------------------------

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if length is not None:
            try:
                size = int(length)
            except ValueError:
                raise ApiError(422, "validation_failed", "malformed Content-Length") from None
            if size < 0:
                raise ApiError(422, "validation_failed", "malformed Content-Length")
            if size > MAX_BODY:
                raise ApiError(422, "validation_failed", "request body is too large")
            raw = self.rfile.read(size)
            if len(raw) < size:
                raise ApiError(422, "validation_failed", "incomplete request body")
            return raw
        if (self.headers.get("Transfer-Encoding") or "").lower().strip() == "chunked":
            return self._read_chunked()
        raise ApiError(422, "validation_failed", "missing request body")

    def _read_chunked(self) -> bytes:
        chunks, total = [], 0
        while True:
            line = self.rfile.readline(1024)
            if not line:
                raise ApiError(422, "validation_failed", "incomplete request body")
            size_text = line.split(b";")[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError:
                raise ApiError(422, "validation_failed", "malformed chunked body") from None
            if size == 0:
                self.rfile.readline(65536)   # the closing CRLF and any trailers
                break
            total += size
            if total > MAX_BODY:
                raise ApiError(422, "validation_failed", "request body is too large")
            chunks.append(self.rfile.read(size))
            self.rfile.read(2)               # the CRLF after each chunk
        return b"".join(chunks)

    def _parse_body(self, raw):
        if raw is None:
            raise ApiError(422, "validation_failed", "missing request body")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(422, "validation_failed", "malformed JSON body") from None

    def _idempotency_key(self) -> str:
        key = self.headers.get("Idempotency-Key")
        if key is None or not 1 <= len(key) <= 200:
            raise ApiError(422, "validation_failed",
                           "an Idempotency-Key header of 1..200 characters is required")
        return key

    # ---- idempotent POSTs (§12) ----------------------------------------------------------------

    def _idempotent_post(self, name: str, caller: str, params: dict, raw_body):
        path = urlsplit(self.path).path
        with self.server.lock:
            model, store = self.server.model, self.server.store
            # What the caller may do, then the ids in the path, then the body, then the key.
            self._post_permission(name, caller)
            self._path_ids(name, model, params)
            body = self._parse_body(raw_body)
            data = self._validate(name, body, model, params)
            key = self._idempotency_key()
            text = canonical(body)
            record = model.idempotency.get((caller, key))
            if record is not None:
                if record["path"] != path or record["body"] != text:
                    raise ApiError(409, "idempotency_key_reuse",
                                   "this key was already used for a different request")
                return record["status"], record["response"]
            try:
                status, payload = self._operate(name, caller, model, params, data)
            except ApiError as exc:
                status, payload = exc.status, error_body(exc)
            model.complete_request(caller, key, path, text, status, payload)
            store.flush(model.journal)
            model.journal = []
            return status, payload

    def _post_permission(self, name: str, caller: str) -> None:
        if name in ("releases", "advisories", "advisories_exploited",
                    "advisories_amendments", "advisories_withdrawal", "yanks"):
            self._require(caller, (FEED,))
        elif name == "scans":
            self._require(caller, (SCANNER,))
        elif name in ("freezes", "acceptances"):
            self._require(caller, ("ops", "team"))
        else:   # changes, tokens, plans
            self._require(caller, (OPS,))

    @staticmethod
    def _path_ids(name: str, model: Model, params: dict) -> None:
        if name in ("scans", "changes"):
            deployment_id = params["deployment_id"]
            if deployment_id not in model.deployments:
                raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
        elif name in ("advisories_exploited", "advisories_amendments",
                      "advisories_withdrawal"):
            advisory_id = params["advisory_id"]
            if advisory_id not in model.advisories:
                raise ApiError(404, "not_found", f"unknown advisory {advisory_id}")

    @staticmethod
    def _validate(name: str, body, model: Model, params: dict):
        if name in ("releases", "yanks"):
            return Model.validate_release(body)
        if name == "advisories":
            return Model.validate_advisory(body)
        if name == "advisories_exploited":
            return Model.validate_exploited(body)
        if name == "advisories_amendments":
            advisory = model.advisories[params["advisory_id"]]
            return Model.validate_amendment(body, advisory["ecosystem"])
        if name == "advisories_withdrawal":
            return Model.validate_withdrawal(body)
        if name == "acceptances":
            return Model.validate_acceptance(body)
        if name == "scans":
            return Model.validate_scan(body)
        if name == "changes":
            return Model.validate_change(body)
        if name == "tokens":
            return Model.validate_token(body)
        if name == "freezes":
            return Model.validate_freeze(body)
        return Model.validate_plan(body)

    @staticmethod
    def _operate(name: str, caller: str, model: Model, params: dict, data: dict):
        if name == "releases":
            return model.op_release(data)
        if name == "advisories":
            return model.op_advisory(data)
        if name == "advisories_exploited":
            return model.op_exploited(params["advisory_id"], data)
        if name == "advisories_amendments":
            return model.op_amendment(params["advisory_id"], data)
        if name == "advisories_withdrawal":
            return model.op_withdrawal(params["advisory_id"], data)
        if name == "acceptances":
            return model.op_acceptance(caller, data)
        if name == "scans":
            return model.op_scan(params["deployment_id"], data)
        if name == "changes":
            return model.op_change(params["deployment_id"], data)
        if name == "tokens":
            return model.op_token(data)
        if name == "yanks":
            return model.op_yank(data)
        if name == "freezes":
            return model.op_freeze(caller, data)
        return model.op_plan(data)

    # ---- _test endpoints -----------------------------------------------------------------------

    def _test_endpoint(self, name: str, raw_body):
        model, store = self.server.model, self.server.store
        if name == "export":
            with self.server.lock:
                document = model.to_document()
            return 200, document
        body = self._parse_body(raw_body)
        with self.server.lock:
            if name == "reset":
                data = Model.validate_reset(body)
                model.apply_reset(data)
            else:
                Model.validate_document(body)
                model.apply_document(body)
            store.flush(model.journal)
            model.journal = []
        return 204, None

    # ---- GET /exposures (§9) ---------------------------------------------------------------------

    def _list_exposures(self, caller: str, query: dict):
        model = self.server.model
        deployment_id = query.get("deployment_id", [None])[0]
        limit_raw = query.get("limit", [None])[0]
        after_raw = query.get("after", [None])[0]
        ecosystem_raw = query.get("ecosystem", [None])[0]
        with self.server.lock:
            if deployment_id is not None:
                dep = model.deployments.get(deployment_id)
                if dep is None:
                    raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
                if caller.startswith(TEAM_PREFIX) and \
                        dep["team_id"] != caller[len(TEAM_PREFIX):]:
                    raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
            limit = 100
            if limit_raw is not None:
                if not INTEGER_RE.fullmatch(limit_raw):
                    raise ApiError(422, "validation_failed", "limit must be an integer")
                limit = int(limit_raw)
                if not 1 <= limit <= 500:
                    raise ApiError(422, "validation_failed", "limit must be from 1 to 500")
            after = None
            if after_raw is not None:
                parts = after_raw.split("/")
                if len(parts) != 2 or not is_id(parts[0]) or not is_id(parts[1]):
                    raise ApiError(422, "validation_failed",
                                   "after must be two ids joined by /")
                after = (parts[0], parts[1])
            ecosystem = None
            if ecosystem_raw is not None:
                if ecosystem_raw not in ECOSYSTEMS:
                    raise ApiError(422, "validation_failed",
                                   "ecosystem must be plain, wren, heron or crane")
                ecosystem = ecosystem_raw
            as_of = self._as_of(model, query.get("as_of", [None])[0])
            known = self._known(model, query.get("known", [None])[0], as_of)
            return model.list_exposures(caller, deployment_id=deployment_id or None,
                                        ecosystem=ecosystem, limit=limit, after=after,
                                        as_of=as_of, known=known)

    @staticmethod
    def _as_of(model: Model, raw):
        """The as_of query parameter: a day the service can read the past at, or None."""
        if raw is None:
            return None
        if not INTEGER_RE.fullmatch(raw):
            raise ApiError(422, "validation_failed", "as_of must be a day")
        value = int(raw)
        if value > model.max_day or value < model.as_of_floor:
            raise ApiError(422, "validation_failed",
                           f"as_of must be a day from {model.as_of_floor} to {model.max_day}")
        return value

    @staticmethod
    def _known(model: Model, raw, as_of):
        """The known query parameter, validated after as_of as stage 4 requires."""
        if raw is None:
            return None
        if as_of is None or not INTEGER_RE.fullmatch(raw):
            raise ApiError(422, "validation_failed", "known requires as_of and must be a day")
        value = int(raw)
        floor = max(as_of, model.as_of_floor,
                    model.legacy_floor if model.legacy_floor is not None else 0)
        if value < floor or value > model.max_day:
            raise ApiError(422, "validation_failed",
                           f"known must be a day from {floor} to {model.max_day}")
        return value

    # ---- sending -----------------------------------------------------------------------------------

    def _send(self, status: int, payload, head: bool = False, kind: str = "json") -> None:
        if payload is None:
            self.send_response(status)
            self.end_headers()
            return
        if kind == "html":
            body = payload.encode("utf-8")
            content_type = "text/html; charset=utf-8"
        else:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)


def _match(method: str, segments: list):
    """Match a path; returns (route name, params) or None."""
    if method == "GET":
        if segments == ["health"]:
            return "health", {}
        if segments == ["dashboard"]:
            return "dashboard", {}
        if segments == ["exposures"]:
            return "exposures", {}
        if segments == ["summary"]:
            return "summary", {}
        if segments == ["_test", "export"]:
            return "export", {}
        if len(segments) == 2 and segments[0] == "deployments" and segments[1]:
            return "deployment_get", {"deployment_id": segments[1]}
        if len(segments) == 2 and segments[0] == "advisories" and segments[1]:
            return "advisory_get", {"advisory_id": segments[1]}
    if method == "POST":
        if segments == ["_test", "reset"]:
            return "reset", {}
        if segments == ["_test", "import"]:
            return "import", {}
        if segments == ["releases"]:
            return "releases", {}
        if segments == ["plans"]:
            return "plans", {}
        if segments == ["tokens"]:
            return "tokens", {}
        if segments == ["yanks"]:
            return "yanks", {}
        if segments == ["freezes"]:
            return "freezes", {}
        if segments == ["acceptances"]:
            return "acceptances", {}
        if segments == ["advisories"]:
            return "advisories", {}
        if len(segments) == 3 and segments[0] == "advisories" and segments[1] \
                and segments[2] == "exploited":
            return "advisories_exploited", {"advisory_id": segments[1]}
        if len(segments) == 3 and segments[0] == "advisories" and segments[1] \
                and segments[2] == "amendments":
            return "advisories_amendments", {"advisory_id": segments[1]}
        if len(segments) == 3 and segments[0] == "advisories" and segments[1] \
                and segments[2] == "withdrawal":
            return "advisories_withdrawal", {"advisory_id": segments[1]}
        if len(segments) == 3 and segments[0] == "deployments" and segments[1] \
                and segments[2] == "scans":
            return "scans", {"deployment_id": segments[1]}
        if len(segments) == 3 and segments[0] == "deployments" and segments[1] \
                and segments[2] == "changes":
            return "changes", {"deployment_id": segments[1]}
    return None


class Server(ThreadingHTTPServer):
    """The service: one model, one store, one lock guarding both."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, model: Model, store, lock: threading.RLock):
        super().__init__(address, handler)
        self.model = model
        self.store = store
        self.lock = lock