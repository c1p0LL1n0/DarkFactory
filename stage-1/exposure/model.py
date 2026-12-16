"""State and business logic of the Exposure stage-1 service.

The model holds the whole service state in memory and records every change as a
journal operation; the store flushes the journal to SQLite in one transaction so a
committed response is durable before it is sent. Days are integers taken from
requests only; all version arithmetic is exact.
"""

from __future__ import annotations

import bisect
import functools
import re

VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

FORMAT = "exposure-stage1-v1"

FEED, SCANNER, OPS = "feed", "scanner", "ops"


class ApiError(Exception):
    """An error with the status and code the spec names for it."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@functools.lru_cache(maxsize=65536)
def version_tuple(text: str) -> tuple:
    """A version as comparable numbers (spec §3).`text` is validated before use."""
    major, minor, patch = text.split(".")
    return (int(major), int(minor), int(patch))


def is_version(text) -> bool:
    return isinstance(text, str) and VERSION_RE.fullmatch(text) is not None


def is_name(text) -> bool:
    return isinstance(text, str) and PACKAGE_RE.fullmatch(text) is not None


def is_id(text) -> bool:
    return isinstance(text, str) and ID_RE.fullmatch(text) is not None


def is_int(value) -> bool:
    """A JSON integer: never a bool, never a float."""
    return type(value) is int


def inside(vt: tuple, parsed_ranges) -> bool:
    """Whether a version (as a tuple) lies inside any parsed range (spec §3)."""
    for introduced, fixed in parsed_ranges:
        if (introduced is None or vt >= introduced) and (fixed is None or vt < fixed):
            return True
    return False


def fix_days(severity: int) -> int:
    """Days from opening to fix-by, by severity band (spec §9)."""
    if severity >= 90:
        return 7
    if severity >= 70:
        return 30
    if severity >= 40:
        return 90
    return 180


def weight(criticality: int, severity: int, exploited_day, day: int, fix_by: int) -> int:
    """An open exposure's weight on `day` (spec §11)."""
    value = criticality * severity
    if exploited_day is not None and exploited_day <= day:
        value *= 10
    if day > fix_by:
        value *= 5
    return value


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


def want_version(obj, key: str, where: str) -> str:
    value = obj[key]
    if not is_version(value):
        _bad(where, f"{key} must be a version MAJOR.MINOR.PATCH")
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


