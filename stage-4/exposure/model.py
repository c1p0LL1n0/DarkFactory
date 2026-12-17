"""State and business logic of the Exposure stage-2 service.

Stage 1 continues to apply (its §-references point at stage-1.md), with the stage-2
changes: every package is its ecosystem and name together, each ecosystem orders its
versions its own way, upgrades of one non-plain package to one version share a slot,
the feed can yank a release, a deployment can be frozen, and the service can take over
the state of a stage-1 service.

The model holds the whole service state in memory and records every change as a
journal operation; the store flushes the journal to SQLite in one transaction so a
committed response is durable before it is sent. Days are integers taken from requests
only; all version arithmetic is exact and in the ecosystem's order.
"""

from __future__ import annotations

import copy
import re

from . import versions
from .versions import ECOSYSTEMS, NotAVersion, is_version, order

FORMAT1 = "exposure-stage1-v1"
FORMAT2 = "exposure-stage2-v1"
FORMAT3 = "exposure-stage3-v1"
FORMAT4 = "exposure-stage4-v1"

FEED, SCANNER, OPS = "feed", "scanner", "ops"
TEAM_PREFIX = "team:"

PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class ApiError(Exception):
    """An error with the status and code the spec names for it."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def is_name(text) -> bool:
    return isinstance(text, str) and PACKAGE_RE.fullmatch(text) is not None


def is_id(text) -> bool:
    return isinstance(text, str) and ID_RE.fullmatch(text) is not None


def is_int(value) -> bool:
    """A JSON integer: never a bool, never a float."""
    return type(value) is int


def fix_days(severity: int) -> int:
    """Days from opening to fix-by, by severity band (stage-1 §9)."""
    if severity >= 90:
        return 7
    if severity >= 70:
        return 30
    if severity >= 40:
        return 90
    return 180


def weight(criticality: int, severity: int, exploited_day, day: int, fix_by: int) -> int:
    """An open exposure's weight on `day` (stage-1 §11)."""
    value = criticality * severity
    if exploited_day is not None and exploited_day <= day:
        value *= 10
    if day > fix_by:
        value *= 5
    return value


def package_key(ecosystem: str, package: str) -> str:
    return f"{ecosystem}/{package}"


def split_key(key: str) -> tuple:
    ecosystem, _, package = key.partition("/")
    return ecosystem, package


def _bad(where: str, message: str):
    raise ApiError(422, "validation_failed", f"{where}: {message}")


def require_object(obj, allowed, required, where: str) -> None:
    if not isinstance(obj, dict):
        _bad(where, "expected an object")
    for key in obj:
        if key not in allowed:
            _bad(where, f"unexpected field {key!r}")
    for key in required:
        if key not in obj:
            _bad(where, f"missing field {key!r}")


def want_int(obj, key: str, where: str, low=None, high=None) -> int:
    value = obj[key]
    if not is_int(value):
        _bad(where, f"{key} must be an integer")
    if low is not None and value < low:
        _bad(where, f"{key} must be at least {low}")
    if high is not None and value > high:
        _bad(where, f"{key} must be at most {high}")
    return value


def want_ecosystem(obj, where: str) -> str:
    """The optional ecosystem field: plain when absent, 422 for any other value."""
    value = obj.get("ecosystem", "plain")
    if not isinstance(value, str) or value not in ECOSYSTEMS:
        _bad(where, "ecosystem must be plain, wren, heron or crane")
    return value


def want_version(obj, key: str, where: str, ecosystem: str) -> str:
    value = obj[key]
    if not is_version(ecosystem, value):
        _bad(where, f"{key} must be a version of {ecosystem}")
    return value


def want_name(obj, key: str, where: str) -> str:
    value = obj[key]
    if not is_name(value):
        _bad(where, f"{key} must be a package name")
    return value


def want_id(obj, key: str, where: str) -> str:
    value = obj[key]
    if not is_id(value):
        _bad(where, f"{key} must be an id")
    return value


def want_ranges(obj, where: str, ecosystem: str):
    """Validated ranges: the normalized list plus the parsed tuples, in the ecosystem's order."""
    value = obj["ranges"]
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        _bad(where, "ranges must hold 1 to 10 ranges")
    normalized, parsed = [], []
    for index, item in enumerate(value):
        spot = f"{where}.ranges[{index}]"
        require_object(item, {"introduced", "fixed"}, {"introduced", "fixed"}, spot)
        introduced, fixed = item["introduced"], item["fixed"]
        if introduced is not None and not is_version(ecosystem, introduced):
            _bad(spot, f"introduced must be a version of {ecosystem} or null")
        if fixed is not None and not is_version(ecosystem, fixed):
            _bad(spot, f"fixed must be a version of {ecosystem} or null")
        if introduced is not None and fixed is not None \
                and order(ecosystem, introduced) >= order(ecosystem, fixed):
            _bad(spot, "introduced must be older than fixed")
        normalized.append({"introduced": introduced, "fixed": fixed})
        parsed.append((None if introduced is None else order(ecosystem, introduced),
                       None if fixed is None else order(ecosystem, fixed)))
    return normalized, parsed


def want_windows(obj, where: str) -> list:
    value = obj["windows"]
    if not isinstance(value, list) or not value:
        _bad(where, "windows must be a non-empty list")
    seen = set()
    for item in value:
        if not is_int(item) or not 0 <= item <= 6:
            _bad(where, "windows must be integers from 0 to 6")
        if item in seen:
            _bad(where, "windows must be distinct")
        seen.add(item)
    return list(value)


