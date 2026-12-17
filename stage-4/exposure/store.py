"""SQLite persistence for the Exposure stage-2 service.

The model records every change as a journal operation; `flush` applies a journal in
one transaction, so a response is durable before the service sends it. State survives
a container restart that gives the process no chance to shut down: WAL keeps committed
frames readable after a SIGKILL, and the database file lives on the container's disk,
which is kept across restarts.
"""

from __future__ import annotations

import bisect
import json
import os
import sqlite3

from . import versions
from .model import package_key
from .versions import order

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY, token TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deployments (
    deployment_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, criticality INTEGER NOT NULL,
    windows TEXT NOT NULL, running TEXT, last_scan_day INTEGER
);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY, caller TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS all_tokens (
    token TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS releases (
    ecosystem TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL,
    day INTEGER NOT NULL, requires TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (ecosystem, package, version)
);
CREATE TABLE IF NOT EXISTS advisories (
    advisory_id TEXT PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exposures (
    deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL, doc TEXT NOT NULL,
    PRIMARY KEY (deployment_id, advisory_id)
);
CREATE TABLE IF NOT EXISTS exposure_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    day INTEGER PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    caller TEXT NOT NULL, key TEXT NOT NULL, doc TEXT NOT NULL,
    PRIMARY KEY (caller, key)
);
CREATE TABLE IF NOT EXISTS yanks (
    ecosystem TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL,
    day INTEGER NOT NULL, PRIMARY KEY (ecosystem, package, version)
);
CREATE TABLE IF NOT EXISTS freezes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL,
    from_day INTEGER NOT NULL, until_day INTEGER NOT NULL, day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL, day INTEGER NOT NULL,
    packages TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS change_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL, day INTEGER NOT NULL,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS token_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS baselines (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exposure_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS advisory_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL, seq INTEGER NOT NULL,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exploit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL, seq INTEGER NOT NULL,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS acceptances (
    id INTEGER PRIMARY KEY AUTOINCREMENT, seq INTEGER NOT NULL, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL, seq INTEGER NOT NULL,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS timelines (
    deployment_id TEXT PRIMARY KEY, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS base_timelines (
    deployment_id TEXT PRIMARY KEY, doc TEXT NOT NULL
);
"""

_TABLES = ("meta", "teams", "deployments", "tokens", "all_tokens", "releases", "advisories",
           "exposures", "exposure_history", "plans", "idempotency", "yanks", "freezes",
           "scan_events", "change_events", "token_events", "baselines", "exposure_events",
           "advisory_events", "exploit_events", "acceptances", "request_events",
           "timelines", "base_timelines")


class Store:
    """One SQLite connection, used only while the caller holds the model lock."""

    def __init__(self, path: str):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(releases)")}
        if "requires" not in columns:      # a stage-2 database keeps its releases
            self.conn.execute(
                "ALTER TABLE releases ADD COLUMN requires TEXT NOT NULL DEFAULT '[]'")
        scan_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(scan_events)")}
        if "seq" not in scan_columns:
            self.conn.execute(
                "ALTER TABLE scan_events ADD COLUMN seq INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- writing ------------------------------------------------------------------------

    def flush(self, journal: list) -> None:
        """Apply one journal in a single transaction."""
        with self.conn:
            for operation in journal:
                self._apply(operation)

    def _apply(self, operation: tuple) -> None:
        kind = operation[0]
        if kind == "reset_all":
            for table in _TABLES:
                self.conn.execute(f"DELETE FROM {table}")
        elif kind == "meta":
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                              (operation[1], operation[2]))
        elif kind == "team_put":
            self.conn.execute("INSERT OR REPLACE INTO teams (team_id, token) VALUES (?, ?)",
                              (operation[1], operation[2]))
        elif kind == "dep_put":
            dep = operation[2]
            self.conn.execute(
                "INSERT OR REPLACE INTO deployments"
                " (deployment_id, team_id, criticality, windows, running, last_scan_day)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (dep["deployment_id"], dep["team_id"], dep["criticality"],
                 json.dumps(dep["windows"]),
                 json.dumps(dep["running"]) if dep["running"] is not None else None,
                 dep["last_scan_day"]))
        elif kind == "token_put":
            self.conn.execute("INSERT OR REPLACE INTO tokens (token, caller) VALUES (?, ?)",
                              (operation[1], operation[2]))
        elif kind == "token_del":
            self.conn.execute("DELETE FROM tokens WHERE token = ?", (operation[1],))
        elif kind == "all_token_put":
            self.conn.execute("INSERT OR IGNORE INTO all_tokens (token) VALUES (?)",
                              (operation[1],))
        elif kind == "release_put":
            self.conn.execute(
                "INSERT OR REPLACE INTO releases (ecosystem, package, version, day, requires)"
                " VALUES (?, ?, ?, ?, ?)",
                (*operation[1:5], json.dumps(operation[5] if len(operation) > 5 else [])))
        elif kind == "adv_put":
            self.conn.execute("INSERT OR REPLACE INTO advisories (advisory_id, doc)"
                              " VALUES (?, ?)", (operation[1], json.dumps(operation[2])))
        elif kind == "exp_put":
            self.conn.execute(
                "INSERT OR REPLACE INTO exposures (deployment_id, advisory_id, doc)"
                " VALUES (?, ?, ?)", (operation[1], operation[2], json.dumps(operation[3])))
        elif kind == "exp_del":
            self.conn.execute("DELETE FROM exposures WHERE deployment_id = ? AND advisory_id = ?",
                              (operation[1], operation[2]))
        elif kind == "exp_hist_put":
            self.conn.execute("INSERT INTO exposure_history (doc) VALUES (?)",
                              (json.dumps(operation[1]),))
        elif kind == "plan_put":
            self.conn.execute("INSERT OR REPLACE INTO plans (day, doc) VALUES (?, ?)",
                              (operation[1], json.dumps(operation[2])))
        elif kind == "ido_put":
            self.conn.execute(
                "INSERT OR REPLACE INTO idempotency (caller, key, doc) VALUES (?, ?, ?)",
                (operation[1], operation[2], json.dumps(operation[3])))
        elif kind == "yank_put":
            self.conn.execute(
                "INSERT OR REPLACE INTO yanks (ecosystem, package, version, day)"
                " VALUES (?, ?, ?, ?)", operation[1:5])
        elif kind == "freeze_put":
            freeze = operation[2]
            self.conn.execute(
                "INSERT INTO freezes (deployment_id, from_day, until_day, day)"
                " VALUES (?, ?, ?, ?)",
                (operation[1], freeze["from"], freeze["until"], freeze["day"]))
        elif kind == "scan_event":
            if len(operation) == 2:
                event = operation[1]
                deployment_id, day = event["deployment_id"], event["day"]
                packages, seq = event["packages"], event.get("seq", 0)
            else:  # a legacy document being upgraded
                deployment_id, day, packages, seq = *operation[1:], 0
            self.conn.execute(
                "INSERT INTO scan_events (deployment_id, day, packages, seq)"
                " VALUES (?, ?, ?, ?)",
                (deployment_id, day, json.dumps(packages), seq))
        elif kind == "change_event":
            self.conn.execute(
                "INSERT INTO change_events (deployment_id, day, doc) VALUES (?, ?, ?)",
                (operation[1], operation[2], json.dumps(operation[3])))
        elif kind == "token_event":
            self.conn.execute("INSERT INTO token_events (doc) VALUES (?)",
                              (json.dumps(operation[1]),))
        elif kind == "baseline_put":
            self.conn.execute("INSERT INTO baselines (day, doc) VALUES (?, ?)",
                              (operation[1], json.dumps(operation[2])))
        elif kind == "exp_event":
            self.conn.execute("INSERT INTO exposure_events (day, doc) VALUES (?, ?)",
                              (operation[1]["day"], json.dumps(operation[1])))
        elif kind == "advisory_event":
            event = operation[1]
            self.conn.execute(
                "INSERT INTO advisory_events (day, seq, doc) VALUES (?, ?, ?)",
                (event["day"], event["seq"], json.dumps(event)))
        elif kind == "exploit_event":
            event = operation[1]
            self.conn.execute(
                "INSERT INTO exploit_events (day, seq, doc) VALUES (?, ?, ?)",
                (event["day"], event["seq"], json.dumps(event)))
        elif kind == "acceptance_put":
            self.conn.execute("INSERT INTO acceptances (seq, doc) VALUES (?, ?)",
                              (operation[1]["seq"], json.dumps(operation[1])))
        elif kind == "request_event":
            event = operation[1]
            self.conn.execute(
                "INSERT INTO request_events (day, seq, doc) VALUES (?, ?, ?)",
                (event["day"], event["seq"], json.dumps(event)))
        elif kind == "timeline_put":
            if operation[2] is None:
                self.conn.execute("DELETE FROM timelines WHERE deployment_id = ?",
                                  (operation[1],))
            else:
                self.conn.execute(
                    "INSERT OR REPLACE INTO timelines (deployment_id, doc) VALUES (?, ?)",
                    (operation[1], json.dumps(operation[2])))
        elif kind == "base_timeline_put":
            if operation[2] is None:
                self.conn.execute("DELETE FROM base_timelines WHERE deployment_id = ?",
                                  (operation[1],))
            else:
                self.conn.execute(
                    "INSERT OR REPLACE INTO base_timelines (deployment_id, doc) VALUES (?, ?)",
                    (operation[1], json.dumps(operation[2])))
        else:  # pragma: no cover - the model only journals known operations
            raise ValueError(f"unknown journal operation: {kind!r}")

    # ---- reading --------------------------------------------------------------------------

    def load(self, model) -> bool:
        """Populate the model from the database. False when there is no state to load."""
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'max_day'").fetchone()
        teams = self.conn.execute("SELECT team_id, token FROM teams").fetchall()
        deployments = self.conn.execute(
            "SELECT deployment_id, team_id, criticality, windows, running, last_scan_day"
            " FROM deployments").fetchall()
        releases = self.conn.execute(
            "SELECT ecosystem, package, version, day, requires FROM releases").fetchall()
        if row is None and not teams and not deployments and not releases:
            return False
        model.clear()
        model.max_day = int(row[0]) if row else 0
        for team_id, token in teams:
            model.teams[team_id] = token
            model.token_caller[token] = f"team:{team_id}"
            model.caller_token[f"team:{team_id}"] = token
            model.all_tokens.add(token)
        for token, caller in self.conn.execute("SELECT token, caller FROM tokens"):
            model.token_caller[token] = caller
            model.caller_token[caller] = token
        for (token,) in self.conn.execute("SELECT token FROM all_tokens"):
            model.all_tokens.add(token)
        for deployment_id, team_id, criticality, windows, running, last_scan_day in deployments:
            record = {"deployment_id": deployment_id, "team_id": team_id,
                      "criticality": criticality, "windows": json.loads(windows),
                      "running": json.loads(running) if running is not None else None,
                      "last_scan_day": last_scan_day}
            model.deployments[deployment_id] = record
            for key in record["running"] or {}:
                model.running_by_pkg.setdefault(key, set()).add(deployment_id)
        for ecosystem, package, version, day, requires in releases:
            key = package_key(ecosystem, package)
            at = order(ecosystem, version)
            model.releases.setdefault(key, {})[at] = {
                "text": version, "day": day, "requires": json.loads(requires)}
            model.rel_sorted.setdefault(key, []).append(at)
        for key in model.rel_sorted:
            model.rel_sorted[key].sort()
        for (doc,) in self.conn.execute("SELECT doc FROM advisories"):
            advisory = json.loads(doc)
            advisory["ranges_parsed"] = versions.parse_ranges(advisory["ecosystem"],
                                                              advisory["ranges"])
            model.advisories[advisory["advisory_id"]] = advisory
            model.advisories_by_pkg.setdefault(
                package_key(advisory["ecosystem"], advisory["package"]),
                []).append(advisory["advisory_id"])
        for deployment_id, advisory_id, doc in self.conn.execute(
                "SELECT deployment_id, advisory_id, doc FROM exposures"):
            model.exposures[(deployment_id, advisory_id)] = json.loads(doc)
        for (doc,) in self.conn.execute("SELECT doc FROM exposure_history ORDER BY id"):
            model.exposure_history.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM plans"):
            plan = json.loads(doc)
            model.plans[plan["day"]] = plan
        for caller, key, doc in self.conn.execute(
                "SELECT caller, key, doc FROM idempotency"):
            model.idempotency[(caller, key)] = json.loads(doc)
        for ecosystem, package, version, day in self.conn.execute(
                "SELECT ecosystem, package, version, day FROM yanks"):
            key = package_key(ecosystem, package)
            model.yanked.setdefault(key, set()).add(order(ecosystem, version))
            model.yanks.append({"ecosystem": ecosystem, "package": package,
                                "version": version, "day": day})
        for deployment_id, from_day, until_day, day in self.conn.execute(
                "SELECT deployment_id, from_day, until_day, day FROM freezes ORDER BY id"):
            model.freezes.setdefault(deployment_id, []).append(
                {"deployment_id": deployment_id, "from": from_day,
                 "until": until_day, "day": day})
        for deployment_id, day, packages, seq in self.conn.execute(
                "SELECT deployment_id, day, packages, seq FROM scan_events ORDER BY id"):
            model.scan_events.append({"deployment_id": deployment_id, "day": day,
                                      "seq": seq, "packages": json.loads(packages)})
        for deployment_id, day, doc in self.conn.execute(
                "SELECT deployment_id, day, doc FROM change_events ORDER BY id"):
            model.change_events.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM token_events ORDER BY id"):
            model.token_events.append(json.loads(doc))
        floor = self.conn.execute("SELECT value FROM meta WHERE key = 'as_of_floor'").fetchone()
        model.as_of_floor = int(floor[0]) if floor else model.max_day
        for day, doc in self.conn.execute("SELECT day, doc FROM baselines ORDER BY id"):
            baseline = json.loads(doc)
            model.baselines.append({
                "day": day,
                "deployments": baseline["deployments"],
                "exposures": {(record["deployment_id"], record["advisory_id"]): record
                              for record in baseline["exposures"]},
                "seq": baseline["seq"]})
        for (doc,) in self.conn.execute("SELECT doc FROM exposure_events ORDER BY id"):
            model.exposure_events.append(json.loads(doc))
        if not model.baselines:   # a database from before reads of the past: start now
            model.baselines.append({
                "day": model.max_day,
                "deployments": {deployment_id: {
                    "criticality": record["criticality"],
                    "windows": list(record["windows"]),
                    "running": dict(record["running"])
                    if record["running"] is not None else None,
                    "last_scan_day": record["last_scan_day"]}
                    for deployment_id, record in model.deployments.items()},
                "exposures": {key: dict(record) for key, record in model.exposures.items()},
                "seq": {"scan": len(model.scan_events),
                        "change": len(model.change_events), "exp": 0}})
            model.as_of_floor = model.max_day

        for (doc,) in self.conn.execute("SELECT doc FROM advisory_events ORDER BY id"):
            model.advisory_events.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM exploit_events ORDER BY id"):
            model.exploit_events.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM acceptances ORDER BY id"):
            model.acceptances.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM request_events ORDER BY id"):
            model.request_events.append(json.loads(doc))
        for deployment_id, doc in self.conn.execute("SELECT deployment_id, doc FROM timelines"):
            model.timelines[deployment_id] = model._normalize_timeline(json.loads(doc))
        for deployment_id, doc in self.conn.execute(
                "SELECT deployment_id, doc FROM base_timelines"):
            model.base_timelines[deployment_id] = model._normalize_timeline(json.loads(doc))
        sequence = self.conn.execute("SELECT value FROM meta WHERE key = 'sequence'").fetchone()
        if sequence is not None:
            model.sequence = int(sequence[0])
            legacy = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'legacy_floor'").fetchone()
            model.legacy_floor = None if legacy is None or int(legacy[0]) < 0 else int(legacy[0])
            model.exposures.clear()
            model.exposure_history.clear()
            for deployment_id in model.deployments:
                model._sync_deployment(deployment_id, persist=False)
        return True