def want_ranges(obj, where: str):
    """Validated ranges: the normalized list plus the parsed tuples (spec §3)."""
    value = obj["ranges"]
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        _bad(where, "ranges must hold 1 to 10 ranges")
    normalized, parsed = [], []
    for index, item in enumerate(value):
        spot = f"{where}.ranges[{index}]"
        require_object(item, {"introduced", "fixed"}, {"introduced", "fixed"}, spot)
        introduced, fixed = item["introduced"], item["fixed"]
        if introduced is not None and not is_version(introduced):
            _bad(spot, "introduced must be a version or null")
        if fixed is not None and not is_version(fixed):
            _bad(spot, "fixed must be a version or null")
        if introduced is not None and fixed is not None \
                and version_tuple(introduced) >= version_tuple(fixed):
            _bad(spot, "introduced must be older than fixed")
        normalized.append({"introduced": introduced, "fixed": fixed})
        parsed.append((None if introduced is None else version_tuple(introduced),
                       None if fixed is None else version_tuple(fixed)))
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
        self.releases: dict = {}              # package -> [(vt, version, day)] sorted by vt
        self.rel_vts: dict = {}               # package -> [vt] sorted (parallel to releases)
        self.released_set: dict = {}          # package -> {version}
        self.advisories: dict = {}            # advisory_id -> record
        self.advisories_by_pkg: dict = {}     # package -> [advisory_id]
        self.running_by_pkg: dict = {}        # package -> {deployment_id}
        self.exposures: dict = {}             # (deployment_id, advisory_id) -> open record
        self.exposure_history: list = []      # closed exposure records
        self.plans: dict = {}                 # day -> plan record
        self.idempotency: dict = {}           # (caller, key) -> completed response record
        self.scan_events: list = []
        self.change_events: list = []
        self.token_events: list = []

    def _journal(self, *operation) -> None:
        self.journal.append(operation)

    # ---- body validation (spec §3, §4 and each endpoint's section) -----------------------

    @staticmethod
    def validate_release(body) -> dict:
        where = "body"
        require_object(body, {"package", "version", "day"}, {"package", "version", "day"}, where)
        return {"package": want_name(body, "package", where),
                "version": want_version(body, "version", where),
                "day": want_int(body, "day", where, low=0)}

    @staticmethod
    def validate_advisory(body) -> dict:
        where = "body"
        require_object(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
                       {"advisory_id", "package", "ranges", "severity", "likelihood", "day"}, where)
        normalized, parsed = want_ranges(body, where)
        return {"advisory_id": want_id(body, "advisory_id", where),
                "package": want_name(body, "package", where),
                "ranges": normalized, "ranges_parsed": parsed,
                "severity": want_int(body, "severity", where, low=0, high=100),
                "likelihood": want_int(body, "likelihood", where, low=0, high=1000),
                "day": want_int(body, "day", where, low=0)}

    @staticmethod
    def validate_exploited(body) -> dict:
        where = "body"
        require_object(body, {"day"}, {"day"}, where)
        return {"day": want_int(body, "day", where, low=0)}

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
            spot = f"{where}.packages[{index}]"
            require_object(item, {"package", "version"}, {"package", "version"}, spot)
            name = want_name(item, "package", spot)
            version = want_version(item, "version", spot)
            if name in seen:
                _bad(where, f"package {name!r} is listed twice")
            seen.add(name)
            normalized.append({"package": name, "version": version})
        return {"day": day, "packages": normalized}

    @staticmethod
    def validate_change(body) -> dict:
        where = "body"
        require_object(body, {"day", "criticality", "windows"}, {"day"}, where)
        for key in body:
            if key not in ("day", "criticality", "windows"):
                _bad(where, f"unexpected field {key!r}")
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
        return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
                "criticality": dep["criticality"], "windows": list(dep["windows"]),
                "packages": [{"package": name, "version": version}
                             for name, version in sorted(running.items())],
                "last_scan_day": dep["last_scan_day"]}

    def advisory_row(self, advisory: dict) -> dict:
        return {"advisory_id": advisory["advisory_id"], "package": advisory["package"],
                "ranges": advisory["ranges"], "severity": advisory["severity"],
                "likelihood": advisory["likelihood"],
                "published_day": advisory["published_day"],
                "exploited_day": advisory["exploited_day"]}

    def exposure_row(self, record: dict) -> dict:
        advisory = self.advisories[record["advisory_id"]]
        return {"deployment_id": record["deployment_id"], "advisory_id": record["advisory_id"],
                "package": record["package"], "version": record["version"],
                "opened_day": record["opened_day"], "fix_by": record["fix_by"],
                "exploited": advisory["exploited_day"] is not None,
                "overdue": self.max_day > record["fix_by"]}

    # ---- common checks ------------------------------------------------------------------

    def complete_request(self, caller: str, key: str, path: str, body: str, status: int,
                         response) -> None:
        """Record the completed response of an idempotent request (§12)."""
        record = {"caller": caller, "key": key, "path": path, "body": body,
                  "status": status, "response": response}
        self.idempotency[(caller, key)] = record
        self._journal("ido_put", caller, key, record)

    def _stale(self, day: int) -> None:
        if day < self.max_day:
            raise ApiError(409, "stale_time",
                           f"day {day} is lower than the highest accepted day {self.max_day}")

    def _accept(self, day: int) -> None:
        if day > self.max_day:
            self.max_day = day
            self._journal("meta", "max_day", str(day))

    def _open_exposure(self, deployment_id: str, advisory_id: str, package: str, version: str,
                       day: int) -> None:
        advisory = self.advisories[advisory_id]
        record = {"deployment_id": deployment_id, "advisory_id": advisory_id,
                  "package": package, "version": version, "opened_day": day,
                  "fix_by": day + fix_days(advisory["severity"])}
        self.exposures[(deployment_id, advisory_id)] = record
        self._journal("exp_put", deployment_id, advisory_id, record)

    def _close_exposure(self, key, day: int) -> None:
        record = self.exposures.pop(key)
        closed = dict(record)
        closed["closed_day"] = day
        self.exposure_history.append(closed)
        self._journal("exp_del", key[0], key[1])
        self._journal("exp_hist_put", closed)

    # ---- mutating operations ---------------------------------------------------------------

    def op_release(self, data: dict):
        self._stale(data["day"])
        package, version = data["package"], data["version"]
        if version in self.released_set.get(package, ()):
            raise ApiError(409, "already_released",
                           f"{package} {version} is already released")
        entry = (version_tuple(version), version, data["day"])
        releases = self.releases.setdefault(package, [])
        bisect.insort(releases, entry)
        self.rel_vts.setdefault(package, []).append(entry[0])
        self.rel_vts[package].sort()
        self.released_set.setdefault(package, set()).add(version)
        self._journal("release_put", package, version, data["day"])
        self._accept(data["day"])
        return 201, {"release": {"package": package, "version": version, "day": data["day"]}}

    def op_advisory(self, data: dict):
        self._stale(data["day"])
        advisory_id = data["advisory_id"]
        if advisory_id in self.advisories:
            raise ApiError(409, "already_exists", f"advisory {advisory_id} already exists")
        advisory = {"advisory_id": advisory_id, "package": data["package"],
                    "ranges": data["ranges"], "ranges_parsed": data["ranges_parsed"],
                    "severity": data["severity"], "likelihood": data["likelihood"],
                    "published_day": data["day"], "exploited_day": None}
        self.advisories[advisory_id] = advisory
        self.advisories_by_pkg.setdefault(data["package"], []).append(advisory_id)
        self._journal("adv_put", advisory_id, advisory)
        # A deployment running the package at a version inside a range is exposed from now.
        for deployment_id in sorted(self.running_by_pkg.get(data["package"], ())):
            dep = self.deployments[deployment_id]
            version = (dep["running"] or {}).get(data["package"])
            if version is not None and inside(version_tuple(version), advisory["ranges_parsed"]):
                if (deployment_id, advisory_id) not in self.exposures:
                    self._open_exposure(deployment_id, advisory_id, data["package"], version,
                                        data["day"])
        self._accept(data["day"])
        return 201, {"advisory": self.advisory_row(advisory)}

    def op_exploited(self, advisory_id: str, data: dict):
        self._stale(data["day"])
        advisory = self.advisories[advisory_id]
        if advisory["exploited_day"] is not None:
            raise ApiError(409, "already_exploited",
                           f"advisory {advisory_id} is already flagged exploited")
        advisory["exploited_day"] = data["day"]
        self._journal("adv_put", advisory_id, advisory)
        self._accept(data["day"])
        return 200, {"advisory": self.advisory_row(advisory)}

    def op_scan(self, deployment_id: str, data: dict):
        self._stale(data["day"])
        dep = self.deployments[deployment_id]
        day = data["day"]
        for item in data["packages"]:
            if item["version"] not in self.released_set.get(item["package"], ()):
                raise ApiError(409, "unknown_release",
                               f"{item['package']} {item['version']} has not been released")
        new_running = {item["package"]: item["version"] for item in data["packages"]}
        old_running = dep["running"] or {}
        # Exposures follow what runs: open, close or update (spec §1 rule 2, §9).
        for package in set(old_running) | set(new_running):
            for advisory_id in self.advisories_by_pkg.get(package, ()):
                advisory = self.advisories[advisory_id]
                key = (deployment_id, advisory_id)
                old_version = old_running.get(package)
                new_version = new_running.get(package)
                held_old = old_version is not None \
                    and inside(version_tuple(old_version), advisory["ranges_parsed"])
                held_new = new_version is not None \
                    and inside(version_tuple(new_version), advisory["ranges_parsed"])
                if held_new and not held_old:
                    self._open_exposure(deployment_id, advisory_id, package, new_version, day)
                elif held_old and not held_new:
                    self._close_exposure(key, day)
                elif held_old and held_new:
                    record = self.exposures[key]
                    record["version"] = new_version
                    self._journal("exp_put", deployment_id, advisory_id, record)
        dep["running"] = new_running
        dep["last_scan_day"] = day
        for package in old_running:
            holders = self.running_by_pkg.get(package)
            if holders is not None:
                holders.discard(deployment_id)
        for package in new_running:
            self.running_by_pkg.setdefault(package, set()).add(deployment_id)
        self._journal("dep_put", deployment_id, dep)
        self.scan_events.append({"deployment_id": deployment_id, "day": day,
                                 "packages": data["packages"]})
        self._journal("scan_event", deployment_id, day, data["packages"])
        self._accept(day)
        return 200, {"deployment": self.deployment_row(dep)}

    def op_change(self, deployment_id: str, data: dict):
        self._stale(data["day"])
        dep = self.deployments[deployment_id]
        day = data["day"]
        if "criticality" in data:
            dep["criticality"] = data["criticality"]
        if "windows" in data:
            dep["windows"] = list(data["windows"])
        event = {"deployment_id": deployment_id, "day": day}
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
        event = {"caller": caller, "old_token": old_token, "new_token": token, "day": day}
        self.token_events.append(event)
        self._journal("token_event", event)
        self._accept(day)
        return 200, {"token": {"team_id": team_id, "day": day}}

    def _oldest_closing(self, package: str, running: str, parsed_ranges):
        """The oldest released version newer than `running` outside every range, or None."""
        versions = self.rel_vts.get(package)
        if not versions:
            return None
        start = bisect.bisect_right(versions, version_tuple(running))
        for index in range(start, len(self.releases[package])):
            vt, version, _day = self.releases[package][index]
            if not inside(vt, parsed_ranges):
                return version
        return None

    def op_plan(self, data: dict):
        self._stale(data["day"])
        day, slots = data["day"], data["slots"]
        if day in self.plans:
            raise ApiError(409, "already_planned", f"a plan for day {day} already exists")
        # The starting policy (spec §14): rank open exposures on windowed deployments that a
        # newer released version would close by weight, then take closers in that order.
        candidates = []
        closing_cache = {}
        for key, record in self.exposures.items():
            deployment_id, advisory_id = key
            dep = self.deployments[deployment_id]
            if day % 7 not in dep["windows"]:
                continue
            advisory = self.advisories[advisory_id]
            cache_key = (advisory_id, record["version"])
            if cache_key in closing_cache:
                closer = closing_cache[cache_key]
            else:
                closer = self._oldest_closing(advisory["package"], record["version"],
                                              advisory["ranges_parsed"])
                closing_cache[cache_key] = closer
            if closer is None:
                continue
            value = weight(dep["criticality"], advisory["severity"], advisory["exploited_day"],
                           day, record["fix_by"])
            candidates.append((-value, deployment_id, advisory_id, closer))
        candidates.sort()
        upgrades, done = [], set()
        for _neg, deployment_id, advisory_id, closer in candidates:
            pair = (deployment_id, self.exposures[(deployment_id, advisory_id)]["package"])
            if pair in done:
                continue
            upgrades.append({"deployment_id": deployment_id, "package": pair[1],
                             "version": closer})
            done.add(pair)
            if len(upgrades) >= slots:
                break
        plan = {"day": day, "slots": slots, "upgrades": upgrades}
        self.plans[day] = plan
        self._journal("plan_put", day, plan)
        self._accept(day)
        return 201, {"plan": plan}

    # ---- reads ---------------------------------------------------------------------------

    def list_exposures(self, caller: str, deployment_id=None, limit: int = 100, after=None):
        team_id = caller[5:] if caller.startswith("team:") else None
        rows = []
        for key, record in self.exposures.items():
            dep = self.deployments[key[0]]
            if team_id is not None and dep["team_id"] != team_id:
                continue
            if deployment_id is not None and key[0] != deployment_id:
                continue
            if after is not None and key <= after:
                continue
            rows.append(key)
        rows.sort()
        page = rows[:limit]
        return {"exposures": [self.exposure_row(self.exposures[key]) for key in page],
                "has_more": len(rows) > limit}

    def get_summary(self) -> dict:
        day = self.max_day
        open_count = overdue = exploited_open = risk = 0
        for record in self.exposures.values():
            dep = self.deployments[record["deployment_id"]]
            advisory = self.advisories[record["advisory_id"]]
            open_count += 1
            if day > record["fix_by"]:
                overdue += 1
            if advisory["exploited_day"] is not None:
                exploited_open += 1
            risk += weight(dep["criticality"], advisory["severity"], advisory["exploited_day"],
                           day, record["fix_by"])
        return {"day": day, "open_exposures": open_count, "overdue": overdue,
                "exploited_open": exploited_open, "risk": risk}

    # ---- reset and state transfer (spec §4, §13) ------------------------------------------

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

    def to_document(self) -> dict:
        """The export document: everything an import needs to behave as this service would."""
        return {
            "format": FORMAT,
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
            "releases": [{"package": package, "version": version, "day": day}
                         for package in sorted(self.releases)
                         for _vt, version, day in self.releases[package]],
            "advisories": [self.advisory_row(self.advisories[key])
                           for key in sorted(self.advisories)],
            "exposures": [self.exposure_row(self.exposures[key])
                          for key in sorted(self.exposures)],
            "exposure_history": [dict(record) for record in self.exposure_history],
            "plans": [self.plans[key] for key in sorted(self.plans)],
            "idempotency": [self.idempotency[key]
                            for key in sorted(self.idempotency, key=lambda k: (k[0], k[1]))],
            "scan_events": [dict(event) for event in self.scan_events],
            "change_events": [dict(event) for event in self.change_events],
            "token_events": [dict(event) for event in self.token_events],
        }

    def apply_document(self, doc: dict) -> None:
        """Restore state from a validated export document."""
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
            package, version = release["package"], release["version"]
            entry = (version_tuple(version), version, release["day"])
            releases = self.releases.setdefault(package, [])
            bisect.insort(releases, entry)
            self.rel_vts.setdefault(package, []).append(entry[0])
            self.rel_vts[package].sort()
            self.released_set.setdefault(package, set()).add(version)
            self._journal("release_put", package, version, release["day"])
        for advisory in doc["advisories"]:
            normalized, parsed = [], []
            for item in advisory["ranges"]:
                normalized.append({"introduced": item["introduced"], "fixed": item["fixed"]})
                parsed.append((None if item["introduced"] is None
                               else version_tuple(item["introduced"]),
                               None if item["fixed"] is None
                               else version_tuple(item["fixed"])))
            record = {"advisory_id": advisory["advisory_id"], "package": advisory["package"],
                      "ranges": normalized, "ranges_parsed": parsed,
                      "severity": advisory["severity"], "likelihood": advisory["likelihood"],
                      "published_day": advisory["published_day"],
                      "exploited_day": advisory["exploited_day"]}
            self.advisories[record["advisory_id"]] = record
            self.advisories_by_pkg.setdefault(record["package"], []).append(record["advisory_id"])
            self._journal("adv_put", record["advisory_id"], record)
        for record in doc["deployments"]:
            entry = {"deployment_id": record["deployment_id"], "team_id": record["team_id"],
                     "criticality": record["criticality"], "windows": list(record["windows"]),
                     "running": dict(record["running"]) if record["running"] else None,
                     "last_scan_day": record["last_scan_day"]}
            self.deployments[entry["deployment_id"]] = entry
            self._journal("dep_put", entry["deployment_id"], entry)
            for package, version in (entry["running"] or {}).items():
                self.running_by_pkg.setdefault(package, set()).add(entry["deployment_id"])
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
        for event in doc["scan_events"]:
            self.scan_events.append(dict(event))
            self._journal("scan_event", event["deployment_id"], event["day"], event["packages"])
        for event in doc["change_events"]:
            self.change_events.append(dict(event))
            self._journal("change_event", event["deployment_id"], event["day"], event)
        for event in doc["token_events"]:
            self.token_events.append(dict(event))
            self._journal("token_event", event)

    # ---- import validation -----------------------------------------------------------------

    @staticmethod
    def validate_document(doc) -> None:
        """Reject anything this service did not produce, before any state changes."""
        where = "document"
        require_object(doc, {"format", "max_day", "teams", "deployments", "tokens", "all_tokens",
                             "releases", "advisories", "exposures", "exposure_history", "plans",
                             "idempotency", "scan_events", "change_events", "token_events"},
                       {"format", "max_day", "teams", "deployments", "tokens", "all_tokens",
                        "releases", "advisories", "exposures", "exposure_history", "plans",
                        "idempotency", "scan_events", "change_events", "token_events"}, where)
        if doc["format"] != FORMAT:
            _bad(where, "not a document this service produced")
        if not is_int(doc["max_day"]) or doc["max_day"] < 0:
            _bad(where, "max_day must be an integer of 0 or more")

        def rows(name, allowed, required):
            value = doc[name]
            if not isinstance(value, list):
                _bad(where, f"{name} must be a list")
            for index, item in enumerate(value):
                spot = f"{where}.{name}[{index}]"
                require_object(item, allowed, required, spot)
            return value

        teams = rows("teams", {"team_id", "token"}, {"team_id", "token"})
        team_ids = set()
        for team in teams:
            team["team_id"] = want_id(team, "team_id", f"{where}.teams")
            if not isinstance(team["token"], str) or not team["token"]:
                _bad(f"{where}.teams", "token must be a non-empty string")
            if team["team_id"] in team_ids:
                _bad(f"{where}.teams", "team_id repeated")
            team_ids.add(team["team_id"])
        deployments = rows("deployments",
                           {"deployment_id", "team_id", "criticality", "windows", "running",
                            "last_scan_day"},
                           {"deployment_id", "team_id", "criticality", "windows", "running",
                            "last_scan_day"})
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
                    if not is_name(name) or not is_version(version):
                        _bad(spot, "running entries must be package: version")
            last = deployment["last_scan_day"]
            if last is not None and (not is_int(last) or last < 0):
                _bad(spot, "last_scan_day must be an integer or null")
            if (running is None) != (last is None):
                _bad(spot, "running and last_scan_day must both be null or both be set")
        tokens = rows("tokens", {"token", "caller"}, {"token", "caller"})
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
        releases = rows("releases", {"package", "version", "day"},
                        {"package", "version", "day"})
        release_seen = set()
        for release in releases:
            spot = f"{where}.releases"
            release["package"] = want_name(release, "package", spot)
            release["version"] = want_version(release, "version", spot)
            if not is_int(release["day"]) or release["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            pair = (release["package"], release["version"])
            if pair in release_seen:
                _bad(spot, "release repeated")
            release_seen.add(pair)
        advisories = rows("advisories",
                          {"advisory_id", "package", "ranges", "severity", "likelihood",
                           "published_day", "exploited_day"},
                          {"advisory_id", "package", "ranges", "severity", "likelihood",
                           "published_day", "exploited_day"})
        advisory_ids = set()
        advisory_parsed = {}
        for advisory in advisories:
            spot = f"{where}.advisories"
            advisory["advisory_id"] = want_id(advisory, "advisory_id", spot)
            advisory["package"] = want_name(advisory, "package", spot)
            _normalized, parsed = want_ranges(advisory, spot)
            advisory_parsed[advisory["advisory_id"]] = parsed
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
        exposures = rows("exposures", exposure_fields,
                         {"deployment_id", "advisory_id", "package", "version", "opened_day",
                          "fix_by"})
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
            record["version"] = want_version(record, "version", spot)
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
        history = rows("exposure_history", exposure_fields,
                       {"deployment_id", "advisory_id", "package", "version", "opened_day",
                        "fix_by", "closed_day"})
        for record in history:
            spot = f"{where}.exposure_history"
            record["deployment_id"] = want_id(record, "deployment_id", spot)
            record["advisory_id"] = want_id(record, "advisory_id", spot)
            record["package"] = want_name(record, "package", spot)
            record["version"] = want_version(record, "version", spot)
            for key in ("opened_day", "fix_by", "closed_day"):
                if not is_int(record[key]) or record[key] < 0:
                    _bad(spot, f"{key} must be an integer 0 or more")
            for derived in ("exploited", "overdue"):
                if derived in record and not isinstance(record[derived], bool):
                    _bad(spot, f"{derived} must be a boolean")
        plans = rows("plans", {"day", "slots", "upgrades"}, {"day", "slots", "upgrades"})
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
                upgrade["version"] = want_version(upgrade, "version", uspot)
                pair = (upgrade["deployment_id"], upgrade["package"])
                if pair in seen_pairs:
                    _bad(uspot, "upgrade repeated for a deployment and package")
                seen_pairs.add(pair)
            if plan["day"] in plan_days:
                _bad(spot, "day repeated")
            plan_days.add(plan["day"])
            if len(upgrades) > plan["slots"]:
                _bad(spot, "more upgrades than slots")
        idempotency = rows("idempotency",
                           {"caller", "key", "path", "body", "status", "response"},
                           {"caller", "key", "path", "body", "status", "response"})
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
        for name in ("scan_events", "change_events", "token_events"):
            events = doc[name]
            if not isinstance(events, list):
                _bad(where, f"{name} must be a list")
        for event in doc["scan_events"]:
            spot = f"{where}.scan_events"
            require_object(event, {"deployment_id", "day", "packages"},
                           {"deployment_id", "day", "packages"}, spot)
            event["deployment_id"] = want_id(event, "deployment_id", spot)
            if event["deployment_id"] not in deployment_ids:
                _bad(spot, "scan names an unknown deployment")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
            if not isinstance(event["packages"], list):
                _bad(spot, "packages must be a list")
        for event in doc["change_events"]:
            spot = f"{where}.change_events"
            require_object(event, {"deployment_id", "day", "criticality", "windows"},
                           {"deployment_id", "day"}, spot)
            event["deployment_id"] = want_id(event, "deployment_id", spot)
            if event["deployment_id"] not in deployment_ids:
                _bad(spot, "change names an unknown deployment")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")
        for event in doc["token_events"]:
            spot = f"{where}.token_events"
            require_object(event, {"caller", "old_token", "new_token", "day"},
                           {"caller", "new_token", "day"}, spot)
            if event["caller"] not in callers:
                _bad(spot, "unknown caller")
            if not isinstance(event["new_token"], str) or not event["new_token"]:
                _bad(spot, "new_token must be a non-empty string")
            if not is_int(event["day"]) or event["day"] < 0:
                _bad(spot, "day must be an integer 0 or more")

        # Self-consistency: the document must be one this service could have produced.
        # max_day is the highest day any recorded operation happened on; open exposures
        # mirror exactly what their deployments run; fix-by days follow from severity.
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
        deployment_by_id = {deployment["deployment_id"]: deployment for deployment in deployments}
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
            if not inside(version_tuple(record["version"]),
                          advisory_parsed[record["advisory_id"]]):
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
        token_map = {entry["token"]: entry["caller"] for entry in tokens}
        expected_callers = {"feed": 1, "scanner": 1, "ops": 1}
        for team in teams:
            expected_callers[f"team:{team['team_id']}"] = 1
            if token_map.get(team["token"]) != f"team:{team['team_id']}":
                _bad(f"{where}.teams", "team token disagrees with the tokens map")
        counted = {}
        for caller in token_map.values():
            counted[caller] = counted.get(caller, 0) + 1
        if counted != expected_callers:
            _bad(f"{where}.tokens", "every caller must hold exactly one current token")
        if not set(token_map) <= set(all_tokens):
            _bad(f"{where}.all_tokens", "a current token is missing from all_tokens")