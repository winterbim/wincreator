"""End-to-end integration: real WinCreator artifacts + Rust + SQLite.
Only fixture identities/authority pins are used. No production authorization.
"""
import os
import unittest
import json
from pathlib import Path
import subprocess
import sys

from coordinator import Coordinator, sha
import test_verify_bundle as fixture_module
from verify_bundle import Rejected


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.BridgeTests("test_native_roundtrip")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.binary = os.environ.get("QA_REPLAY_BINARY")
        self.assertTrue(self.binary, "QA_REPLAY_BINARY must point to built Rust binary")
        self.database = self.root / "qa.sqlite"
        self.host = Coordinator(self.database, self.binary)
        self.addCleanup(self.host.close)
        f = self.fixture
        self.task = {"id": "Q1", "claim": "prints fixture", "command": list(f.command),
                     "builder": "fixture-builder", "reviewer": "fixture-skeptic", "deps": []}
        self.plan = {"project": "fixture", "remote": f.remote, "revision": f.revision,
                     "run": "run-1", "tasks": [self.task]}
        self.pin = sha(self.plan)
        self.host.register(self.plan, self.pin)

    def reserve(self, run=None, pin=None, task="Q1"):
        return self.host.reserve(run or self.plan["run"], pin or self.pin, task)

    def capture(self, run=None, pin=None, task="Q1"):
        f=self.fixture
        return self.host.capture(run or self.plan["run"],pin or self.pin,task,
                                 f.directory,f.ledger,f.capture["digest"]["value"])

    def proof(self, ticket, verdict="EVIDENCED"):
        self.fixture.capture_for(ticket["claim_id"])
        self.assertEqual(self.capture(ticket["run"],ticket["plan_pin"],ticket["task"])[ticket["task"]],
                         "AwaitingReview")
        return self.fixture.review(verdict)

    def ingest(self, expected, run=None, pin=None, task="Q1"):
        f = self.fixture
        return self.host.ingest(run or self.plan["run"], pin or self.pin, task,
                                f.directory, f.ledger, expected.capture_digest,
                                expected.review_digest)

    def test_operator_cli(self):
        command=[sys.executable,"-B",str(Path(__file__).with_name("qa.py")),
                 "--db",str(self.database),"--binary",self.binary]
        result=subprocess.run(command+["status","--run","run-1","--pin",self.pin],
                              text=True,capture_output=True,check=True)
        self.assertEqual(json.loads(result.stdout),{"Q1":"Pending"})
        result=subprocess.run(command+["reserve","--run","run-1","--pin",self.pin,"--task","Q1"],
                              text=True,capture_output=True,check=True)
        self.assertTrue(json.loads(result.stdout)["claim_id"].startswith("Q-"))
        self.assertEqual(self.host.status("run-1",self.pin),{"Q1":"Running"})
        result=subprocess.run(command+["status","--run","run-1","--pin","0"*64],
                              text=True,capture_output=True)
        self.assertEqual(result.returncode,2)

    def test_roundtrip_and_restart(self):
        ticket = self.reserve()
        second = Coordinator(self.database, self.binary)
        try:
            self.assertEqual(second.status("run-1", self.pin), {"Q1": "Running"})
            self.assertEqual(second.ready("run-1", self.pin), [])
        finally:
            second.close()
        self.assertEqual(self.ingest(self.proof(ticket)), {"Q1": "Evidenced"})
        second = Coordinator(self.database, self.binary)
        try:
            self.assertEqual(second.status("run-1", self.pin), {"Q1": "Evidenced"})
        finally:
            second.close()

    def test_replay_across_runs(self):
        e = self.proof(self.reserve())
        self.ingest(e)
        other = dict(self.plan, run="run-2")
        other_pin = sha(other)
        self.host.register(other, other_pin)
        self.reserve("run-2", other_pin)
        with self.assertRaisesRegex(Rejected, "artifact already consumed"):
            self.capture("run-2", other_pin)
        self.assertEqual(self.host.status("run-2", other_pin), {"Q1": "Running"})

    def test_review_insufficient(self):
        e = self.proof(self.reserve(),"INSUFFICIENT")
        self.assertEqual(self.ingest(e), {"Q1": "Failed"})

    def test_plan_pin(self):
        with self.assertRaisesRegex(Rejected, "unapproved plan"):
            self.host.register(dict(self.plan, run="other"), self.pin)
        with self.assertRaisesRegex(Rejected, "unknown or unapproved"):
            self.host.status("run-1", "0" * 64)

    def test_unready_dependency_and_ordered_chain(self):
        first = dict(self.task, id="first")
        second = dict(self.task, deps=["first"])
        other = dict(self.plan, run="run-2", tasks=[first, second])
        pin = sha(other)
        self.host.register(other, pin)
        with self.assertRaisesRegex(Rejected, "Rust rejected transition"):
            self.reserve("run-2", pin)
        self.assertEqual(self.host.ready("run-2", pin), ["first"])
        e = self.proof(self.reserve("run-2", pin, "first"))
        self.assertEqual(self.ingest(e, "run-2", pin, "first"),
                         {"Q1": "Pending", "first": "Evidenced"})
        self.assertEqual(self.host.ready("run-2", pin), ["Q1"])
        e = self.proof(self.reserve("run-2", pin))
        self.assertEqual(self.ingest(e, "run-2", pin),
                         {"Q1": "Evidenced", "first": "Evidenced"})

    def test_cycle_rejected(self):
        other = dict(self.plan, run="cycle", tasks=[dict(self.task, deps=["Q1"])])
        with self.assertRaisesRegex(Rejected, "Rust rejected transition"):
            self.host.register(other, sha(other))

    def test_corrupted_artifact_rolls_back(self):
        ticket=self.reserve()
        self.fixture.capture_for(ticket["claim_id"])
        (self.fixture.directory / "stdout.log").write_text("changed")
        with self.assertRaises(Rejected):
            self.capture()
        self.assertEqual(self.host.status("run-1", self.pin), {"Q1": "Running"})

    def test_proof_before_reservation_rejected(self):
        with self.assertRaisesRegex(Rejected, "task not reserved"):
            self.capture()
        ticket = self.reserve()
        with self.assertRaisesRegex(Rejected, "claim mismatch"):
            self.capture()
        self.assertEqual(self.ingest(self.proof(ticket)), {"Q1": "Evidenced"})

    def test_interrupt_never_retries(self):
        ticket = self.reserve()
        e = self.proof(ticket)
        self.assertEqual(self.host.interrupt("run-1",self.pin,"Q1","lost runner"),
                         {"Q1":"Escalated"})
        with self.assertRaisesRegex(Rejected,"task not awaiting review"):
            self.ingest(e)
        with self.assertRaisesRegex(Rejected,"task not reservable"):
            self.reserve()
        self.assertEqual(self.host.ready("run-1",self.pin),[])

    def test_capture_alone_never_unlocks_dependency(self):
        ticket=self.reserve()
        self.fixture.capture_for(ticket["claim_id"])
        self.assertEqual(self.capture(),{"Q1":"AwaitingReview"})
        self.assertEqual(self.host.ready("run-1",self.pin),[])
        second=Coordinator(self.database,self.binary)
        try:
            self.assertEqual(second.status("run-1",self.pin),{"Q1":"AwaitingReview"})
        finally:
            second.close()
        self.assertEqual(self.ingest(self.fixture.review()),{"Q1":"Evidenced"})

    def test_two_failures_new_nonce_and_escalate(self):
        t1=self.reserve()
        self.ingest(self.proof(t1,"INSUFFICIENT"))
        t2=self.reserve()
        self.assertEqual(t2["attempt"],2)
        self.assertNotEqual(t1["claim_id"],t2["claim_id"])
        self.assertEqual(self.ingest(self.proof(t2,"INSUFFICIENT")),{"Q1":"Escalated"})
        with self.assertRaisesRegex(Rejected,"task not reservable"):
            self.reserve()

if __name__ == "__main__":
    unittest.main()