class Model:
    """The whole service state. Mutating methods raise ApiError and never half-apply."""

    def __init__(self):
        self.journal: list = []
        self.clear()

    # ---- state -------------------------------------------------------------------------

    def clear(self) -> None:
        self.max_day = 0
        self.teams: dict = {}                 # team_id -> current token
        self.token_caller: dict = {}          # token -> caller identity
        self.caller_token: dict = {}          # caller identity -> current token
        self.all_tokens: set = set()          # every token any caller holds or has held
        self.deployments: dict = {}           # deployment_id -> record
        # releases: "eco/pkg" -> {order tuple: {"text": str, "day": int}}
        self.releases: dict = {}
        self.rel_sorted: dict = {}            # "eco/pkg" -> [order tuple] ascending
        self.advisories: dict = {}            # advisory_id -> record
        self.advisories_by_pkg: dict = {}     # "eco/pkg" -> [advisory_id]
        self.running_by_pkg: dict = {}        # "eco/pkg" -> {deployment_id}
        self.exposures: dict = {}             # (deployment_id, advisory_id) -> open record
        self.exposure_history: list = []      # closed exposure records
        self.plans: dict = {}                 # day -> plan record
        self.idempotency: dict = {}           # (caller, key) -> completed response record
        self.yanked: dict = {}                # "eco/pkg" -> {order tuple}
        self.yanks: list = []                 # yank records, as released
        self.freezes: dict = {}               # deployment_id -> [{"from", "until", "day"}]
        self.scan_events: list = []
        self.change_events: list = []
        self.token_events: list = []
        # Reads of the past: a baseline snapshot plus an append-only audit trail after it.
        self.baselines: list = []             # [{"day", "deployments", "exposures", "seq"}]
        self.exposure_events: list = []       # open / update / close, in order
        self.as_of_floor = 0                 # the oldest day as_of may read

        # Stage 4: raw events carry their service-acceptance sequence. Timelines retain
        # every exposure interval and its end-of-day versions/via, so late scans can
        # rewrite the past and `known` can replay an acceptance-history prefix.
        self.sequence = 0
        self.request_events: list = []        # every accepted mutation: {day, seq}
        self.advisory_events: list = []       # publish / amend / withdraw moments
        self.exploit_events: list = []        # late exploit reports, with `since`
        self.acceptances: list = []
        self.timelines: dict = {}             # deployment -> running/held/made/via
        self.base_timelines: dict = {}        # imported legacy state at legacy_floor
        self.legacy_floor = None              # no late scan below this after an import

    def _journal(self, *operation) -> None:
        self.journal.append(operation)

    def _baseline(self, day: int) -> None:
        """Snapshot the state as it stands at the end of `day`, for reads of the past."""
        doc = {"day": day,
               "deployments": {deployment_id: {
                   "criticality": record["criticality"],
                   "windows": list(record["windows"]),
                   "running": dict(record["running"]) if record["running"] is not None else None,
                   "last_scan_day": record["last_scan_day"]}
                   for deployment_id, record in self.deployments.items()},
               "exposures": [dict(record, deployment_id=key[0], advisory_id=key[1])
                             for key, record in self.exposures.items()],
               "seq": {"scan": len(self.scan_events),
                       "change": len(self.change_events),
                       "exp": len(self.exposure_events)}}
        self.baselines.append({"day": day,
                               "deployments": doc["deployments"],
                               "exposures": {(record["deployment_id"],
                                              record["advisory_id"]): record
                                             for record in doc["exposures"]},
                               "seq": doc["seq"]})
        self._journal("baseline_put", day, doc)

    def _exposure_event(self, event: dict) -> None:
        self.exposure_events.append(event)
        self._journal("exp_event", event)

    def complete_request(self, caller: str, key: str, path: str, body: str, status: int,
                         response) -> None:
        """Record the completed response of an idempotent request (stage-1 §12)."""
        record = {"caller": caller, "key": key, "path": path, "body": body,
                  "status": status, "response": response}
        self.idempotency[(caller, key)] = record
        self._journal("ido_put", caller, key, record)

    # ---- body validation (stage-1 §3/§4 plus the stage-2 surfaces) ------------------------

    @staticmethod
    def _validate_package_entry(item, where: str) -> dict:
        require_object(item, {"ecosystem", "package", "version"}, {"package", "version"}, where)
        ecosystem = want_ecosystem(item, where)
        return {"ecosystem": ecosystem,
                "package": want_name(item, "package", where),
                "version": want_version(item, "version", where, ecosystem)}

    @staticmethod
    def _validate_range(item, where: str, ecosystem: str) -> dict:
        require_object(item, {"introduced", "fixed"}, {"introduced", "fixed"}, where)
        introduced, fixed = item["introduced"], item["fixed"]
        if introduced is not None and not is_version(ecosystem, introduced):
            _bad(where, f"introduced must be a version of {ecosystem} or null")
        if fixed is not None and not is_version(ecosystem, fixed):
            _bad(where, f"fixed must be a version of {ecosystem} or null")
        if introduced is not None and fixed is not None \
                and order(ecosystem, introduced) >= order(ecosystem, fixed):
            _bad(where, "introduced must be older than fixed")
        return {"introduced": introduced, "fixed": fixed}

    @staticmethod
    def validate_requires(value, where: str, ecosystem: str, package: str) -> list:
        """A release's `requires`: up to 10 requirements on other packages of its ecosystem."""
        if not isinstance(value, list) or len(value) > 10:
            _bad(where, "requires must be a list of at most 10 requirements")
        seen, normalized = set(), []
        for index, item in enumerate(value):
            spot = f"{where}.requires[{index}]"
            require_object(item, {"package", "range"}, {"package", "range"}, spot)
            dep = want_name(item, "package", spot)
            if dep == package:
                _bad(spot, "a requirement names the release's own package")
            if dep in seen:
                _bad(spot, "a package is required more than once")
            seen.add(dep)
            normalized.append({"package": dep,
                               "range": Model._validate_range(item["range"],
                                                              f"{spot}.range", ecosystem)})
        return normalized

    @staticmethod
    def validate_release(body, with_requires: bool = True) -> dict:
        where = "body"
        allowed = {"ecosystem", "package", "version", "day"}
        if with_requires:
            allowed.add("requires")
        require_object(body, allowed, {"package", "version", "day"}, where)
        ecosystem = want_ecosystem(body, where)
        package = want_name(body, "package", where)
        data = {"ecosystem": ecosystem, "package": package,
                "version": want_version(body, "version", where, ecosystem),
                "day": want_int(body, "day", where, low=0)}
        if with_requires:
            data["requires"] = Model.validate_requires(
                body.get("requires", []), where, ecosystem, package)
        return data

    @staticmethod
    def validate_advisory(body) -> dict:
        where = "body"
        require_object(body,
                       {"ecosystem", "advisory_id", "package", "ranges", "severity",
                        "likelihood", "day"},
                       {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
                       where)
        ecosystem = want_ecosystem(body, where)
        normalized, parsed = want_ranges(body, where, ecosystem)
        return {"ecosystem": ecosystem,
                "advisory_id": want_id(body, "advisory_id", where),
                "package": want_name(body, "package", where),
                "ranges": normalized, "ranges_parsed": parsed,
                "severity": want_int(body, "severity", where, low=0, high=100),
                "likelihood": want_int(body, "likelihood", where, low=0, high=1000),
                "day": want_int(body, "day", where, low=0)}

    @staticmethod
    def validate_exploited(body) -> dict:
        where = "body"
        require_object(body, {"day", "since"}, {"day"}, where)
        data = {"day": want_int(body, "day", where, low=0)}
        if "since" in body:
            data["since"] = want_int(body, "since", where, low=0, high=data["day"])
        return data

    @staticmethod
    def validate_amendment(body, ecosystem: str) -> dict:
        where = "body"
        require_object(body, {"day", "ranges", "severity"}, {"day"}, where)
        if "ranges" not in body and "severity" not in body:
            _bad(where, "an amendment needs ranges and/or severity")
        data = {"day": want_int(body, "day", where, low=0)}
        if "ranges" in body:
            data["ranges"], data["ranges_parsed"] = want_ranges(body, where, ecosystem)
        if "severity" in body:
            data["severity"] = want_int(body, "severity", where, low=0, high=100)
        return data

    @staticmethod
    def validate_withdrawal(body) -> dict:
        require_object(body, {"day"}, {"day"}, "body")
        return {"day": want_int(body, "day", "body", low=0)}

    @staticmethod
    def validate_acceptance(body) -> dict:
        where = "body"
        require_object(body, {"deployment_id", "advisory_id", "until", "day"},
                       {"deployment_id", "advisory_id", "until", "day"}, where)
        data = {"deployment_id": want_id(body, "deployment_id", where),
                "advisory_id": want_id(body, "advisory_id", where),
                "day": want_int(body, "day", where, low=0)}
        data["until"] = want_int(body, "until", where, low=data["day"])
        return data

    @staticmethod
    def validate_scan(body) -> dict:
        where = "body"
        require_object(body, {"day", "packages"}, {"day", "packages"}, where)
        day = want_int(body, "day", where, low=0)
        packages = body["packages"]
        if not isinstance(packages, list):
            _bad(where, "packages must be a list")
        seen, normalized = set(), []
        for index, item in enumerate(packages):
            entry = Model._validate_package_entry(item, f"{where}.packages[{index}]")
            key = package_key(entry["ecosystem"], entry["package"])
            if key in seen:
                _bad(where, f"package {key!r} is listed twice")
            seen.add(key)
            normalized.append(entry)
        return {"day": day, "packages": normalized}

    @staticmethod
    def validate_change(body) -> dict:
        where = "body"
        require_object(body, {"day", "criticality", "windows"}, {"day"}, where)
        if "criticality" not in body and "windows" not in body:
            _bad(where, "a change needs criticality and/or windows")
        data = {"day": want_int(body, "day", where, low=0)}
        if "criticality" in body:
            data["criticality"] = want_int(body, "criticality", where, low=1, high=5)
        if "windows" in body:
            data["windows"] = want_windows(body, where)
        return data

    @staticmethod
    def validate_token(body) -> dict:
        where = "body"
        require_object(body, {"role", "team_id", "token", "day"}, {"token", "day"}, where)
        has_role, has_team = "role" in body, "team_id" in body
        if has_role == has_team:
            _bad(where, "name exactly one target: role or team_id")
        token = body["token"]
        if not isinstance(token, str) or not token:
            _bad(where, "token must be a non-empty string")
        data = {"token": token, "day": want_int(body, "day", where, low=0)}
        if has_role:
            role = body["role"]
            if role not in (FEED, SCANNER):
                _bad(where, "role must be feed or scanner")
            data["role"] = role
        else:
            data["team_id"] = want_id(body, "team_id", where)
        return data

    @staticmethod
    def validate_plan(body) -> dict:
        where = "body"
        require_object(body, {"day", "slots"}, {"day", "slots"}, where)
        return {"day": want_int(body, "day", where, low=0),
                "slots": want_int(body, "slots", where, low=0, high=1000)}

    @staticmethod
    def validate_yank(body) -> dict:
        return Model.validate_release(body, with_requires=False)

    @staticmethod
    def validate_freeze(body) -> dict:
        where = "body"
        require_object(body, {"deployment_id", "from", "until", "day"},
                       {"deployment_id", "from", "until", "day"}, where)
        data = {"deployment_id": want_id(body, "deployment_id", where),
                "day": want_int(body, "day", where, low=0)}
        data["from"] = want_int(body, "from", where, low=0)
        if data["from"] < data["day"]:
            _bad(where, "from must be at least day")
        data["until"] = want_int(body, "until", where, low=0)
        if data["until"] < data["from"]:
            _bad(where, "until must be at least from")
        return data

    @staticmethod
    def validate_reset(body) -> dict:
        where = "body"
        require_object(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"},
                       {"teams", "deployments", "feed_token", "scanner_token", "ops_token"}, where)
        teams_value = body["teams"]
        if not isinstance(teams_value, list):
            _bad(where, "teams must be a list")
        teams, team_ids = [], set()
        for index, item in enumerate(teams_value):
            spot = f"{where}.teams[{index}]"
            require_object(item, {"team_id", "token"}, {"team_id", "token"}, spot)
            team_id = want_id(item, "team_id", spot)
            token = item["token"]
            if not isinstance(token, str) or not token:
                _bad(spot, "token must be a non-empty string")
            if team_id in team_ids:
                _bad(where, f"team_id {team_id!r} is repeated")
            team_ids.add(team_id)
            teams.append({"team_id": team_id, "token": token})
        deployments_value = body["deployments"]
        if not isinstance(deployments_value, list):
            _bad(where, "deployments must be a list")
        deployments, deployment_ids = [], set()
        for index, item in enumerate(deployments_value):
            spot = f"{where}.deployments[{index}]"
            require_object(item, {"deployment_id", "team_id", "criticality", "windows"},
                           {"deployment_id", "team_id", "criticality", "windows"}, spot)
            deployment_id = want_id(item, "deployment_id", spot)
            team_id = want_id(item, "team_id", spot)
            if deployment_id in deployment_ids:
                _bad(where, f"deployment_id {deployment_id!r} is repeated")
            deployment_ids.add(deployment_id)
            deployments.append({"deployment_id": deployment_id, "team_id": team_id,
                                "criticality": want_int(item, "criticality", spot, low=1, high=5),
                                "windows": want_windows(item, spot)})
        for deployment in deployments:
            if deployment["team_id"] not in team_ids:
                _bad(where, f"deployment {deployment['deployment_id']!r} names an unknown team")
        tokens = [body["feed_token"], body["scanner_token"], body["ops_token"]]
        tokens += [team["token"] for team in teams]
        for token in tokens:
            if not isinstance(token, str) or not token:
                _bad(where, "feed_token, scanner_token and ops_token must be non-empty strings")
        if len(set(tokens)) != len(tokens):
            _bad(where, "tokens must be unique")
        return {"teams": teams, "deployments": deployments,
                "feed_token": body["feed_token"], "scanner_token": body["scanner_token"],
                "ops_token": body["ops_token"]}

    # ---- rows and records ---------------------------------------------------------------

    def deployment_row(self, dep: dict) -> dict:
        running = dep["running"] or {}
        entries = []
        for key in sorted(running, key=lambda k: split_key(k)):
            ecosystem, package = split_key(key)
            entries.append({"ecosystem": ecosystem, "package": package,
                            "version": running[key]})
        return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
                "criticality": dep["criticality"], "windows": list(dep["windows"]),
                "packages": entries, "last_scan_day": dep["last_scan_day"]}

    def advisory_row(self, advisory: dict) -> dict:
        return {"advisory_id": advisory["advisory_id"], "ecosystem": advisory["ecosystem"],
                "package": advisory["package"], "ranges": advisory["ranges"],
                "severity": advisory["severity"], "likelihood": advisory["likelihood"],
                "published_day": advisory["published_day"],
                "exploited_day": advisory["exploited_day"],
                "amended_day": advisory.get("amended_day"),
                "withdrawn_day": advisory.get("withdrawn_day")}

    def requirements_of(self, key: str, version: str) -> list:
        """What the release of `key` that `version` is the same version as requires."""
        ecosystem = split_key(key)[0]
        release = self.releases.get(key, {}).get(order(ecosystem, version))
        return release["requires"] if release is not None else []

    def via_map(self, running: dict) -> dict:
        """For each running package key, the top-level packages that reach it, as names."""
        edges, required = {}, set()
        for key, version in running.items():
            ecosystem = split_key(key)[0]
            targets = []
            for item in self.requirements_of(key, version):
                dep = package_key(ecosystem, item["package"])
                if dep in running:
                    targets.append(dep)
            edges[key] = targets
            required.update(targets)
        via: dict = {key: set() for key in running}
        for top in sorted(set(running) - required):
            seen, stack = set(), [top]
            while stack:
                key = stack.pop()
                if key not in seen:
                    seen.add(key)
                    via[key].add(split_key(top)[1])
                    stack.extend(edges[key])
        return {key: sorted(names) for key, names in via.items()}

    def exposure_row(self, record: dict, running=None, via=None) -> dict:
        advisory = self.advisories[record["advisory_id"]]
        if via is None:
            key = package_key(record["ecosystem"], record["package"])
            if running is None:
                running = self.deployments[record["deployment_id"]]["running"] or {}
            via = self.via_map(running).get(key, [])
        return {"deployment_id": record["deployment_id"], "advisory_id": record["advisory_id"],
                "ecosystem": record["ecosystem"], "package": record["package"],
                "version": record["version"], "via": via,
                "opened_day": record["opened_day"],
                "fix_by": record["fix_by"],
                "exploited": advisory["exploited_day"] is not None,
                "overdue": self.max_day > record["fix_by"]}

    # ---- common checks ------------------------------------------------------------------

    def _stale(self, day: int) -> None:
        if day < self.max_day:
            raise ApiError(409, "stale_time",
                           f"day {day} is lower than the highest accepted day {self.max_day}")

    def _accept(self, day: int) -> None:
        """Commit one acceptance-order position for a successful mutating request."""
        self.sequence += 1
        event = {"day": day, "seq": self.sequence}
        self.request_events.append(event)
        self._journal("request_event", event)
        self._journal("meta", "sequence", str(self.sequence))
        if day > self.max_day:
            self.max_day = day
            self._journal("meta", "max_day", str(day))

    def _frozen(self, deployment_id: str, day: int) -> bool:
        return any(freeze["from"] <= day <= freeze["until"]
                   for freeze in self.freezes.get(deployment_id, ()))

    def _open_exposure(self, deployment_id: str, advisory: dict, package: str, version: str,
                       day: int) -> None:
        ecosystem = advisory["ecosystem"]
        record = {"deployment_id": deployment_id, "advisory_id": advisory["advisory_id"],
                  "ecosystem": ecosystem, "package": package, "version": version,
                  "opened_day": day,
                  "fix_by": day + fix_days(advisory["severity"])}
        self.exposures[(deployment_id, advisory["advisory_id"])] = record
        self._journal("exp_put", deployment_id, advisory["advisory_id"], record)
        self._exposure_event({"day": day, "kind": "open", "deployment_id": deployment_id,
                              "advisory_id": advisory["advisory_id"],
                              "ecosystem": ecosystem, "package": package,
                              "version": version, "opened_day": day,
                              "fix_by": record["fix_by"]})

    def _close_exposure(self, key, day: int) -> None:
        record = self.exposures.pop(key)
        closed = dict(record)
        closed["closed_day"] = day
        self.exposure_history.append(closed)
        self._journal("exp_del", key[0], key[1])
        self._journal("exp_hist_put", closed)
        self._exposure_event({"day": day, "kind": "close", "deployment_id": key[0],
                              "advisory_id": key[1]})

    # ---- stage-4 exposure timelines ----------------------------------------------------------

    @staticmethod
    def _normalize_timeline(live):
        """Restore held/made record aliases after a JSON round trip."""
        if live is None:
            return None
        made = {record["eid"]: record for record in live.get("made", [])}
        live["held"] = {advisory_id: made[record["eid"]]
                        for advisory_id, record in live.get("held", {}).items()}
        live.setdefault("running", {})
        live.setdefault("via", {})
        return live

    def _covering(self, advisory_id: str, at: tuple, cutoff=None):
        """Ranges and severity at (day, seq), or None before publication/after withdrawal."""
        found = None
        for event in self.advisory_events:
            if event["advisory_id"] != advisory_id or \
                    (cutoff is not None and event["seq"] > cutoff) or \
                    (event["day"], event["seq"]) > at:
                continue
            if event["kind"] == "withdraw":
                found = None
            else:
                found = (event["ranges"], event["severity"])
        return found

    def _severity_on(self, advisory_id: str, day: int, cutoff=None) -> int:
        severity = self.advisories[advisory_id]["severity"]
        for event in self.advisory_events:
            if event["advisory_id"] == advisory_id and event["kind"] != "withdraw" \
                    and event["day"] <= day and (cutoff is None or event["seq"] <= cutoff):
                severity = event["severity"]
        return severity

    def _exploited_on(self, advisory_id: str, cutoff=None):
        found = None
        for event in self.exploit_events:
            if event["advisory_id"] == advisory_id and \
                    (cutoff is None or event["seq"] <= cutoff):
                found = event["exploited_day"]
        return found

    def _accepted_until(self, deployment_id: str, advisory_id: str, day: int, cutoff=None):
        return max((record["until"] for record in self.acceptances
                    if record["deployment_id"] == deployment_id
                    and record["advisory_id"] == advisory_id
                    and record["from"] <= day <= record["until"]
                    and (cutoff is None or record["seq"] <= cutoff)), default=None)

    def accepted_until(self, deployment_id: str, advisory_id: str, day: int):
        return self._accepted_until(deployment_id, advisory_id, day)

    def _apply_moment(self, timelines: dict, deployment_id: str, day: int, seq: int,
                      running=None, advisory_id=None, cutoff=None) -> None:
        """Apply one scan or advisory moment, in the same way as the stage-4 world."""
        live = timelines.get(deployment_id)
        if running is not None:
            if live is None:
                live = {"running": {}, "held": {}, "made": [], "via": {}}
                timelines[deployment_id] = live
            live["running"] = dict(running)
            live["via"] = self.via_map(live["running"])
            check = {a for key in running for a in self.advisories_by_pkg.get(key, ())}
            check |= set(live["held"])
        else:
            if live is None:
                return
            check = {advisory_id}
        for changed in sorted(check):
            advisory = self.advisories[changed]
            key = package_key(advisory["ecosystem"], advisory["package"])
            version = live["running"].get(key)
            covering = self._covering(changed, (day, seq), cutoff)
            record = live["held"].get(changed)
            parsed = None if covering is None else versions.parse_ranges(
                advisory["ecosystem"], covering[0])
            held = version is not None and covering is not None and versions.inside(
                advisory["ecosystem"], version, parsed)
            if not held:
                if record is not None:
                    record["closed_day"] = day
                    del live["held"][changed]
                continue
            if record is None:
                record = {"eid": len(live["made"]) + 1, "advisory_id": changed,
                          "key": key, "opened_day": day, "closed_day": None,
                          "changes": []}
                live["held"][changed] = record
                live["made"].append(record)
            change = [day, version, list(live["via"].get(key, []))]
            if record["changes"] and record["changes"][-1][0] == day:
                record["changes"].pop()
            if not record["changes"] or record["changes"][-1][1:] != change[1:]:
                record["changes"].append(change)

    def _replay_deployment(self, deployment_id: str, cutoff: int, upto=None):
        """Rebuild one deployment from its imported base and an accepted event prefix."""
        live = self.base_timelines.get(deployment_id) if self.legacy_floor is not None else None
        live = copy.deepcopy(live)
        self._normalize_timeline(live)
        ran = {record["key"] for record in
               (live.get("made", []) if live is not None else [])}
        for event in self.scan_events:
            if event["deployment_id"] == deployment_id:
                ran.update(package_key(item["ecosystem"], item["package"])
                           for item in event["packages"])
        moments = []
        for event in self.scan_events:
            if event["deployment_id"] != deployment_id or event["seq"] <= 0 \
                    or event["seq"] > cutoff or (upto is not None and event["day"] > upto):
                continue
            running = {package_key(item["ecosystem"], item["package"]): item["version"]
                       for item in event["packages"]}
            moments.append((event["day"], event["seq"], running, None))
        advisory_ids = {advisory_id for key in ran
                        for advisory_id in self.advisories_by_pkg.get(key, ())}
        for event in self.advisory_events:
            if event["advisory_id"] not in advisory_ids or event["seq"] <= 0 \
                    or event["seq"] > cutoff or (upto is not None and event["day"] > upto):
                continue
            moments.append((event["day"], event["seq"], None, event["advisory_id"]))
        holder = {deployment_id: live} if live is not None else {}
        for day, seq, running, advisory_id in sorted(moments, key=lambda item: item[:2]):
            self._apply_moment(holder, deployment_id, day, seq,
                               running, advisory_id, cutoff)
        return holder.get(deployment_id)

    def _known_cutoff(self, known: int) -> int:
        for event in self.request_events:
            if event["day"] > known:
                return event["seq"] - 1
        return self.sequence

    def _timelines_at(self, day: int, cutoff=None):
        if cutoff is None or cutoff == self.sequence:
            return self.timelines
        if self.legacy_floor is not None and day < self.legacy_floor:
            return self.base_timelines
        return {deployment_id: live for deployment_id in self.deployments
                if (live := self._replay_deployment(deployment_id, cutoff, day)) is not None}

    def _sync_deployment(self, deployment_id: str, persist=True) -> None:
        """Synchronize the legacy current-exposure index and deployment row from a timeline."""
        live = self.timelines.get(deployment_id)
        dep = self.deployments[deployment_id]
        old_running = dep["running"] or {}
        for key in old_running:
            holders = self.running_by_pkg.get(key)
            if holders is not None:
                holders.discard(deployment_id)
        dep["running"] = dict(live["running"]) if live is not None else None
        scans = [event["day"] for event in self.scan_events
                 if event["deployment_id"] == deployment_id]
        dep["last_scan_day"] = max(scans) if scans else None
        for key in dep["running"] or {}:
            self.running_by_pkg.setdefault(key, set()).add(deployment_id)
        for key in [key for key in self.exposures if key[0] == deployment_id]:
            del self.exposures[key]
        self.exposure_history = [record for record in self.exposure_history
                                 if record["deployment_id"] != deployment_id]
        if live is not None:
            for record in live["made"]:
                last = record["changes"][-1]
                advisory_id = record["advisory_id"]
                ecosystem, package = split_key(record["key"])
                converted = {"deployment_id": deployment_id, "advisory_id": advisory_id,
                             "ecosystem": ecosystem, "package": package,
                             "version": last[1], "opened_day": record["opened_day"],
                             "fix_by": record["opened_day"] + fix_days(
                                 self._severity_on(advisory_id, self.max_day))}
                if record["closed_day"] is not None:
                    converted["closed_day"] = record["closed_day"]
                    self.exposure_history.append(converted)
                else:
                    self.exposures[(deployment_id, advisory_id)] = converted
        if persist:
            self._journal("dep_put", deployment_id, dep)
            self._journal("timeline_put", deployment_id, live)

    def exposure_rows(self, day: int, known=None) -> list:
        """Every open exposure at end of `day`, optionally in a `known` history prefix."""
        cutoff = self._known_cutoff(known) if known is not None else None
        timelines = self._timelines_at(day, cutoff)
        rows = []
        for deployment_id in sorted(self.deployments):
            live = timelines.get(deployment_id)
            if live is None:
                continue
            for record in live["made"]:
                if record["opened_day"] > day or \
                        (record["closed_day"] is not None and record["closed_day"] <= day):
                    continue
                changes = [change for change in record["changes"] if change[0] <= day]
                if not changes:
                    continue
                _, version, via = changes[-1]
                advisory_id = record["advisory_id"]
                ecosystem, package = split_key(record["key"])
                severity = self._severity_on(advisory_id, day, cutoff)
                due = record["opened_day"] + fix_days(severity)
                until = self._accepted_until(deployment_id, advisory_id, day, cutoff)
                exploited_day = self._exploited_on(advisory_id, cutoff)
                rows.append({"deployment_id": deployment_id, "advisory_id": advisory_id,
                             "ecosystem": ecosystem, "package": package,
                             "version": version, "via": list(via),
                             "opened_day": record["opened_day"], "fix_by": due,
                             "exploited": exploited_day is not None and exploited_day <= day,
                             "overdue": day > due and until is None,
                             "accepted_until": until})
        return sorted(rows, key=lambda row: (row["deployment_id"], row["advisory_id"]))

    def deployment_state_at(self, day: int) -> dict:
        baseline = None
        for candidate in self.baselines:
            if candidate["day"] <= day:
                baseline = candidate
            else:
                break
        if baseline is None:
            raise ApiError(422, "validation_failed", "as_of is older than the imported state")
        views = {deployment_id: {"criticality": record["criticality"],
                                 "windows": list(record["windows"]),
                                 "running": dict(record["running"])
                                 if record["running"] is not None else None,
                                 "last_scan_day": record["last_scan_day"]}
                 for deployment_id, record in baseline["deployments"].items()}
        seq = baseline["seq"]
        scans = sorted(self.scan_events[seq["scan"]:],
                       key=lambda event: (event["day"], event.get("seq", 0)))
        for event in scans:
            if event["day"] > day:
                continue
            view = views[event["deployment_id"]]
            view["running"] = {package_key(item["ecosystem"], item["package"]): item["version"]
                               for item in event["packages"]}
            view["last_scan_day"] = event["day"]
        changes = sorted(self.change_events[seq["change"]:],
                         key=lambda event: (event["day"], event.get("seq", 0)))
        for event in changes:
            if event["day"] > day:
                continue
            view = views[event["deployment_id"]]
            if "criticality" in event:
                view["criticality"] = event["criticality"]
            if "windows" in event:
                view["windows"] = list(event["windows"])
        return views

    # ---- mutating operations ---------------------------------------------------------------

    def op_release(self, data: dict):
        self._stale(data["day"])
        ecosystem, package = data["ecosystem"], data["package"]
        key = package_key(ecosystem, package)
        at = order(ecosystem, data["version"])
        if at in self.releases.get(key, {}):
            raise ApiError(409, "already_released",
                           f"{key} {data['version']} is already released")
        self.releases.setdefault(key, {})[at] = {"text": data["version"],
                                                "day": data["day"],
                                                "requires": [dict(item) for item in
                                                             data["requires"]]}
        self.rel_sorted.setdefault(key, []).append(at)
        self.rel_sorted[key].sort()
        self._journal("release_put", ecosystem, package, data["version"], data["day"],
                      data["requires"])
        self._accept(data["day"])
        return 201, {"release": {"ecosystem": ecosystem, "package": package,
                                 "version": data["version"], "day": data["day"],
                                 "requires": data["requires"]}}

    def op_advisory(self, data: dict):
        self._stale(data["day"])
        advisory_id = data["advisory_id"]
        if advisory_id in self.advisories:
            raise ApiError(409, "already_exists", f"advisory {advisory_id} already exists")
        advisory = {"advisory_id": advisory_id, "ecosystem": data["ecosystem"],
                    "package": data["package"], "ranges": data["ranges"],
                    "ranges_parsed": data["ranges_parsed"], "severity": data["severity"],
                    "likelihood": data["likelihood"], "published_day": data["day"],
                    "exploited_day": None, "amended_day": None, "withdrawn_day": None}
        self.advisories[advisory_id] = advisory
        key = package_key(data["ecosystem"], data["package"])
        self.advisories_by_pkg.setdefault(key, []).append(advisory_id)
        self._journal("adv_put", advisory_id, advisory)
        event = {"advisory_id": advisory_id, "kind": "publish", "day": data["day"],
                 "seq": self.sequence + 1, "ranges": data["ranges"],
                 "severity": data["severity"]}
        self.advisory_events.append(event)
        self._journal("advisory_event", event)
        for deployment_id, live in self.timelines.items():
            if key in live["running"]:
                self._apply_moment(self.timelines, deployment_id, data["day"], event["seq"],
                                   advisory_id=advisory_id)
        self._accept(data["day"])
        for deployment_id in list(self.timelines):
            if key in self.timelines[deployment_id]["running"]:
                self._sync_deployment(deployment_id)
        return 201, {"advisory": self.advisory_row(advisory)}

    def op_amendment(self, advisory_id: str, data: dict):
        self._stale(data["day"])
        advisory = self.advisories[advisory_id]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", f"advisory {advisory_id} is withdrawn")
        if "ranges" in data:
            advisory["ranges"] = data["ranges"]
            advisory["ranges_parsed"] = data["ranges_parsed"]
        if "severity" in data:
            advisory["severity"] = data["severity"]
        advisory["amended_day"] = data["day"]
        self._journal("adv_put", advisory_id, advisory)
        event = {"advisory_id": advisory_id, "kind": "amend", "day": data["day"],
                 "seq": self.sequence + 1, "ranges": advisory["ranges"],
                 "severity": advisory["severity"]}
        self.advisory_events.append(event)
        self._journal("advisory_event", event)
        key = package_key(advisory["ecosystem"], advisory["package"])
        affected = [deployment_id for deployment_id, live in self.timelines.items()
                    if key in live["running"]]
        for deployment_id in affected:
            self._apply_moment(self.timelines, deployment_id, data["day"], event["seq"],
                               advisory_id=advisory_id)
        self._accept(data["day"])
        for deployment_id in affected:
            self._sync_deployment(deployment_id)
        return 200, {"advisory": self.advisory_row(advisory)}

    def op_withdrawal(self, advisory_id: str, data: dict):
        self._stale(data["day"])
        advisory = self.advisories[advisory_id]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", f"advisory {advisory_id} is withdrawn")
        advisory["withdrawn_day"] = data["day"]
        self._journal("adv_put", advisory_id, advisory)
        event = {"advisory_id": advisory_id, "kind": "withdraw", "day": data["day"],
                 "seq": self.sequence + 1}
        self.advisory_events.append(event)
        self._journal("advisory_event", event)
        key = package_key(advisory["ecosystem"], advisory["package"])
        affected = [deployment_id for deployment_id, live in self.timelines.items()
                    if key in live["running"]]
        for deployment_id in affected:
            self._apply_moment(self.timelines, deployment_id, data["day"], event["seq"],
                               advisory_id=advisory_id)
        self._accept(data["day"])
        for deployment_id in affected:
            self._sync_deployment(deployment_id)
        return 200, {"advisory": self.advisory_row(advisory)}

    def op_exploited(self, advisory_id: str, data: dict):
        self._stale(data["day"])
        advisory = self.advisories[advisory_id]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", f"advisory {advisory_id} is withdrawn")
        if advisory["exploited_day"] is not None:
            raise ApiError(409, "already_exploited",
                           f"advisory {advisory_id} is already flagged exploited")
        exploited_day = data.get("since", data["day"])
        if exploited_day < advisory["published_day"]:
            raise ApiError(409, "before_publication",
                           "exploitation cannot precede the advisory's publication")
        advisory["exploited_day"] = exploited_day
        self._journal("adv_put", advisory_id, advisory)
        event = {"advisory_id": advisory_id, "day": data["day"],
                 "seq": self.sequence + 1, "exploited_day": exploited_day}
        self.exploit_events.append(event)
        self._journal("exploit_event", event)
        self._accept(data["day"])
        return 200, {"advisory": self.advisory_row(advisory)}

    def op_scan(self, deployment_id: str, data: dict):
        day = data["day"]
        if day < self.max_day - 14 or \
                (self.legacy_floor is not None and day < self.legacy_floor):
            raise ApiError(409, "stale_time",
                           f"scan day {day} is older than the late-scan boundary")
        for item in data["packages"]:
            key = package_key(item["ecosystem"], item["package"])
            if order(item["ecosystem"], item["version"]) not in self.releases.get(key, {}):
                raise ApiError(409, "unknown_release",
                               f"{key} {item['version']} has not been released")
        event = {"deployment_id": deployment_id, "day": day,
                 "seq": self.sequence + 1, "packages": data["packages"]}
        self.scan_events.append(event)
        self._journal("scan_event", event)
        new_running = {package_key(item["ecosystem"], item["package"]): item["version"]
                       for item in data["packages"]}
        if day < self.max_day:
            # A late scan rewrites only its deployment, from the imported base if any.
            self.timelines[deployment_id] = self._replay_deployment(
                deployment_id, self.sequence + 1)
            if self.timelines[deployment_id] is None:
                del self.timelines[deployment_id]
        else:
            self._apply_moment(self.timelines, deployment_id, day, event["seq"],
                               running=new_running)
        self._accept(day)
        self._sync_deployment(deployment_id)
        return 200, {"deployment": self.deployment_row(self.deployments[deployment_id])}

    def op_change(self, deployment_id: str, data: dict):
        self._stale(data["day"])
        dep = self.deployments[deployment_id]
        day = data["day"]
        if "criticality" in data:
            dep["criticality"] = data["criticality"]
        if "windows" in data:
            dep["windows"] = list(data["windows"])
        event = {"deployment_id": deployment_id, "day": day, "seq": self.sequence + 1}
        if "criticality" in data:
            event["criticality"] = data["criticality"]
        if "windows" in data:
            event["windows"] = list(data["windows"])
        self.change_events.append(event)
        self._journal("dep_put", deployment_id, dep)
        self._journal("change_event", deployment_id, day, event)
        self._accept(day)
        return 200, {"deployment": self.deployment_row(dep)}

    def op_token(self, data: dict):
        self._stale(data["day"])
        day = data["day"]
        if "team_id" in data:
            team_id = data["team_id"]
            if team_id not in self.teams:
                raise ApiError(404, "not_found", f"unknown team {team_id}")
            caller = f"team:{team_id}"
        else:
            team_id, caller = None, data["role"]
        token = data["token"]
        if token in self.all_tokens:
            raise ApiError(409, "token_taken", "the token is held or has been held")
        old_token = self.caller_token.get(caller)
        if old_token is not None:
            del self.token_caller[old_token]
            self._journal("token_del", old_token)
        self.token_caller[token] = caller
        self.caller_token[caller] = token
        self.all_tokens.add(token)
        self._journal("token_put", token, caller)
        self._journal("all_token_put", token)
        if team_id is not None:
            self.teams[team_id] = token
            self._journal("team_put", team_id, token)
        event = {"caller": caller, "old_token": old_token, "new_token": token, "day": day,
                 "seq": self.sequence + 1}
        self.token_events.append(event)
        self._journal("token_event", event)
        self._accept(day)
        return 200, {"token": {"team_id": team_id, "day": day}}

    def op_yank(self, data: dict):
        self._stale(data["day"])
        ecosystem, package = data["ecosystem"], data["package"]
        key = package_key(ecosystem, package)
        at = order(ecosystem, data["version"])
        release = self.releases.get(key, {}).get(at)
        if release is None:
            raise ApiError(409, "unknown_release", f"{key} {data['version']} is not released")
        if at in self.yanked.get(key, set()):
            raise ApiError(409, "already_yanked", f"{key} {release['text']} is already yanked")
        self.yanked.setdefault(key, set()).add(at)
        record = {"ecosystem": ecosystem, "package": package,
                  "version": release["text"], "day": data["day"]}
        self.yanks.append(record)
        self._journal("yank_put", ecosystem, package, release["text"], data["day"])
        self._accept(data["day"])
        return 200, {"yank": record}

    def op_freeze(self, caller: str, data: dict):
        self._stale(data["day"])
        deployment_id = data["deployment_id"]
        dep = self.deployments.get(deployment_id)
        if dep is None:
            raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
        if caller.startswith(TEAM_PREFIX) and dep["team_id"] != caller[len(TEAM_PREFIX):]:
            raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
        record = {"deployment_id": deployment_id, "from": data["from"],
                  "until": data["until"], "day": data["day"]}
        self.freezes.setdefault(deployment_id, []).append(record)
        self._journal("freeze_put", deployment_id, record)
        self._accept(data["day"])
        return 201, {"freeze": record}

    def op_acceptance(self, caller: str, data: dict):
        self._stale(data["day"])
        deployment_id = data["deployment_id"]
        dep = self.deployments.get(deployment_id)
        if dep is None or (caller.startswith(TEAM_PREFIX) and
                           dep["team_id"] != caller[len(TEAM_PREFIX):]):
            raise ApiError(404, "not_found", f"unknown deployment {deployment_id}")
        advisory_id = data["advisory_id"]
        if (deployment_id, advisory_id) not in self.exposures:
            raise ApiError(409, "not_exposed",
                           "the deployment has no open exposure to this advisory")
        record = {"deployment_id": deployment_id, "advisory_id": advisory_id,
                  "from": data["day"], "until": data["until"],
                  "seq": self.sequence + 1}
        self.acceptances.append(record)
        self._journal("acceptance_put", record)
        self._accept(data["day"])
        answer = {key: record[key] for key in
                  ("deployment_id", "advisory_id", "from", "until")}
        return 201, {"acceptance": answer}

    def _closers(self, advisory: dict, running: str):
        """Released, not-yanked versions newer than `running` that close the advisory,
        oldest first, as (order, text-as-released)."""
        ecosystem = advisory["ecosystem"]
        key = package_key(ecosystem, advisory["package"])
        released = self.releases.get(key, {})
        yanked = self.yanked.get(key, set())
        at = order(ecosystem, running)
        closers = []
        for candidate in self.rel_sorted.get(key, ()):
            if candidate in yanked or candidate <= at:
                continue
            if versions.inside_order(candidate, advisory["ranges_parsed"]):
                continue
            closers.append((candidate, released[candidate]["text"]))
        return closers

    @staticmethod
    def _range_holds(ecosystem: str, version, wanted: dict) -> bool:
        if version is None:
            return False
        at = order(ecosystem, version)
        introduced, fixed = wanted["introduced"], wanted["fixed"]
        return (introduced is None or at >= order(ecosystem, introduced)) \
            and (fixed is None or at < order(ecosystem, fixed))

    def _broken(self, deployment_id: str, running: dict, moved: set):
        """The first requirement of or on a moved package that does not hold once the
        upgrades are carried out, as (holder, version, required key, range, its version)."""
        for key, version in running.items():
            ecosystem = split_key(key)[0]
            for requirement in self.requirements_of(key, version):
                dep = package_key(ecosystem, requirement["package"])
                if (key in moved or dep in moved) and \
                        not self._range_holds(ecosystem, running.get(dep), requirement["range"]):
                    return key, version, dep, requirement["range"], running.get(dep)
        return None

    def _newer_targets(self, deployment_id: str, key: str, done: set) -> list:
        """Released, not-yanked versions of `key` newer than what the deployment runs."""
        if (deployment_id, key) in done:
            return []
        running = (self.deployments[deployment_id]["running"] or {}).get(key)
        if running is None:
            return []
        ecosystem = split_key(key)[0]
        at = order(ecosystem, running)
        yanked = self.yanked.get(key, set())
        return [(candidate, self.releases[key][candidate]["text"])
                for candidate in self.rel_sorted.get(key, ())
                if candidate > at and candidate not in yanked]

    def _closing_fast(self, deployment_id: str, targets: list, ecosystem: str, package: str,
                      slots: int, base_running: dict, base_moved: set, base_groups: set,
                      base_plain: int, newer, budget: int):
        """Rule 4 (stage-3 Plans): a smallest set of upgrades of one deployment that rule 3
        lets join the plan together and that moves `package` to one of `targets`, or None.

        Mirrors the search the world runs: a broken requirement is mended by moving the
        required package into its range or the requiring package to any newer release,
        each package at most once, and slots only grow as a set does.
        """
        seen, nodes = set(), [0]

        def search(chosen: dict):
            marker = frozenset(chosen.items())
            if marker in seen:
                return None
            seen.add(marker)
            nodes[0] += 1
            if nodes[0] > budget:
                return None
            local_groups, local_plain = set(base_groups), base_plain
            for key, text in chosen.items():
                eco = split_key(key)[0]
                if eco == "plain":
                    local_plain += 1
                else:
                    local_groups.add((eco, split_key(key)[1], order(eco, text)))
            if len(local_groups) + local_plain > slots:
                return None
            running, moved = dict(base_running), set(base_moved)
            for key, text in chosen.items():
                running[key] = text
                moved.add(key)
            problem = self._broken(deployment_id, running, moved)
            if problem is None:
                return [{"deployment_id": deployment_id, "ecosystem": split_key(key)[0],
                         "package": split_key(key)[1], "version": text}
                        for key, text in chosen.items()]
            holder, _, dep, wanted, _ = problem
            options = [(dep, text) for _at, text in newer(dep) if dep not in chosen
                       and self._range_holds(split_key(dep)[0], text, wanted)]
            options += [(holder, text) for _at, text in newer(holder)
                        if holder not in chosen]
            for key, text in options:
                found = search({**chosen, key: text})
                if found:
                    return found
            return None

        for text in targets:
            found = search({package_key(ecosystem, package): text})
            if found:
                return found
        return None

    def op_plan(self, data: dict):
        self._stale(data["day"])
        day, slots = data["day"], data["slots"]
        if day in self.plans:
            raise ApiError(409, "already_planned", f"a plan for day {day} already exists")
        # The stage-3 starting policy: the §14 walk over open exposures on deployments whose
        # windows include the day and that are not frozen on it, ranked by weight; an upgrade
        # is added only when rule 3 allows it; when a walk adds nothing, the first exposure
        # a rule-3-allowed set of upgrades would close gets that smallest set, and the walk
        # starts again.
        candidates, closer_cache = [], {}
        for key, record in self.exposures.items():
            deployment_id, advisory_id = key
            dep = self.deployments[deployment_id]
            if self._accepted_until(deployment_id, advisory_id, day) is not None:
                continue
            if day % 7 not in dep["windows"] or self._frozen(deployment_id, day):
                continue
            advisory = self.advisories[advisory_id]
            cache_key = (advisory_id, record["version"])
            if cache_key not in closer_cache:
                closer_cache[cache_key] = self._closers(advisory, record["version"])
            if not closer_cache[cache_key]:
                continue
            value = weight(dep["criticality"], advisory["severity"], advisory["exploited_day"],
                           day, record["fix_by"])
            candidates.append((-value, deployment_id, advisory_id))
        candidates.sort()

        upgrades, done = [], set()
        groups, plain_count = set(), 0
        running = {deployment_id: dict(record["running"] or {})
                   for deployment_id, record in self.deployments.items()}
        moved = {deployment_id: set() for deployment_id in self.deployments}
        newer_cache = {}

        def taken() -> int:
            return len(groups) + plain_count

        def add(upgrade: dict) -> None:
            nonlocal plain_count
            deployment_id = upgrade["deployment_id"]
            key = package_key(upgrade["ecosystem"], upgrade["package"])
            running[deployment_id][key] = upgrade["version"]
            moved[deployment_id].add(key)
            if upgrade["ecosystem"] != "plain":
                groups.add((upgrade["ecosystem"], upgrade["package"],
                            order(upgrade["ecosystem"], upgrade["version"])))
            else:
                plain_count += 1
            upgrades.append(upgrade)
            done.add((deployment_id, key))

        def fits(upgrade: dict) -> bool:
            cost = 1
            if upgrade["ecosystem"] != "plain" and (
                    upgrade["ecosystem"], upgrade["package"],
                    order(upgrade["ecosystem"], upgrade["version"])) in groups:
                cost = 0
            return taken() + cost <= slots

        def deploy_ok(deployment_id: str, extra=None) -> bool:
            state = dict(running[deployment_id])
            moved_here = set(moved[deployment_id])
            for upgrade in extra or ():
                key = package_key(upgrade["ecosystem"], upgrade["package"])
                state[key] = upgrade["version"]
                moved_here.add(key)
            return self._broken(deployment_id, state, moved_here) is None

        def newer(deployment_id: str, key: str) -> list:
            marker = (deployment_id, key)
            if marker not in newer_cache:
                newer_cache[marker] = self._newer_targets(deployment_id, key, set())
            if marker in done:
                return []
            return newer_cache[marker]

        def walk() -> bool:
            added = False
            for _neg, deployment_id, advisory_id in candidates:
                if taken() >= slots:
                    break
                record = self.exposures.get((deployment_id, advisory_id))
                if record is None:
                    continue
                key = package_key(record["ecosystem"], record["package"])
                if (deployment_id, key) in done:
                    continue
                for _at, text in closer_cache[(advisory_id, record["version"])]:
                    upgrade = {"deployment_id": deployment_id,
                               "ecosystem": record["ecosystem"],
                               "package": record["package"], "version": text}
                    if not fits(upgrade) or not deploy_ok(deployment_id, [upgrade]):
                        continue
                    add(upgrade)
                    added = True
                    break
            return added

        def repair() -> bool:
            for _neg, deployment_id, advisory_id in candidates:
                record = self.exposures.get((deployment_id, advisory_id))
                if record is None:
                    continue
                key = package_key(record["ecosystem"], record["package"])
                if (deployment_id, key) in done:
                    continue
                targets = [text for _at, text
                           in closer_cache[(advisory_id, record["version"])]]
                found = self._closing_fast(
                    deployment_id, targets, record["ecosystem"], record["package"], slots,
                    running[deployment_id], moved[deployment_id], groups, plain_count,
                    lambda k, d=deployment_id: newer(d, k), 5000)
                if found:
                    for upgrade in found:
                        add(upgrade)
                    return True
            return False

        # Rule 4 is a fixed point, not a four-pass approximation: after every repair set,
        # walk the ranked exposures again and stop only when neither pass can add an upgrade.
        while True:
            if walk():
                continue
            if repair():
                continue
            break
        plan = {"day": day, "slots": slots, "upgrades": upgrades}
        self.plans[day] = plan
        self._journal("plan_put", day, plan)
        self._accept(day)
        return 201, {"plan": plan}

    # ---- reads ---------------------------------------------------------------------------

    def past_exposure_row(self, record: dict, day: int, via) -> dict:
        advisory = self.advisories[record["advisory_id"]]
        exploited_day = advisory["exploited_day"]
        return {"deployment_id": record["deployment_id"],
                "advisory_id": record["advisory_id"],
                "ecosystem": record["ecosystem"], "package": record["package"],
                "version": record["version"], "via": via,
                "opened_day": record["opened_day"], "fix_by": record["fix_by"],
                "exploited": exploited_day is not None and exploited_day <= day,
                "overdue": day > record["fix_by"]}

    def state_at(self, day: int):
        """The deployments and open exposures as they stood at the end of `day`."""
        baseline = None
        for candidate in self.baselines:
            if candidate["day"] <= day:
                baseline = candidate
            else:
                break
        if baseline is None:
            raise ApiError(422, "validation_failed",
                           "as_of is older than the state this service knows")
        deployments = {
            deployment_id: {"criticality": record["criticality"],
                            "windows": list(record["windows"]),
                            "running": dict(record["running"])
                            if record["running"] is not None else None,
                            "last_scan_day": record["last_scan_day"]}
            for deployment_id, record in baseline["deployments"].items()}
        exposures = {key: dict(record) for key, record in baseline["exposures"].items()}
        seq = baseline["seq"]
        for event in self.scan_events[seq["scan"]:]:
            if event["day"] > day:
                continue
            view = deployments[event["deployment_id"]]
            view["running"] = {package_key(item["ecosystem"], item["package"]):
                               item["version"] for item in event["packages"]}
            view["last_scan_day"] = event["day"]
        for event in self.change_events[seq["change"]:]:
            if event["day"] > day:
                continue
            view = deployments[event["deployment_id"]]
            if "criticality" in event:
                view["criticality"] = event["criticality"]
            if "windows" in event:
                view["windows"] = list(event["windows"])
        for event in self.exposure_events[seq["exp"]:]:
            if event["day"] > day:
                continue
            key = (event["deployment_id"], event["advisory_id"])
            if event["kind"] == "open":
                exposures[key] = {"deployment_id": key[0], "advisory_id": key[1],
                                  "ecosystem": event["ecosystem"],
                                  "package": event["package"],
                                  "version": event["version"],
                                  "opened_day": event["opened_day"],
                                  "fix_by": event["fix_by"]}
            elif event["kind"] == "update":
                if key in exposures:
                    exposures[key]["version"] = event["version"]
            else:
                exposures.pop(key, None)
        return deployments, exposures

    def list_exposures(self, caller: str, deployment_id=None, ecosystem=None,
                       limit: int = 100, after=None, as_of=None, known=None):
        team_id = caller[len(TEAM_PREFIX):] if caller.startswith(TEAM_PREFIX) else None
        day = self.max_day if as_of is None else as_of
        rows = []
        for record in self.exposure_rows(day, known):
            key = (record["deployment_id"], record["advisory_id"])
            dep = self.deployments[key[0]]
            if team_id is not None and dep["team_id"] != team_id:
                continue
            if deployment_id is not None and key[0] != deployment_id:
                continue
            if ecosystem is not None and record["ecosystem"] != ecosystem:
                continue
            if after is not None and key <= after:
                continue
            rows.append(record)
        return {"exposures": rows[:limit], "has_more": len(rows) > limit}

    def get_summary(self, as_of=None, known=None) -> dict:
        day = self.max_day if as_of is None else as_of
        cutoff = self._known_cutoff(known) if known is not None else None
        exposures = self.exposure_rows(day, known)
        views = self.deployments if as_of is None else self.deployment_state_at(day)
        overdue = exploited_open = risk = 0
        for record in exposures:
            dep = views[record["deployment_id"]]
            advisory_id = record["advisory_id"]
            if record["overdue"]:
                overdue += 1
            if record["exploited"]:
                exploited_open += 1
            if record["accepted_until"] is None:
                severity = self._severity_on(advisory_id, day, cutoff)
                exploited_day = self._exploited_on(advisory_id, cutoff)
                risk += weight(dep["criticality"], severity, exploited_day,
                               day, record["fix_by"])
        return {"day": day, "open_exposures": len(exposures), "overdue": overdue,
                "exploited_open": exploited_open, "risk": risk}

    def deployment_at(self, deployment_id: str, as_of: int) -> dict:
        views = self.deployment_state_at(as_of)
        view = views[deployment_id]
        dep = self.deployments[deployment_id]
        running = view["running"] or {}
        entries = []
        for key in sorted(running, key=lambda k: split_key(k)):
            ecosystem, package = split_key(key)
            entries.append({"ecosystem": ecosystem, "package": package,
                            "version": running[key]})
        return {"deployment_id": deployment_id, "team_id": dep["team_id"],
                "criticality": view["criticality"], "windows": list(view["windows"]),
                "packages": entries, "last_scan_day": view["last_scan_day"]}

    # ---- reset and state transfer (stage-1 §4, §13; stage-2 Upgrades) ----------------------

    def apply_reset(self, body: dict) -> None:
        self.clear()
        self.journal = [("reset_all",)]
        for team in body["teams"]:
            self.teams[team["team_id"]] = team["token"]
            self.token_caller[team["token"]] = f"team:{team['team_id']}"
            self.caller_token[f"team:{team['team_id']}"] = team["token"]
            self.all_tokens.add(team["token"])
            self._journal("team_put", team["team_id"], team["token"])
            self._journal("token_put", team["token"], f"team:{team['team_id']}")
            self._journal("all_token_put", team["token"])
        for role, token in (("feed", body["feed_token"]), ("scanner", body["scanner_token"]),
                            ("ops", body["ops_token"])):
            self.token_caller[token] = role
            self.caller_token[role] = token
            self.all_tokens.add(token)
            self._journal("token_put", token, role)
            self._journal("all_token_put", token)
        for deployment in body["deployments"]:
            record = {"deployment_id": deployment["deployment_id"],
                      "team_id": deployment["team_id"],
                      "criticality": deployment["criticality"],
                      "windows": list(deployment["windows"]),
                      "running": None, "last_scan_day": None}
            self.deployments[record["deployment_id"]] = record
            self._journal("dep_put", record["deployment_id"], record)
        self.max_day = 0
        self._journal("meta", "max_day", "0")
        self._journal("meta", "sequence", "0")
        self._journal("meta", "legacy_floor", "-1")
        self.as_of_floor = 0
        self._journal("meta", "as_of_floor", "0")
        self._baseline(0)

    def to_document(self) -> dict:
        """The stage-4 document: legacy state plus all acceptance-ordered history."""
        return {
            "format": FORMAT4,
            "max_day": self.max_day,
            "teams": [{"team_id": team_id, "token": token}
                      for team_id, token in sorted(self.teams.items())],
            "deployments": [{"deployment_id": record["deployment_id"],
                             "team_id": record["team_id"],
                             "criticality": record["criticality"],
                             "windows": list(record["windows"]),
                             "running": dict(record["running"]) if record["running"] else None,
                             "last_scan_day": record["last_scan_day"]}
                            for record in
                            (self.deployments[key] for key in sorted(self.deployments))],
            "tokens": [{"token": token, "caller": caller}
                       for token, caller in sorted(self.token_caller.items())],
            "all_tokens": sorted(self.all_tokens),
            "releases": [{"ecosystem": split_key(key)[0], "package": split_key(key)[1],
                          "version": entry["text"], "day": entry["day"],
                          "requires": [dict(item) for item in entry.get("requires", [])]}
                         for key in sorted(self.releases)
                         for at in sorted(self.releases[key])
                         for entry in (self.releases[key][at],)],
            "advisories": [self.advisory_row(self.advisories[key])
                           for key in sorted(self.advisories)],
            "exposures": [dict(self.exposures[key]) for key in sorted(self.exposures)],
            "exposure_history": [dict(record) for record in self.exposure_history],
            "plans": [self.plans[key] for key in sorted(self.plans)],
            "idempotency": [self.idempotency[key]
                            for key in sorted(self.idempotency, key=lambda k: (k[0], k[1]))],
            "yanks": [dict(record) for record in self.yanks],
            "freezes": [dict(freeze) for dep in sorted(self.freezes)
                        for freeze in self.freezes[dep]],
            "scan_events": [dict(event) for event in self.scan_events],
            "change_events": [dict(event) for event in self.change_events],
            "token_events": [dict(event) for event in self.token_events],
            "history": {
                "floor": self.as_of_floor,
                "baselines": [{"day": baseline["day"],
                               "deployments": baseline["deployments"],
                               "exposures": [dict(record) for record
                                             in baseline["exposures"].values()],
                               "seq": dict(baseline["seq"])}
                              for baseline in self.baselines],
                "exposure_events": [dict(event) for event in self.exposure_events]},
            "stage4": {
                "sequence": self.sequence,
                "legacy_floor": -1 if self.legacy_floor is None else self.legacy_floor,
                "request_events": copy.deepcopy(self.request_events),
                "advisory_events": copy.deepcopy(self.advisory_events),
                "exploit_events": copy.deepcopy(self.exploit_events),
                "acceptances": copy.deepcopy(self.acceptances),
                "timelines": copy.deepcopy(self.timelines),
                "base_timelines": copy.deepcopy(self.base_timelines),
            },
        }

    def apply_document(self, doc: dict) -> None:
        if doc.get("format") == FORMAT4:
            self._apply_legacy_document(doc)
            extra = doc["stage4"]
            self.sequence = extra["sequence"]
            self.legacy_floor = None if extra["legacy_floor"] < 0 else extra["legacy_floor"]
            self.request_events = copy.deepcopy(extra["request_events"])
            self.advisory_events = copy.deepcopy(extra["advisory_events"])
            self.exploit_events = copy.deepcopy(extra["exploit_events"])
            self.acceptances = copy.deepcopy(extra["acceptances"])
            self.timelines = copy.deepcopy(extra["timelines"])
            self.base_timelines = copy.deepcopy(extra["base_timelines"])
            for live in self.timelines.values():
                self._normalize_timeline(live)
            for live in self.base_timelines.values():
                self._normalize_timeline(live)
            self._journal("meta", "sequence", str(self.sequence))
            self._journal("meta", "legacy_floor", str(extra["legacy_floor"]))
            for event in self.request_events:
                self._journal("request_event", event)
            for event in self.advisory_events:
                self._journal("advisory_event", event)
            for event in self.exploit_events:
                self._journal("exploit_event", event)
            for record in self.acceptances:
                self._journal("acceptance_put", record)
            for deployment_id, live in self.base_timelines.items():
                self._journal("base_timeline_put", deployment_id, live)
            self.exposures.clear()
            self.exposure_history.clear()
            for deployment_id in self.deployments:
                self._sync_deployment(deployment_id)
            return
        self._apply_legacy_document(doc)
        self._initialize_legacy_history()

    def _apply_legacy_document(self, doc: dict) -> None:
        """Restore the stage 1–3 portion of a document."""
        if doc.get("format") == FORMAT1:
            doc = Model.convert_stage1(doc)
        self.clear()
        self.journal = [("reset_all",)]
        self.max_day = doc["max_day"]
        self._journal("meta", "max_day", str(self.max_day))
        for team in doc["teams"]:
            self.teams[team["team_id"]] = team["token"]
            self.token_caller[team["token"]] = f"team:{team['team_id']}"
            self.caller_token[f"team:{team['team_id']}"] = team["token"]
            self.all_tokens.add(team["token"])
            self._journal("team_put", team["team_id"], team["token"])
        for entry in doc["tokens"]:
            self.token_caller[entry["token"]] = entry["caller"]
            self.caller_token[entry["caller"]] = entry["token"]
            self._journal("token_put", entry["token"], entry["caller"])
        for token in doc["all_tokens"]:
            self.all_tokens.add(token)
            self._journal("all_token_put", token)
        for release in doc["releases"]:
            ecosystem, package = release["ecosystem"], release["package"]
            key = package_key(ecosystem, package)
            at = order(ecosystem, release["version"])
            self.releases.setdefault(key, {})[at] = {
                "text": release["version"], "day": release["day"],
                "requires": [dict(item) for item in release.get("requires", [])]}
            self.rel_sorted.setdefault(key, []).append(at)
            self.rel_sorted[key].sort()
            self._journal("release_put", ecosystem, package, release["version"],
                          release["day"], release.get("requires", []))
        for advisory in doc["advisories"]:
            ecosystem = advisory["ecosystem"]
            record = {"advisory_id": advisory["advisory_id"], "ecosystem": ecosystem,
                      "package": advisory["package"], "ranges": advisory["ranges"],
                      "ranges_parsed": versions.parse_ranges(ecosystem, advisory["ranges"]),
                      "severity": advisory["severity"], "likelihood": advisory["likelihood"],
                      "published_day": advisory["published_day"],
                      "exploited_day": advisory["exploited_day"],
                      "amended_day": advisory.get("amended_day"),
                      "withdrawn_day": advisory.get("withdrawn_day")}
            self.advisories[record["advisory_id"]] = record
            self.advisories_by_pkg.setdefault(package_key(ecosystem, record["package"]),
                                              []).append(record["advisory_id"])
            self._journal("adv_put", record["advisory_id"], record)
        for record in doc["deployments"]:
            entry = {"deployment_id": record["deployment_id"], "team_id": record["team_id"],
                     "criticality": record["criticality"], "windows": list(record["windows"]),
                     "running": dict(record["running"]) if record["running"] else None,
                     "last_scan_day": record["last_scan_day"]}
            self.deployments[entry["deployment_id"]] = entry
            self._journal("dep_put", entry["deployment_id"], entry)
            for key in entry["running"] or {}:
                self.running_by_pkg.setdefault(key, set()).add(entry["deployment_id"])
        for record in doc["exposures"]:
            key = (record["deployment_id"], record["advisory_id"])
            self.exposures[key] = dict(record)
            self._journal("exp_put", key[0], key[1], record)
        for record in doc["exposure_history"]:
            self.exposure_history.append(dict(record))
            self._journal("exp_hist_put", record)
        for plan in doc["plans"]:
            self.plans[plan["day"]] = dict(plan)
            self._journal("plan_put", plan["day"], plan)
        for record in doc["idempotency"]:
            key = (record["caller"], record["key"])
            self.idempotency[key] = dict(record)
            self._journal("ido_put", record["caller"], record["key"], record)
        for record in doc["yanks"]:
            key = package_key(record["ecosystem"], record["package"])
            at = order(record["ecosystem"], record["version"])
            self.yanked.setdefault(key, set()).add(at)
            self.yanks.append(dict(record))
            self._journal("yank_put", record["ecosystem"], record["package"],
                          record["version"], record["day"])
        for record in doc["freezes"]:
            self.freezes.setdefault(record["deployment_id"], []).append(dict(record))
            self._journal("freeze_put", record["deployment_id"], record)
        for event in doc["scan_events"]:
            self.scan_events.append(dict(event))
            self._journal("scan_event", event)
        for event in doc["change_events"]:
            self.change_events.append(dict(event))
            self._journal("change_event", event["deployment_id"], event["day"], event)
        for event in doc["token_events"]:
            self.token_events.append(dict(event))
            self._journal("token_event", event)
        history = doc.get("history")
        if history is None:
            floor = self.max_day
            for record in list(self.exposures.values()) + self.exposure_history:
                floor = max(floor, record["opened_day"], record.get("closed_day", 0))
            self.as_of_floor = floor
            self._journal("meta", "as_of_floor", str(floor))
            self._baseline(self.max_day)
        else:
            self.as_of_floor = history["floor"]
            self._journal("meta", "as_of_floor", str(history["floor"]))
            for baseline in history["baselines"]:
                self.baselines.append({
                    "day": baseline["day"],
                    "deployments": {name: dict(record)
                                    for name, record in baseline["deployments"].items()},
                    "exposures": {(record["deployment_id"], record["advisory_id"]): dict(record)
                                  for record in baseline["exposures"]},
                    "seq": dict(baseline["seq"])})
                self._journal("baseline_put", baseline["day"], baseline)
            for event in history["exposure_events"]:
                self.exposure_events.append(dict(event))
                self._journal("exp_event", event)

    def _initialize_legacy_history(self) -> None:
        """Upgrade an imported stage 1–3 state without inventing pre-import knowledge."""
        for advisory in self.advisories.values():
            advisory["amended_day"] = None
            advisory["withdrawn_day"] = None
            event = {"advisory_id": advisory["advisory_id"], "kind": "publish",
                     "day": advisory["published_day"], "seq": 0,
                     "ranges": advisory["ranges"], "severity": advisory["severity"]}
            self.advisory_events.append(event)
            self._journal("advisory_event", event)
            if advisory["exploited_day"] is not None:
                found = {"advisory_id": advisory["advisory_id"],
                         "day": advisory["exploited_day"], "seq": 0,
                         "exploited_day": advisory["exploited_day"]}
                self.exploit_events.append(found)
                self._journal("exploit_event", found)
        for event in self.scan_events + self.change_events + self.token_events:
            event["seq"] = 0
        self.sequence = 0
        self.legacy_floor = self.max_day
        self.request_events = [{"day": self.max_day, "seq": 0}]
        self._journal("meta", "sequence", "0")
        self._journal("meta", "legacy_floor", str(self.legacy_floor))
        self._journal("request_event", self.request_events[0])

        old_open = copy.deepcopy(self.exposures)
        old_closed = copy.deepcopy(self.exposure_history)
        timelines = {}
        for deployment_id, dep in self.deployments.items():
            if dep["running"] is not None:
                timelines[deployment_id] = {
                    "running": dict(dep["running"]), "held": {}, "made": [],
                    "via": self.via_map(dep["running"])}
        via_cache = {}

        def via_at(deployment_id, day, key):
            marker = (deployment_id, day)
            if marker not in via_cache:
                view = self.deployment_state_at(day)[deployment_id]
                via_cache[marker] = self.via_map(view["running"] or {})
            return list(via_cache[marker].get(key, []))

        def opened(deployment_id, advisory_id, day, version, opened_day=None):
            live = timelines[deployment_id]
            advisory = self.advisories[advisory_id]
            key = package_key(advisory["ecosystem"], advisory["package"])
            record = {"eid": len(live["made"]) + 1, "advisory_id": advisory_id,
                      "key": key, "opened_day": day if opened_day is None else opened_day,
                      "closed_day": None,
                      "changes": [[day, version, via_at(deployment_id, day, key)]]}
            live["made"].append(record)
            live["held"][advisory_id] = record
            return record

        if self.exposure_events:
            for event in self.exposure_events:
                deployment_id, advisory_id = event["deployment_id"], event["advisory_id"]
                live = timelines[deployment_id]
                if event["kind"] == "open":
                    opened(deployment_id, advisory_id, event["day"], event["version"])
                elif event["kind"] == "update":
                    record = live["held"][advisory_id]
                    key = record["key"]
                    change = [event["day"], event["version"],
                              via_at(deployment_id, event["day"], key)]
                    if record["changes"] and record["changes"][-1][0] == event["day"]:
                        record["changes"].pop()
                    record["changes"].append(change)
                else:
                    record = live["held"].pop(advisory_id)
                    record["closed_day"] = event["day"]
        else:
            for record in old_closed.values() if isinstance(old_closed, dict) else old_closed:
                deployment_id, advisory_id = record["deployment_id"], record["advisory_id"]
                made = opened(deployment_id, advisory_id, record["opened_day"],
                              record["version"])
                made["closed_day"] = record["closed_day"]
                timelines[deployment_id]["held"].pop(advisory_id, None)
            for (deployment_id, advisory_id), record in old_open.items():
                opened(deployment_id, advisory_id, self.max_day, record["version"],
                       opened_day=record["opened_day"])

        self.timelines = timelines
        self.base_timelines = copy.deepcopy(timelines)
        for live in self.base_timelines.values():
            self._normalize_timeline(live)
        for deployment_id, live in self.base_timelines.items():
            self._journal("base_timeline_put", deployment_id, live)
        self.exposures.clear()
        self.exposure_history.clear()
        for deployment_id in self.deployments:
            self._sync_deployment(deployment_id)

    # ---- export documents: validation and the stage-1 takeover ----------------------------

    @staticmethod
    def validate_document(doc) -> None:
        """Reject anything this service did not produce, before any state changes."""
        where = "document"
        if not isinstance(doc, dict) or not isinstance(doc.get("format"), str):
            _bad(where, "not a document this service produced")
        if doc["format"] == FORMAT4:
            Model._validate_stage2_document(doc, stage3=True, stage4=True)
            Model._validate_stage4_history(doc)
        elif doc["format"] == FORMAT3:
            Model._validate_stage2_document(doc, stage3=True)
        elif doc["format"] == FORMAT2:
            Model._validate_stage2_document(doc)
        elif doc["format"] == FORMAT1:
            Model._validate_stage1_document(doc)
        else:
            _bad(where, "not a document this service produced")

    @staticmethod
    def convert_stage1(doc: dict) -> dict:
        """A stage-1 export as a stage-2 document: every package is plain."""
        def plain(entry):
            return {"ecosystem": "plain", **entry}
        return {
            "format": FORMAT2,
            "max_day": doc["max_day"],
            "teams": doc["teams"],
            "deployments": [{**deployment,
                             "running": {package_key("plain", name): version
                                         for name, version in deployment["running"].items()}
                             if deployment["running"] else None}
                            for deployment in doc["deployments"]],
            "tokens": doc["tokens"],
            "all_tokens": doc["all_tokens"],
            "releases": [plain(release) for release in doc["releases"]],
            "advisories": [plain(advisory) for advisory in doc["advisories"]],
            "exposures": [plain(record) for record in doc["exposures"]],
            "exposure_history": [plain(record) for record in doc["exposure_history"]],
            "plans": [{**plan, "upgrades": [plain(upgrade) for upgrade in plan["upgrades"]]}
                      for plan in doc["plans"]],
            "idempotency": doc["idempotency"],
            "yanks": [],
            "freezes": [],
            "scan_events": [{**event,
                             "packages": [plain(item) for item in event["packages"]]}
                            for event in doc["scan_events"]],
            "change_events": doc["change_events"],
            "token_events": doc["token_events"],
        }

    # ---- shared document validation helpers -------------------------------------------------

    @staticmethod
    def _rows(doc, name, allowed, required, where):
        value = doc[name]
        if not isinstance(value, list):
            _bad(where, f"{name} must be a list")
        for index, item in enumerate(value):
            spot = f"{where}.{name}[{index}]"
            require_object(item, allowed, required, spot)
        return value

    @staticmethod
    def _check_base(doc, where, names, plain_running=False):
        require_object(doc, set(names), set(names), where)
        if not is_int(doc["max_day"]) or doc["max_day"] < 0:
            _bad(where, "max_day must be an integer of 0 or more")
        teams = Model._rows(doc, "teams", {"team_id", "token"}, {"team_id", "token"}, where)
        team_ids = set()
        for team in teams:
            spot = f"{where}.teams"
            team["team_id"] = want_id(team, "team_id", spot)
            if not isinstance(team["token"], str) or not team["token"]:
                _bad(spot, "token must be a non-empty string")
            if team["team_id"] in team_ids:
                _bad(spot, "team_id repeated")
            team_ids.add(team["team_id"])
        deployments = Model._rows(
            doc, "deployments",
            {"deployment_id", "team_id", "criticality", "windows", "running", "last_scan_day"},
            {"deployment_id", "team_id", "criticality", "windows", "running", "last_scan_day"},
            where)
        deployment_ids = set()
        for deployment in deployments:
            spot = f"{where}.deployments"
            deployment["deployment_id"] = want_id(deployment, "deployment_id", spot)
            deployment["team_id"] = want_id(deployment, "team_id", spot)
            if deployment["deployment_id"] in deployment_ids:
                _bad(spot, "deployment_id repeated")
            deployment_ids.add(deployment["deployment_id"])
            if not is_int(deployment["criticality"]) or not 1 <= deployment["criticality"] <= 5:
                _bad(spot, "criticality must be an integer 1..5")
            windows = deployment["windows"]
            if not isinstance(windows, list) or not windows:
                _bad(spot, "windows must be a non-empty list")
            for item in windows:
                if not is_int(item) or not 0 <= item <= 6:
                    _bad(spot, "windows must be integers 0..6")
            if len(set(windows)) != len(windows):
                _bad(spot, "windows must be distinct")
            if deployment["team_id"] not in team_ids:
                _bad(spot, "deployment names an unknown team")
            running = deployment["running"]
            if running is not None:
                if not isinstance(running, dict):
                    _bad(spot, "running must be an object or null")
                for name, version in running.items():
                    if plain_running:
                        if not is_name(name) or not is_version("plain", version):
                            _bad(spot, "running entries must be package: version")
                    else:
                        ecosystem, _, package = name.partition("/")
                        if ecosystem not in ECOSYSTEMS or not is_name(package) \
                                or not is_version(ecosystem, version):
                            _bad(spot, "running entries must be ecosystem/package: version")
            last = deployment["last_scan_day"]
            if last is not None and (not is_int(last) or last < 0):
                _bad(spot, "last_scan_day must be an integer or null")
            if (running is None) != (last is None):
                _bad(spot, "running and last_scan_day must both be null or both be set")
        tokens = Model._rows(doc, "tokens", {"token", "caller"}, {"token", "caller"}, where)
        callers = {"feed", "scanner", "ops"} | {f"team:{t}" for t in team_ids}
        for entry in tokens:
            if not isinstance(entry["token"], str) or not entry["token"]:
                _bad(f"{where}.tokens", "token must be a non-empty string")
            if entry["caller"] not in callers:
                _bad(f"{where}.tokens", "unknown caller")
        all_tokens = doc["all_tokens"]
        if not isinstance(all_tokens, list) or any(
                not isinstance(t, str) or not t for t in all_tokens):
            _bad(where, "all_tokens must be a list of non-empty strings")
        return team_ids, deployment_ids, tokens

    @staticmethod
    def _check_tokens_consistency(doc, where, team_ids, tokens):
        token_map = {entry["token"]: entry["caller"] for entry in tokens}
        expected = {"feed": 1, "scanner": 1, "ops": 1}
        for team_id in team_ids:
            expected[f"team:{team_id}"] = 1
        counted = {}
        for caller in token_map.values():
            counted[caller] = counted.get(caller, 0) + 1
        if counted != expected:
            _bad(f"{where}.tokens", "every caller must hold exactly one current token")
        for team in doc["teams"]:
            if token_map.get(team["token"]) != f"team:{team['team_id']}":
                _bad(f"{where}.teams", "team token disagrees with the tokens map")
        all_tokens = set(doc["all_tokens"])
        if not set(token_map) <= all_tokens:
            _bad(f"{where}.all_tokens", "a current token is missing from all_tokens")
        return token_map

    @staticmethod
    def _check_idempotency(doc, where, callers):
        idempotency = Model._rows(doc, "idempotency",
                                  {"caller", "key", "path", "body", "status", "response"},
                                  {"caller", "key", "path", "body", "status", "response"}, where)
        ido_keys = set()
        for record in idempotency:
            spot = f"{where}.idempotency"
            if record["caller"] not in callers:
                _bad(spot, "unknown caller")
            if not isinstance(record["key"], str) or not 1 <= len(record["key"]) <= 200:
                _bad(spot, "key must be 1..200 characters")
            if not isinstance(record["path"], str) or not record["path"].startswith("/"):
                _bad(spot, "path must be absolute")
            if not isinstance(record["body"], str):
                _bad(spot, "body must be a string")
            if not is_int(record["status"]) or not 200 <= record["status"] < 500:
                _bad(spot, "status must be a 2xx-4xx integer")
            key = (record["caller"], record["key"])
            if key in ido_keys:
                _bad(spot, "idempotency record repeated")
            ido_keys.add(key)

    @staticmethod
    def _check_events(doc, where, deployment_ids, stage4=False):
        for name in ("scan_events", "change_events", "token_events"):
            events = doc[name]
            if not isinstance(events, list):
                _bad(where, f"{name} must be a list")
        for event in doc["scan_events"]:
            spot = f"{where}.scan_events"
            allowed = {"deployment_id", "day", "packages", "seq"} if stage4 else \
                {"deployment_id", "day", "packages"}
            require_object(event, allowed, {"deployment_id", "day", "packages"}, spot)
            if stage4 and (not is_int(event["seq"]) or event["seq"] < 0):
                _bad(spot, "seq must be an integer 0 or more")
            event["deployment_id"] = want_id(event, "deployment_id", spot)
            if event["deployment_id"] not in deployment_ids:
                _bad(spot, "scan names an unknown deployment")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            if not isinstance(event["packages"], list):
                _bad(spot, "packages must be a list")
        for event in doc["change_events"]:
            spot = f"{where}.change_events"
            allowed = {"deployment_id", "day", "criticality", "windows", "seq"} if stage4 else \
                {"deployment_id", "day", "criticality", "windows"}
            require_object(event, allowed, {"deployment_id", "day"}, spot)
            if stage4 and (not is_int(event["seq"]) or event["seq"] < 0):
                _bad(spot, "seq must be an integer 0 or more")
            event["deployment_id"] = want_id(event, "deployment_id", spot)
            if event["deployment_id"] not in deployment_ids:
                _bad(spot, "change names an unknown deployment")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
        for event in doc["token_events"]:
            spot = f"{where}.token_events"
            allowed = {"caller", "old_token", "new_token", "day", "seq"} if stage4 else \
                {"caller", "old_token", "new_token", "day"}
            require_object(event, allowed, {"caller", "new_token", "day"}, spot)
            if stage4 and (not is_int(event["seq"]) or event["seq"] < 0):
                _bad(spot, "seq must be an integer 0 or more")
            callers = {"feed", "scanner", "ops"} | {
                f"team:{t['team_id']}" for t in doc["teams"]}
            if event["caller"] not in callers:
                _bad(spot, "unknown caller")
            if not isinstance(event["new_token"], str) or not event["new_token"]:
                _bad(spot, "new_token must be a non-empty string")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")

    @staticmethod
    def _check_history(doc, where, deployment_ids, advisory_ids):
        """The baseline snapshots and exposure audit trail of a stage-3 document."""
        history = doc["history"]
        spot = f"{where}.history"
        require_object(history, {"floor", "baselines", "exposure_events"},
                       {"floor", "baselines", "exposure_events"}, spot)
        if not is_int(history["floor"]) or not 0 <= history["floor"] <= doc["max_day"]:
            _bad(spot, "floor must be a day from 0 to max_day")
        events = history["exposure_events"]
        if not isinstance(events, list):
            _bad(spot, "exposure_events must be a list")
        for index, event in enumerate(events):
            espot = f"{spot}.exposure_events[{index}]"
            require_object(event, {"day", "kind", "deployment_id", "advisory_id",
                                   "ecosystem", "package", "version", "opened_day", "fix_by"},
                           {"day", "kind", "deployment_id", "advisory_id"}, espot)
            if event["kind"] not in ("open", "update", "close"):
                _bad(espot, "kind must be open, update or close")
            if event["deployment_id"] not in deployment_ids:
                _bad(espot, "unknown deployment")
            if event["advisory_id"] not in advisory_ids:
                _bad(espot, "unknown advisory")
            if not is_int(event["day"]) or not 0 <= event["day"] <= doc["max_day"]:
                _bad(espot, "day must be a day from 0 to max_day")
            if event["kind"] == "open":
                ecosystem = want_ecosystem(event, espot)
                event["package"] = want_name(event, "package", espot)
                event["version"] = want_version(event, "version", espot, ecosystem)
                for name in ("opened_day", "fix_by"):
                    if not is_int(event[name]) or event[name] < 0:
                        _bad(espot, f"{name} must be an integer 0 or more")
            elif event["kind"] == "update":
                if not isinstance(event.get("version"), str):
                    _bad(espot, "update needs a version")
        baselines = history["baselines"]
        if not isinstance(baselines, list) or not baselines:
            _bad(spot, "baselines must be a non-empty list")
        last = -1
        for index, baseline in enumerate(baselines):
            bspot = f"{spot}.baselines[{index}]"
            require_object(baseline, {"day", "deployments", "exposures", "seq"},
                           {"day", "deployments", "exposures", "seq"}, bspot)
            if not is_int(baseline["day"]) or not 0 <= baseline["day"] <= doc["max_day"]:
                _bad(bspot, "day must be a day from 0 to max_day")
            if baseline["day"] < last:
                _bad(bspot, "baselines must be in day order")
            last = baseline["day"]
            deployments = baseline["deployments"]
            if not isinstance(deployments, dict) or set(deployments) != deployment_ids:
                _bad(bspot, "deployments must name every deployment once")
            for record in deployments.values():
                require_object(record, {"criticality", "windows", "running", "last_scan_day"},
                               {"criticality", "windows", "running", "last_scan_day"}, bspot)
                if not is_int(record["criticality"]) or not 1 <= record["criticality"] <= 5:
                    _bad(bspot, "criticality must be an integer 1..5")
                if not isinstance(record["windows"], list):
                    _bad(bspot, "windows must be a list")
                if record["running"] is not None and not isinstance(record["running"], dict):
                    _bad(bspot, "running must be an object or null")
                if record["last_scan_day"] is not None \
                        and (not is_int(record["last_scan_day"])
                             or record["last_scan_day"] < 0):
                    _bad(bspot, "last_scan_day must be an integer or null")
            seq = baseline["seq"]
            require_object(seq, {"scan", "change", "exp"}, {"scan", "change", "exp"}, bspot)
            limits = {"scan": len(doc["scan_events"]), "change": len(doc["change_events"]),
                      "exp": len(events)}
            for name, limit in limits.items():
                if not is_int(seq[name]) or not 0 <= seq[name] <= limit:
                    _bad(bspot, f"seq.{name} is out of range")
            exposures = Model._rows(
                baseline, "exposures",
                {"deployment_id", "advisory_id", "ecosystem", "package", "version",
                 "opened_day", "fix_by"},
                {"deployment_id", "advisory_id", "ecosystem", "package", "version",
                 "opened_day", "fix_by"}, bspot)
            for record in exposures:
                record["deployment_id"] = want_id(record, "deployment_id", bspot)
                record["advisory_id"] = want_id(record, "advisory_id", bspot)
                if record["deployment_id"] not in deployment_ids:
                    _bad(bspot, "unknown deployment")
                if record["advisory_id"] not in advisory_ids:
                    _bad(bspot, "unknown advisory")
                ecosystem = want_ecosystem(record, bspot)
                record["package"] = want_name(record, "package", bspot)
                record["version"] = want_version(record, "version", bspot, ecosystem)
                for name in ("opened_day", "fix_by"):
                    if not is_int(record[name]) or record[name] < 0:
                        _bad(bspot, f"{name} must be an integer 0 or more")

    # ---- stage-2 document -------------------------------------------------------------------

    @staticmethod
    def _validate_stage2_document(doc, stage3: bool = False, stage4: bool = False) -> None:
        where = "document"
        names = {"format", "max_day", "teams", "deployments", "tokens", "all_tokens",
                 "releases", "advisories", "exposures", "exposure_history", "plans",
                 "idempotency", "yanks", "freezes", "scan_events", "change_events",
                 "token_events"}
        if stage3:
            names.add("history")
        if stage4:
            names.add("stage4")
        team_ids, deployment_ids, tokens = Model._check_base(doc, where, names)
        Model._check_tokens_consistency(doc, where, team_ids, tokens)
        release_fields = {"ecosystem", "package", "version", "day"}
        if stage3:
            release_fields.add("requires")
        releases = Model._rows(doc, "releases", release_fields, release_fields, where)
        release_orders: dict = {}
        for release in releases:
            spot = f"{where}.releases"
            ecosystem = want_ecosystem(release, spot)
            release["package"] = want_name(release, "package", spot)
            release["version"] = want_version(release, "version", spot, ecosystem)
            if not is_int(release["day"]) or release["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            if stage3:
                release["requires"] = Model.validate_requires(
                    release["requires"], spot, ecosystem, release["package"])
            key = package_key(ecosystem, release["package"])
            at = order(ecosystem, release["version"])
            if key in release_orders and at in release_orders[key]:
                _bad(spot, "the same version is released twice")
            release_orders.setdefault(key, set()).add(at)
        advisory_fields = {"advisory_id", "ecosystem", "package", "ranges", "severity",
                           "likelihood", "published_day", "exploited_day"}
        if stage4:
            advisory_fields |= {"amended_day", "withdrawn_day"}
        advisories = Model._rows(doc, "advisories", advisory_fields, advisory_fields, where)
        advisory_ids, advisory_parsed = set(), {}
        for advisory in advisories:
            spot = f"{where}.advisories"
            advisory["advisory_id"] = want_id(advisory, "advisory_id", spot)
            ecosystem = want_ecosystem(advisory, spot)
            advisory["package"] = want_name(advisory, "package", spot)
            _normalized, parsed = want_ranges(advisory, spot, ecosystem)
            advisory_parsed[advisory["advisory_id"]] = parsed
            if not is_int(advisory["severity"]) or not 0 <= advisory["severity"] <= 100:
                _bad(spot, "severity must be an integer 0..100")
            if not is_int(advisory["likelihood"]) or not 0 <= advisory["likelihood"] <= 1000:
                _bad(spot, "likelihood must be an integer 0..1000")
            day_fields = ["published_day", "exploited_day"]
            if stage4:
                day_fields += ["amended_day", "withdrawn_day"]
            for key in day_fields:
                value = advisory[key]
                if value is not None and (not is_int(value) or value < 0):
                    _bad(spot, f"{key} must be an integer or null")
            if advisory["exploited_day"] is not None \
                    and advisory["exploited_day"] < advisory["published_day"]:
                _bad(spot, "exploited_day precedes published_day")
            if advisory["advisory_id"] in advisory_ids:
                _bad(spot, "advisory_id repeated")
            advisory_ids.add(advisory["advisory_id"])
        exposure_fields = {"deployment_id", "advisory_id", "ecosystem", "package", "version",
                           "opened_day", "fix_by", "exploited", "overdue", "closed_day"}
        exposures = Model._rows(
            doc, "exposures", exposure_fields,
            {"deployment_id", "advisory_id", "ecosystem", "package", "version", "opened_day",
             "fix_by"}, where)
        exposure_keys = set()
        for record in exposures:
            spot = f"{where}.exposures"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            record["advisory_id"] = want_id(record, "advisory_id", spot)
            record["ecosystem"] = want_ecosystem(record, spot)
            record["package"] = want_name(record, "package", spot)
            record["version"] = want_version(record, "version", spot, record["ecosystem"])
            for key in ("opened_day", "fix_by"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            for derived in ("exploited", "overdue"):
                if derived in record and not isinstance(record[derived], bool):
                    _bad(spot, f"{derived} must be a boolean")
            key = (record["deployment_id"], record["advisory_id"])
            if key in exposure_keys:
                _bad(spot, "exposure repeated")
            exposure_keys.add(key)
        history = Model._rows(doc, "exposure_history", exposure_fields,
                              {"deployment_id", "advisory_id", "ecosystem", "package",
                               "version", "opened_day", "fix_by", "closed_day"}, where)
        for record in history:
            spot = f"{where}.exposure_history"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            record["advisory_id"] = want_id(record, "advisory_id", spot)
            record["ecosystem"] = want_ecosystem(record, spot)
            record["package"] = want_name(record, "package", spot)
            record["version"] = want_version(record, "version", spot, record["ecosystem"])
            for key in ("opened_day", "fix_by", "closed_day"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            for derived in ("exploited", "overdue"):
                if derived in record and not isinstance(record[derived], bool):
                    _bad(spot, f"{derived} must be a boolean")
        plans = Model._rows(doc, "plans", {"day", "slots", "upgrades"},
                            {"day", "slots", "upgrades"}, where)
        plan_days = set()
        for plan in plans:
            spot = f"{where}.plans"
            if not is_int(plan["day"]) or plan["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            if not is_int(plan["slots"]) or not 0 <= plan["slots"] <= 1000:
                _bad(spot, "slots must be an integer 0..1000")
            upgrades = plan["upgrades"]
            if not isinstance(upgrades, list):
                _bad(spot, "upgrades must be a list")
            seen_pairs, groups, taken = set(), set(), 0
            for upgrade in upgrades:
                uspot = f"{spot}.upgrades"
                require_object(upgrade, {"deployment_id", "ecosystem", "package", "version"},
                               {"deployment_id", "ecosystem", "package", "version"}, uspot)
                upgrade["deployment_id"] = want_id(upgrade, "deployment_id", uspot)
                if upgrade["deployment_id"] not in deployment_ids:
                    _bad(uspot, "upgrade names an unknown deployment")
                ecosystem = want_ecosystem(upgrade, uspot)
                upgrade["package"] = want_name(upgrade, "package", uspot)
                upgrade["version"] = want_version(upgrade, "version", uspot, ecosystem)
                if order(ecosystem, upgrade["version"]) \
                        not in release_orders.get(package_key(ecosystem,
                                                              upgrade["package"]), set()):
                    _bad(uspot, "upgrade names a version that is not released")
                pair = (upgrade["deployment_id"], ecosystem, upgrade["package"])
                if pair in seen_pairs:
                    _bad(uspot, "upgrade repeated for a deployment and package")
                seen_pairs.add(pair)
                if ecosystem != "plain":
                    group = (ecosystem, upgrade["package"],
                             order(ecosystem, upgrade["version"]))
                    if group in groups:
                        continue
                    groups.add(group)
                    taken += 1
                else:
                    taken += 1
            if taken > plan["slots"]:
                _bad(spot, "more slots than the plan has")
            if plan["day"] in plan_days:
                _bad(spot, "day repeated")
            plan_days.add(plan["day"])
        yanks = Model._rows(doc, "yanks", {"ecosystem", "package", "version", "day"},
                            {"ecosystem", "package", "version", "day"}, where)
        yank_orders: dict = {}
        for record in yanks:
            spot = f"{where}.yanks"
            ecosystem = want_ecosystem(record, spot)
            record["package"] = want_name(record, "package", spot)
            record["version"] = want_version(record, "version", spot, ecosystem)
            if not is_int(record["day"]) or record["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            key = package_key(ecosystem, record["package"])
            at = order(ecosystem, record["version"])
            if at not in release_orders.get(key, set()):
                _bad(spot, "a yank names a version that is not released")
            if key in yank_orders and at in yank_orders[key]:
                _bad(spot, "the same version is yanked twice")
            yank_orders.setdefault(key, set()).add(at)
        freezes = Model._rows(doc, "freezes",
                              {"deployment_id", "from", "until", "day"},
                              {"deployment_id", "from", "until", "day"}, where)
        for record in freezes:
            spot = f"{where}.freezes"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            if record["deployment_id"] not in deployment_ids:
                _bad(spot, "freeze names an unknown deployment")
            for key in ("from", "until", "day"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            if record["from"] < record["day"] or record["until"] < record["from"]:
                _bad(spot, "day <= from <= until is required")
        callers = {"feed", "scanner", "ops"} | {f"team:{t}" for t in team_ids}
        Model._check_idempotency(doc, where, callers)
        Model._check_events(doc, where, deployment_ids, stage4=stage4)
        if stage3:
            Model._check_history(doc, where, deployment_ids, advisory_ids)

        # Self-consistency: the document must be one this service could have produced.
        recorded_days = [release["day"] for release in releases]
        for advisory in advisories:
            recorded_days.append(advisory["published_day"])
            if advisory["exploited_day"] is not None:
                recorded_days.append(advisory["exploited_day"])
        recorded_days += [event["day"] for event in doc["scan_events"]]
        recorded_days += [event["day"] for event in doc["change_events"]]
        recorded_days += [event["day"] for event in doc["token_events"]]
        recorded_days += [plan["day"] for plan in plans]
        recorded_days += [record["day"] for record in yanks]
        recorded_days += [record["day"] for record in freezes]
        if not stage4:
            if recorded_days:
                if max(recorded_days) != doc["max_day"]:
                    _bad(where, "max_day disagrees with the recorded operations")
            elif doc["max_day"] != 0:
                _bad(where, "max_day disagrees with the recorded operations")
        deployment_by_id = {deployment["deployment_id"]: deployment for deployment in
                            doc["deployments"]}
        advisory_by_id = {advisory["advisory_id"]: advisory for advisory in advisories}
        for record in list(exposures) + list(history):
            spot = f"{where}.exposures"
            advisory = advisory_by_id.get(record["advisory_id"])
            deployment = deployment_by_id.get(record["deployment_id"])
            if advisory is None or deployment is None:
                _bad(spot, "exposure names an unknown deployment or advisory")
            if record["ecosystem"] != advisory["ecosystem"] \
                    or record["package"] != advisory["package"]:
                _bad(spot, "exposure package differs from its advisory's")
            if not stage4 and record["fix_by"] != \
                    record["opened_day"] + fix_days(advisory["severity"]):
                _bad(spot, "fix_by disagrees with the advisory's severity")
            if not stage4 and not versions.inside(
                    record["ecosystem"], record["version"],
                    advisory_parsed[record["advisory_id"]]):
                _bad(spot, "exposure version lies outside its advisory's ranges")
            if record["opened_day"] > doc["max_day"]:
                _bad(spot, "an exposure opened after the highest accepted day")
        for record in exposures:
            running = deployment_by_id[record["deployment_id"]]["running"] or {}
            if running.get(package_key(record["ecosystem"], record["package"])) \
                    != record["version"]:
                _bad(f"{where}.exposures",
                     "exposure version differs from what the deployment runs")
        for record in history:
            if record["closed_day"] < record["opened_day"]:
                _bad(f"{where}.exposure_history", "closed_day precedes opened_day")

    @staticmethod
    def _validate_stage4_history(doc) -> None:
        """Validate the acceptance-ordered part of a native stage-4 document."""
        where = "document.stage4"
        extra = doc["stage4"]
        names = {"sequence", "legacy_floor", "request_events", "advisory_events",
                 "exploit_events", "acceptances", "timelines", "base_timelines"}
        require_object(extra, names, names, where)
        if not is_int(extra["sequence"]) or extra["sequence"] < 0:
            _bad(where, "sequence must be an integer 0 or more")
        sequence = extra["sequence"]
        floor = extra["legacy_floor"]
        if not is_int(floor) or floor < -1 or floor > doc["max_day"]:
            _bad(where, "legacy_floor must be -1 or a recorded day")
        advisories = {record["advisory_id"]: record for record in doc["advisories"]}
        deployment_ids = {record["deployment_id"] for record in doc["deployments"]}

        def event_day_seq(event, spot):
            if not is_int(event["day"]) or not 0 <= event["day"] <= doc["max_day"]:
                _bad(spot, "day must be a recorded day")
            if not is_int(event["seq"]) or not 0 <= event["seq"] <= sequence:
                _bad(spot, "seq is out of range")

        requests = extra["request_events"]
        if not isinstance(requests, list):
            _bad(where, "request_events must be a list")
        previous = -1
        for index, event in enumerate(requests):
            spot = f"{where}.request_events[{index}]"
            require_object(event, {"day", "seq"}, {"day", "seq"}, spot)
            event_day_seq(event, spot)
            if event["seq"] <= previous:
                _bad(spot, "acceptance sequence must be increasing")
            previous = event["seq"]
        if sequence and (not requests or requests[-1]["seq"] != sequence):
            _bad(where, "sequence disagrees with request_events")
        if requests and max(event["day"] for event in requests) != doc["max_day"]:
            _bad(where, "max_day disagrees with request_events")

        events = extra["advisory_events"]
        if not isinstance(events, list):
            _bad(where, "advisory_events must be a list")
        for index, event in enumerate(events):
            spot = f"{where}.advisory_events[{index}]"
            kind = event.get("kind") if isinstance(event, dict) else None
            allowed = {"advisory_id", "kind", "day", "seq"}
            required = set(allowed)
            if kind in ("publish", "amend"):
                allowed |= {"ranges", "severity"}
                required |= {"ranges", "severity"}
            elif kind != "withdraw":
                _bad(spot, "kind must be publish, amend or withdraw")
            require_object(event, allowed, required, spot)
            if event["advisory_id"] not in advisories:
                _bad(spot, "unknown advisory")
            event_day_seq(event, spot)
            if kind != "withdraw":
                ecosystem = advisories[event["advisory_id"]]["ecosystem"]
                want_ranges(event, spot, ecosystem)
                if not is_int(event["severity"]) or not 0 <= event["severity"] <= 100:
                    _bad(spot, "severity must be an integer 0..100")

        exploits = extra["exploit_events"]
        if not isinstance(exploits, list):
            _bad(where, "exploit_events must be a list")
        for index, event in enumerate(exploits):
            spot = f"{where}.exploit_events[{index}]"
            fields = {"advisory_id", "day", "seq", "exploited_day"}
            require_object(event, fields, fields, spot)
            if event["advisory_id"] not in advisories:
                _bad(spot, "unknown advisory")
            event_day_seq(event, spot)
            if not is_int(event["exploited_day"]) or event["exploited_day"] < 0:
                _bad(spot, "exploited_day must be an integer 0 or more")

        acceptances = extra["acceptances"]
        if not isinstance(acceptances, list):
            _bad(where, "acceptances must be a list")
        for index, record in enumerate(acceptances):
            spot = f"{where}.acceptances[{index}]"
            fields = {"deployment_id", "advisory_id", "from", "until", "seq"}
            require_object(record, fields, fields, spot)
            if record["deployment_id"] not in deployment_ids \
                    or record["advisory_id"] not in advisories:
                _bad(spot, "unknown deployment or advisory")
            for key in ("from", "until"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            if record["until"] < record["from"]:
                _bad(spot, "until precedes from")
            if not is_int(record["seq"]) or not 0 <= record["seq"] <= sequence:
                _bad(spot, "seq is out of range")

        def check_timelines(value, spot):
            if not isinstance(value, dict) or not set(value) <= deployment_ids:
                _bad(spot, "timelines must be an object keyed by known deployments")
            for deployment_id, live in value.items():
                lspot = f"{spot}.{deployment_id}"
                fields = {"running", "held", "made", "via"}
                require_object(live, fields, fields, lspot)
                if not isinstance(live["running"], dict) or not isinstance(live["via"], dict) \
                        or not isinstance(live["held"], dict) or not isinstance(live["made"], list):
                    _bad(lspot, "invalid timeline containers")
                made = {}
                for record in live["made"]:
                    rfields = {"eid", "advisory_id", "key", "opened_day",
                               "closed_day", "changes"}
                    require_object(record, rfields, rfields, lspot)
                    if not is_int(record["eid"]) or record["eid"] in made:
                        _bad(lspot, "invalid or repeated exposure eid")
                    advisory = advisories.get(record["advisory_id"])
                    if advisory is None:
                        _bad(lspot, "unknown advisory")
                    if record["key"] != package_key(advisory["ecosystem"], advisory["package"]):
                        _bad(lspot, "exposure package differs from advisory")
                    if not is_int(record["opened_day"]) or record["opened_day"] < 0:
                        _bad(lspot, "opened_day must be an integer 0 or more")
                    closed = record["closed_day"]
                    if closed is not None and (not is_int(closed) or closed < record["opened_day"]):
                        _bad(lspot, "invalid closed_day")
                    if not isinstance(record["changes"], list) or not record["changes"]:
                        _bad(lspot, "an exposure needs changes")
                    for change in record["changes"]:
                        if not isinstance(change, list) or len(change) != 3 \
                                or not is_int(change[0]) or change[0] < 0 \
                                or not is_version(advisory["ecosystem"], change[1]) \
                                or not isinstance(change[2], list):
                            _bad(lspot, "invalid exposure change")
                    made[record["eid"]] = record
                for advisory_id, record in live["held"].items():
                    if advisory_id not in advisories or not isinstance(record, dict) \
                            or record.get("eid") not in made:
                        _bad(lspot, "held exposure is not in made")

        check_timelines(extra["timelines"], f"{where}.timelines")
        check_timelines(extra["base_timelines"], f"{where}.base_timelines")

    # ---- stage-1 document -------------------------------------------------------------------

    @staticmethod
    def _validate_stage1_document(doc) -> None:
        where = "document"
        names = {"format", "max_day", "teams", "deployments", "tokens", "all_tokens",
                 "releases", "advisories", "exposures", "exposure_history", "plans",
                 "idempotency", "scan_events", "change_events", "token_events"}
        team_ids, deployment_ids, tokens = Model._check_base(doc, where, names,
                                                             plain_running=True)
        Model._check_tokens_consistency(doc, where, team_ids, tokens)
        releases = Model._rows(doc, "releases", {"package", "version", "day"},
                               {"package", "version", "day"}, where)
        release_seen = set()
        for release in releases:
            spot = f"{where}.releases"
            release["package"] = want_name(release, "package", spot)
            if not is_version("plain", release.get("version")):
                _bad(spot, "version must be a plain version")
            if not is_int(release["day"]) or release["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            pair = (release["package"], release["version"])
            if pair in release_seen:
                _bad(spot, "release repeated")
            release_seen.add(pair)
        advisories = Model._rows(
            doc, "advisories",
            {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day",
             "exploited_day"},
            {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day",
             "exploited_day"}, where)
        advisory_ids = set()
        for advisory in advisories:
            spot = f"{where}.advisories"
            advisory["advisory_id"] = want_id(advisory, "advisory_id", spot)
            advisory["package"] = want_name(advisory, "package", spot)
            want_ranges(advisory, spot, "plain")
            if not is_int(advisory["severity"]) or not 0 <= advisory["severity"] <= 100:
                _bad(spot, "severity must be an integer 0..100")
            if not is_int(advisory["likelihood"]) or not 0 <= advisory["likelihood"] <= 1000:
                _bad(spot, "likelihood must be an integer 0..1000")
            for key in ("published_day", "exploited_day"):
                value = advisory[key]
                if value is not None and (not is_int(value) or value < 0):
                    _bad(spot, f"{key} must be an integer or null")
            if advisory["exploited_day"] is not None \
                    and advisory["exploited_day"] < advisory["published_day"]:
                _bad(spot, "exploited_day precedes published_day")
            if advisory["advisory_id"] in advisory_ids:
                _bad(spot, "advisory_id repeated")
            advisory_ids.add(advisory["advisory_id"])
        exposure_fields = {"deployment_id", "advisory_id", "package", "version", "opened_day",
                           "fix_by", "exploited", "overdue", "closed_day"}
        exposures = Model._rows(doc, "exposures", exposure_fields,
                                {"deployment_id", "advisory_id", "package", "version",
                                 "opened_day", "fix_by"}, where)
        exposure_keys = set()
        for record in exposures:
            spot = f"{where}.exposures"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            record["advisory_id"] = want_id(record, "advisory_id", spot)
            if record["deployment_id"] not in deployment_ids:
                _bad(spot, "exposure names an unknown deployment")
            if record["advisory_id"] not in advisory_ids:
                _bad(spot, "exposure names an unknown advisory")
            record["package"] = want_name(record, "package", spot)
            if not is_version("plain", record.get("version")):
                _bad(spot, "version must be a plain version")
            for key in ("opened_day", "fix_by"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            for derived in ("exploited", "overdue"):
                if derived in record and not isinstance(record[derived], bool):
                    _bad(spot, f"{derived} must be a boolean")
            key = (record["deployment_id"], record["advisory_id"])
            if key in exposure_keys:
                _bad(spot, "exposure repeated")
            exposure_keys.add(key)
        history = Model._rows(doc, "exposure_history", exposure_fields,
                              {"deployment_id", "advisory_id", "package", "version",
                               "opened_day", "fix_by", "closed_day"}, where)
        for record in history:
            spot = f"{where}.exposure_history"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            record["advisory_id"] = want_id(record, "advisory_id", spot)
            record["package"] = want_name(record, "package", spot)
            if not is_version("plain", record.get("version")):
                _bad(spot, "version must be a plain version")
            for key in ("opened_day", "fix_by", "closed_day"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
        plans = Model._rows(doc, "plans", {"day", "slots", "upgrades"},
                            {"day", "slots", "upgrades"}, where)
        plan_days = set()
        for plan in plans:
            spot = f"{where}.plans"
            if not is_int(plan["day"]) or plan["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            if not is_int(plan["slots"]) or not 0 <= plan["slots"] <= 1000:
                _bad(spot, "slots must be an integer 0..1000")
            upgrades = plan["upgrades"]
            if not isinstance(upgrades, list):
                _bad(spot, "upgrades must be a list")
            seen_pairs = set()
            for upgrade in upgrades:
                uspot = f"{spot}.upgrades"
                require_object(upgrade, {"deployment_id", "package", "version"},
                               {"deployment_id", "package", "version"}, uspot)
                upgrade["deployment_id"] = want_id(upgrade, "deployment_id", uspot)
                if upgrade["deployment_id"] not in deployment_ids:
                    _bad(uspot, "upgrade names an unknown deployment")
                upgrade["package"] = want_name(upgrade, "package", uspot)
                if not is_version("plain", upgrade.get("version")):
                    _bad(uspot, "version must be a plain version")
                pair = (upgrade["deployment_id"], upgrade["package"])
                if pair in seen_pairs:
                    _bad(uspot, "upgrade repeated for a deployment and package")
                seen_pairs.add(pair)
            if plan["day"] in plan_days:
                _bad(spot, "day repeated")
            plan_days.add(plan["day"])
            if len(upgrades) > plan["slots"]:
                _bad(spot, "more upgrades than slots")
        callers = {"feed", "scanner", "ops"} | {f"team:{t}" for t in team_ids}
        Model._check_idempotency(doc, where, callers)
        Model._check_events(doc, where, deployment_ids)

        recorded_days = [release["day"] for release in releases]
        for advisory in advisories:
            recorded_days.append(advisory["published_day"])
            if advisory["exploited_day"] is not None:
                recorded_days.append(advisory["exploited_day"])
        recorded_days += [event["day"] for event in doc["scan_events"]]
        recorded_days += [event["day"] for event in doc["change_events"]]
        recorded_days += [event["day"] for event in doc["token_events"]]
        recorded_days += [plan["day"] for plan in plans]
        if recorded_days:
            if max(recorded_days) != doc["max_day"]:
                _bad(where, "max_day disagrees with the recorded operations")
        elif doc["max_day"] != 0:
            _bad(where, "max_day disagrees with the recorded operations")
        deployment_by_id = {deployment["deployment_id"]: deployment for deployment in
                            doc["deployments"]}
        advisory_by_id = {advisory["advisory_id"]: advisory for advisory in advisories}
        for record in list(exposures) + list(history):
            spot = f"{where}.exposures"
            advisory = advisory_by_id.get(record["advisory_id"])
            deployment = deployment_by_id.get(record["deployment_id"])
            if advisory is None or deployment is None:
                _bad(spot, "exposure names an unknown deployment or advisory")
            if record["package"] != advisory["package"]:
                _bad(spot, "exposure package differs from its advisory's package")
            if record["fix_by"] != record["opened_day"] + fix_days(advisory["severity"]):
                _bad(spot, "fix_by disagrees with the advisory's severity")
            if not versions.inside("plain", record["version"],
                                   [(None if item["introduced"] is None
                                     else order("plain", item["introduced"]),
                                     None if item["fixed"] is None
                                     else order("plain", item["fixed"]))
                                    for item in advisory["ranges"]]):
                _bad(spot, "exposure version lies outside its advisory's ranges")
            if record["opened_day"] > doc["max_day"]:
                _bad(spot, "an exposure opened after the highest accepted day")
        for record in exposures:
            running = deployment_by_id[record["deployment_id"]]["running"] or {}
            if running.get(record["package"]) != record["version"]:
                _bad(f"{where}.exposures",
                     "exposure version differs from what the deployment runs")
        for record in history:
            if record["closed_day"] < record["opened_day"]:
                _bad(f"{where}.exposure_history", "closed_day precedes opened_day")