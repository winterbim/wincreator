"""Trusted-host, read-only QA coordinator. No tool execution or signing.

SQLite is a local cache of already authenticated decisions, not AevumPrime's
ledger. Store the database, binary, and immutable snapshots outside agent
write access. The caller must obtain plan/digest pins from its authority.
"""
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import subprocess

from verify_bundle import Expected, Rejected, verify_bundle


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


def ident(x):
    return isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,128}", x) is not None


def require(ok, message):
    if not ok:
        raise Rejected(message)


def validate(plan, pin):
    require(isinstance(pin, str) and sha(plan) == pin, "unapproved plan")
    require(type(plan) is dict and set(plan) == {"project", "remote", "revision", "run", "tasks"},
            "invalid plan fields")
    require(ident(plan["project"]) and ident(plan["run"]), "invalid run identity")
    require(isinstance(plan["remote"], str) and 0 < len(plan["remote"]) <= 1024, "invalid remote")
    require(isinstance(plan["revision"], str) and
            re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", plan["revision"]), "invalid revision")
    tasks = plan["tasks"]
    require(type(tasks) is list and 0 < len(tasks) <= 1024, "invalid task count")
    ids = set()
    for task in tasks:
        require(type(task) is dict and set(task) == {"id", "claim", "command", "builder", "reviewer", "deps"},
                "invalid task fields")
        require(ident(task["id"]) and task["id"] not in ids, "invalid or duplicate task")
        ids.add(task["id"])
        require(isinstance(task["claim"], str) and 0 < len(task["claim"].encode()) <= 4096
                and task["claim"].strip(), "invalid claim")
        require(type(task["command"]) is list and 0 < len(task["command"]) <= 128 and
                all(isinstance(a, str) and len(a.encode()) <= 4096 and "\x00" not in a
                    for a in task["command"]), "invalid command")
        require(ident(task["builder"]) and ident(task["reviewer"]) and
                task["builder"] != task["reviewer"], "invalid identities")
        require(type(task["deps"]) is list and len(task["deps"]) <= 1024 and
                all(ident(d) for d in task["deps"]), "invalid dependencies")
    require(len(canonical(plan)) <= 4 * 1024 * 1024, "oversize plan")


def plan_wire(plan, pin):
    lines = ["\t".join(["R", plan["project"], plan["revision"], plan["run"], pin])]
    for task in plan["tasks"]:
        lines.append("\t".join(["T", task["id"], task["claim"].encode().hex(),
                                sha(task["command"]), ",".join(task["deps"])]))
    return "\n".join(lines + ["END"]) + "\n"


class Coordinator:
    def __init__(self, database, binary):
        self.binary = str(Path(binary).resolve(strict=True))
        self.db = sqlite3.connect(database, timeout=5, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS runs(
          run TEXT PRIMARY KEY, pin TEXT NOT NULL, plan TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS batches(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL REFERENCES runs(run),
          wire TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(
          digest TEXT PRIMARY KEY, batch INTEGER NOT NULL REFERENCES batches(seq));
        """)

    def close(self):
        self.db.close()

    def _project(self, plan, pin, wire):
        data = plan_wire(plan, pin) + wire
        require(len(data.encode()) <= 16 * 1024 * 1024, "oversize journal")
        result = subprocess.run([self.binary], input=data, text=True, capture_output=True,
                                timeout=10, check=False)
        require(result.returncode == 0, "Rust rejected transition: " + result.stderr[:300])
        lines = result.stdout.splitlines()
        require(bool(lines) and lines[0] == "HOST_PROJECTION_ONLY", "unexpected projection")
        rows = [line.split("\t") for line in lines[1:]]
        states = {"Pending", "Running", "AwaitingReview", "Evidenced", "Failed", "Escalated"}
        require(all(len(row) == 2 and row[1] in states for row in rows), "malformed projection")
        output = dict(rows)
        require(len(rows) == len(output) and set(output) == {t["id"] for t in plan["tasks"]},
                "incomplete projection")
        return output

    def _load(self, run, approved_pin):
        row = self.db.execute("SELECT pin,plan FROM runs WHERE run=?", (run,)).fetchone()
        require(row is not None and row[0] == approved_pin, "unknown or unapproved run")
        plan = json.loads(row[1])
        validate(plan, approved_pin)
        wire = "".join(r[0] for r in self.db.execute(
            "SELECT wire FROM batches WHERE run=? ORDER BY seq", (run,)))
        return plan, wire

    def register(self, plan, approved_pin):
        validate(plan, approved_pin)
        self._project(plan, approved_pin, "")
        try:
            self.db.execute("INSERT INTO runs VALUES(?,?,?)",
                            (plan["run"], approved_pin, canonical(plan).decode()))
        except sqlite3.IntegrityError as e:
            raise Rejected("run identifier already registered") from e

    def status(self, run, approved_pin):
        self.db.execute("BEGIN")
        try:
            plan, wire = self._load(run, approved_pin)
            return self._project(plan, approved_pin, wire)
        finally:
            self.db.execute("ROLLBACK")

    def ingest(self, run, approved_pin, task_id, directory, ledger, capture_pin, review_pin):
        """One atomic batch. Pins MUST be independently authenticated by host."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            plan, wire = self._load(run, approved_pin)
            task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
            require(task is not None, "unknown task")
            states = self._project(plan, approved_pin, wire)
            require(states[task_id] in ("Pending", "Failed"), "task not ingestible")
            expected = Expected(plan["remote"], plan["revision"], task_id, task["claim"],
                                tuple(task["command"]), task["builder"], task["reviewer"],
                                capture_pin, review_pin)
            result = verify_bundle(directory, ledger, expected)
            cap, rev = result.capture_digest, result.review_digest
            require(cap != rev, "duplicate digest")
            require(not self.db.execute(
                "SELECT 1 FROM artifacts WHERE digest IN (?,?)", (cap, rev)).fetchone(),
                "artifact already consumed")
            capture_state = {"CAPTURED_PASS": "Passed", "CAPTURED_FAIL": "Failed",
                             "CAPTURE_ERROR": "Error"}.get(result.capture_status)
            require(capture_state is not None, "unknown capture status")
            lines = []
            if states[task_id] == "Failed":
                lines.append("X\t" + task_id)
            lines += ["\t".join(("S", task_id, task["builder"])),
                      "\t".join(("C", cap, capture_state))]
            if capture_state == "Passed":
                lines.append("\t".join(("V", cap, rev, result.reviewer, result.verdict)))
            batch = "\n".join(lines) + "\n"
            projected = self._project(plan, approved_pin, wire + batch)
            cursor = self.db.execute("INSERT INTO batches(run,wire) VALUES(?,?)", (run, batch))
            self.db.executemany("INSERT INTO artifacts VALUES(?,?)",
                                [(cap, cursor.lastrowid), (rev, cursor.lastrowid)])
            self.db.execute("COMMIT")
            return projected
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
