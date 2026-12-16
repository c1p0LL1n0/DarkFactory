"""SQLite persistence for the Exposure stage-1 service.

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

from .model import version_tuple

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
    package TEXT NOT NULL, version TEXT NOT NULL, day INTEGER NOT NULL,
    PRIMARY KEY (package, version)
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
CREATE TABLE IF NOT EXISTS scan_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL, day INTEGER NOT NULL,
    packages TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS change_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, deployment_id TEXT NOT NULL, day INTEGER NOT NULL,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS token_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, doc TEXT NOT NULL
);
"""

_TABLES = ("meta", "teams", "deployments", "tokens", "all_tokens", "releases", "advisories",
           "exposures", "exposure_history", "plans", "idempotency", "scan_events",
           "change_events", "token_events")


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
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- writing ------------------------------------------------------------------------

    def flush(self, journal: list) -> None:
        """Apply one journal in a single transaction."""
        conn = self.conn
        with conn:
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
                "INSERT OR REPLACE INTO releases (package, version, day) VALUES (?, ?, ?)",
                (operation[1], operation[2], operation[3]))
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
        elif kind == "scan_event":
            self.conn.execute(
                "INSERT INTO scan_events (deployment_id, day, packages) VALUES (?, ?, ?)",
                (operation[1], operation[2], json.dumps(operation[3])))
        elif kind == "change_event":
            self.conn.execute(
                "INSERT INTO change_events (deployment_id, day, doc) VALUES (?, ?, ?)",
                (operation[1], operation[2], json.dumps(operation[3])))
        elif kind == "token_event":
            self.conn.execute("INSERT INTO token_events (doc) VALUES (?)",
                              (json.dumps(operation[1]),))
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
        if row is None and not teams and not deployments:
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
            for package in record["running"] or {}:
                model.running_by_pkg.setdefault(package, set()).add(deployment_id)
        for package, version, day in self.conn.execute(
                "SELECT package, version, day FROM releases"):
            entry = (version_tuple(version), version, day)
            releases = model.releases.setdefault(package, [])
            bisect.insort(releases, entry)
            model.rel_vts.setdefault(package, []).append(entry[0])
            model.rel_vts[package].sort()
            model.released_set.setdefault(package, set()).add(version)
        for (doc,) in self.conn.execute("SELECT doc FROM advisories"):
            advisory = json.loads(doc)
            advisory["ranges_parsed"] = [
                (None if item["introduced"] is None else version_tuple(item["introduced"]),
                 None if item["fixed"] is None else version_tuple(item["fixed"]))
                for item in advisory["ranges"]]
            model.advisories[advisory["advisory_id"]] = advisory
            model.advisories_by_pkg.setdefault(advisory["package"], []).append(
                advisory["advisory_id"])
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
        for deployment_id, day, packages in self.conn.execute(
                "SELECT deployment_id, day, packages FROM scan_events ORDER BY id"):
            model.scan_events.append({"deployment_id": deployment_id, "day": day,
                                      "packages": json.loads(packages)})
        for deployment_id, day, doc in self.conn.execute(
                "SELECT deployment_id, day, doc FROM change_events ORDER BY id"):
            model.change_events.append(json.loads(doc))
        for (doc,) in self.conn.execute("SELECT doc FROM token_events ORDER BY id"):
            model.token_events.append(json.loads(doc))
        return True