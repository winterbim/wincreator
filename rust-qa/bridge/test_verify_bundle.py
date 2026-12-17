"""Integration tests use real WinCreator capture and review, not mock files.
Review identities are fixtures, not a real independent reviewer.
"""
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

from verify_bundle import Expected, Rejected, verify_bundle, wc, cp


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.remote = "https://example.invalid/fixture.git"
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.project), *args],
                                           stderr=subprocess.STDOUT, text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("remote", "add", "origin", self.remote)
        (self.project / "fixture.txt").write_text("fixture\n")
        git("add", "fixture.txt")
        git("commit", "-qm", "fixture")
        self.revision = git("rev-parse", "HEAD")
        self.command = (sys.executable, "-c", "print('fixture')")
        self.capture_for("Q1")

    def capture_for(self, claim_id):
        self.claim_id = claim_id
        self.ledger = self.root / (claim_id + "-PROOF_LEDGER.md")
        self.ledger.write_text(
            "| ID | Level | Claim | Gate (what proves it) | Status | Evidence |\n"
            "|----|-------|-------|------------------------|--------|----------|\n"
            f"| {claim_id} | Micro | prints fixture | python fixture | CLAIMED | |\n",
            encoding="utf-8")
        self.capture, path, code = wc.run_and_attest(
            claim_id, self.command, ledger=str(self.ledger), cwd=str(self.project),
            attest_dir=str(self.root / "attestations"), builder="fixture-builder",
            tier="standard", quiet=True)
        self.assertEqual(code, 0)
        self.directory = Path(path).parent
        self.path = path

    def review(self, verdict="EVIDENCED", alter_packet=False, automatic=False):
        packet = cp.create_packet(self.path)
        if alter_packet:
            packet["payload"]["stdout"]["tail"] = "invented output"
            packet["digest"] = cp.digest(packet["payload"])
        pp = self.root / "packet.json"
        cp.write_packet(packet, pp)
        review, _ = wc.review_attestation(
            self.path, verdict, "fixture-skeptic", ledger=str(self.ledger),
            challenge="fixture challenge, not independent review",
            challenge_packet=str(pp), automatic=automatic)
        return Expected(self.remote, self.revision, self.claim_id, "prints fixture",
                        self.command, "fixture-builder", "fixture-skeptic",
                        self.capture["digest"]["value"], review["digest"]["value"])

    def verify(self, expected):
        return verify_bundle(self.directory, self.ledger, expected)

    def test_native_roundtrip(self):
        self.assertEqual(self.verify(self.review()).verdict, "EVIDENCED")

    def test_insufficient_is_not_promoted(self):
        self.assertEqual(self.verify(self.review("INSUFFICIENT")).verdict, "INSUFFICIENT")

    def test_wrong_trusted_pin(self):
        e = self.review()
        with self.assertRaisesRegex(Rejected, "capture pin mismatch"):
            self.verify(replace(e, capture_digest="0" * 64))

    def test_cross_project_or_revision(self):
        e = self.review()
        for change in ({"project_remote": "other"}, {"revision": "a" * 40}):
            with self.assertRaisesRegex(Rejected, "project/revision mismatch"):
                self.verify(replace(e, **change))

    def test_wrong_command_or_claim(self):
        e = self.review()
        with self.assertRaisesRegex(Rejected, "command mismatch"):
            self.verify(replace(e, command=("true",)))
        with self.assertRaisesRegex(Rejected, "claim mismatch"):
            self.verify(replace(e, claim="unrelated"))

    def test_forged_identity(self):
        e = self.review()
        with self.assertRaisesRegex(Rejected, "identity mismatch"):
            self.verify(replace(e, reviewer="other-skeptic"))
        with self.assertRaisesRegex(Rejected, "same identity"):
            self.verify(replace(e, reviewer=e.builder))

    def test_automatic_review_rejected(self):
        with self.assertRaisesRegex(Rejected, "automatic review"):
            self.verify(self.review(automatic=True))

    def test_recomputed_packet_rejected(self):
        with self.assertRaisesRegex(Rejected, "challenge projection mismatch"):
            self.verify(self.review(alter_packet=True))

    def test_modified_log(self):
        e = self.review()
        (self.directory / "stdout.log").write_text("fake")
        with self.assertRaisesRegex(Rejected, "native capture verification"):
            self.verify(e)

    def test_modified_ledger(self):
        e = self.review()
        self.ledger.write_text(self.ledger.read_text().replace("verdict=EVIDENCED", "verdict=DISPROVEN"))
        with self.assertRaisesRegex(Rejected, "ledger does not bind"):
            self.verify(e)

    def test_missing_review(self):
        e = self.review()
        (self.directory / "review.json").unlink()
        with self.assertRaises(Rejected):
            self.verify(e)

    def test_symlink_rejected(self):
        e = self.review()
        path = self.directory / "stdout.log"
        moved = self.root / "moved.log"
        path.rename(moved)
        path.symlink_to(moved)
        with self.assertRaisesRegex(Rejected, "symlink refused"):
            self.verify(e)


if __name__ == "__main__":
    unittest.main()
