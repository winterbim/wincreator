"""Trusted-host, read-only QA coordinator. No tool execution or signing.

SQLite is a local cache of already authenticated decisions, not AevumPrime's
ledger. Store the database, binary, and immutable snapshots outside agent
write access. The caller must obtain plan/digest pins from its authority.
"""
from pathlib import Path
import hashlib
import json
import re
import secrets
import sqlite3
import subprocess

from verify_bundle import CaptureExpected, Expected, Rejected, verify_capture_only, verify_bundle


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
        CREATE TABLE IF NOT EXISTS reservations(
          run TEXT NOT NULL REFERENCES runs(run), task TEXT NOT NULL,
          attempt INTEGER NOT NULL, claim_id TEXT NOT NULL UNIQUE,
          finished INTEGER NOT NULL DEFAULT 0, interruption TEXT, capture_digest TEXT,
          PRIMARY KEY(run,task,attempt));
        """)
        if "capture_digest" not in {row[1] for row in self.db.execute("PRAGMA table_info(reservations)")}:
            self.db.execute("ALTER TABLE reservations ADD COLUMN capture_digest TEXT")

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

    def ready(self, run, approved_pin):
        self.db.execute("BEGIN")
        try:
            plan, wire = self._load(run, approved_pin)
            states = self._project(plan, approved_pin, wire)
            if any(s in ("Running", "AwaitingReview") for s in states.values()):
                return []
            return sorted(t["id"] for t in plan["tasks"]
                          if states[t["id"]] in ("Pending", "Failed")
                          and all(states[d] == "Evidenced" for d in t["deps"]))
        finally:
            self.db.execute("ROLLBACK")

    def reserve(self, run, approved_pin, task_id):
        """Persist the exact claim nonce before any execution.
        The reservation is a coordination ticket, NOT effect authorization.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            plan, wire = self._load(run, approved_pin)
            task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
            require(task is not None, "unknown task")
            states = self._project(plan, approved_pin, wire)
            require(states[task_id] in ("Pending", "Failed"), "task not reservable")
            attempt = self.db.execute(
                "SELECT COUNT(*) FROM reservations WHERE run=? AND task=?", (run,task_id)
            ).fetchone()[0] + 1
            require(attempt <= 2, "attempt limit")
            claim_id = "Q-" + secrets.token_hex(16)
            batch = ("X\t" + task_id + "\n" if states[task_id] == "Failed" else "")
            batch += "\t".join(("S",task_id,task["builder"])) + "\n"
            self._project(plan,approved_pin,wire+batch)
            self.db.execute("INSERT INTO batches(run,wire) VALUES(?,?)",(run,batch))
            self.db.execute("INSERT INTO reservations(run,task,attempt,claim_id) VALUES(?,?,?,?)",
                            (run,task_id,attempt,claim_id))
            self.db.execute("COMMIT")
            return {"run":run,"plan_pin":approved_pin,"task":task_id,"attempt":attempt,
                    "claim_id":claim_id,"claim":task["claim"],"command":task["command"],
                    "builder":task["builder"],"reviewer":task["reviewer"],
                    "revision":plan["revision"],"remote":plan["remote"],
                    "gate_digest":sha(task["command"])}
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def interrupt(self,run,approved_pin,task_id,reason):
        """Quarantine an uncertain execution; never silently retry it."""
        require(isinstance(reason,str) and 0 < len(reason.strip()) <= 1024,
                "interruption reason required")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            plan,wire=self._load(run,approved_pin)
            batch="I\t"+task_id+"\n"
            require(ident(task_id),"invalid task")
            states=self._project(plan,approved_pin,wire+batch)
            updated=self.db.execute(
                "UPDATE reservations SET finished=1,interruption=? WHERE run=? AND task=? AND finished=0",
                (reason,run,task_id))
            require(updated.rowcount==1,"missing active reservation")
            self.db.execute("INSERT INTO batches(run,wire) VALUES(?,?)",(run,batch))
            self.db.execute("COMMIT")
            return states
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def capture(self,run,approved_pin,task_id,directory,ledger,capture_pin):
        """Register a native capture before any review can be accepted."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            plan,wire=self._load(run,approved_pin)
            task=next((t for t in plan["tasks"] if t["id"]==task_id),None)
            require(task is not None,"unknown task")
            states=self._project(plan,approved_pin,wire)
            require(states[task_id]=="Running","task not reserved")
            active=self.db.execute(
                "SELECT claim_id FROM reservations WHERE run=? AND task=? AND finished=0 AND capture_digest IS NULL",
                (run,task_id)).fetchall()
            require(len(active)==1,"missing active reservation")
            require(not self.db.execute("SELECT 1 FROM artifacts WHERE digest=?",(capture_pin,)).fetchone(),
                    "artifact already consumed")
            expected=CaptureExpected(plan["remote"],plan["revision"],active[0][0],task["claim"],
                                     tuple(task["command"]),task["builder"],capture_pin)
            status=verify_capture_only(directory,ledger,expected)
            capture_state={"CAPTURED_PASS":"Passed","CAPTURED_FAIL":"Failed","CAPTURE_ERROR":"Error"}[status]
            batch="\t".join(("C",capture_pin,capture_state))+"\n"
            projected=self._project(plan,approved_pin,wire+batch)
            cursor=self.db.execute("INSERT INTO batches(run,wire) VALUES(?,?)",(run,batch))
            self.db.execute("INSERT INTO artifacts VALUES(?,?)",(capture_pin,cursor.lastrowid))
            updated=self.db.execute("UPDATE reservations SET capture_digest=?,finished=? WHERE claim_id=? AND finished=0",
                                    (capture_pin,int(capture_state!="Passed"),active[0][0]))
            require(updated.rowcount==1,"reservation state changed")
            self.db.execute("COMMIT")
            return projected
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def ingest(self, run, approved_pin, task_id, directory, ledger, capture_pin, review_pin):
        """Accept only a separate review of an already registered capture.
        Pins MUST be independently authenticated by host.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            plan, wire = self._load(run, approved_pin)
            task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
            require(task is not None, "unknown task")
            states = self._project(plan, approved_pin, wire)
            require(states[task_id] == "AwaitingReview", "task not awaiting review")
            active = self.db.execute(
                "SELECT claim_id,capture_digest FROM reservations WHERE run=? AND task=? AND finished=0",
                (run,task_id)).fetchall()
            require(len(active)==1 and active[0][1]==capture_pin,"capture binding mismatch")
            require(not self.db.execute("SELECT 1 FROM artifacts WHERE digest=?",(review_pin,)).fetchone(),
                    "artifact already consumed")
            expected = Expected(plan["remote"], plan["revision"], active[0][0], task["claim"],
                                tuple(task["command"]), task["builder"], task["reviewer"],
                                capture_pin, review_pin)
            result = verify_bundle(directory, ledger, expected)
            cap, rev = result.capture_digest, result.review_digest
            require(cap != rev and result.capture_status=="CAPTURED_PASS","invalid review binding")
            batch = "\t".join(("V", cap, rev, result.reviewer, result.verdict))+"\n"
            projected = self._project(plan, approved_pin, wire + batch)
            cursor = self.db.execute("INSERT INTO batches(run,wire) VALUES(?,?)", (run, batch))
            self.db.execute("INSERT INTO artifacts VALUES(?,?)",(rev,cursor.lastrowid))
            updated=self.db.execute("UPDATE reservations SET finished=1 WHERE claim_id=? AND finished=0",
                                    (active[0][0],))
            require(updated.rowcount==1,"reservation state changed")
            self.db.execute("COMMIT")
            return projected
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
