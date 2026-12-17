"""Live integration against a pinned checkout of the actual VEOR repository.

The native self-demo creates ephemeral test keys and executes a trusted
fixture gateway. It is not a production authority or an OS sandbox test.
"""
from dataclasses import replace
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from verify_bundle import Rejected
from verify_veor import VeorExpected, verify_receipt


class LiveVeor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["VEOR_ROOT"]).resolve(strict=True)
        cls.node = shutil.which("node")
        if not cls.node:
            raise RuntimeError("Node is required")
        cls.cli = cls.root / "src/cli.js"
        subprocess.run([cls.node, "examples/self-demo.js"], cwd=cls.root,
                       timeout=60, check=True)
        cls.evidence = cls.root / "evidence/current"
        cls.policy = subprocess.check_output(
            [cls.node, "--input-type=module", "-e",
             "import {PolicyBundle} from './src/policy-bundle.js';"
             "console.log(PolicyBundle.load('policies/veor-self.json').digest)"],
            cwd=cls.root, text=True, timeout=10).strip()
        cls.target = str(cls.root / "CONSTITUTION.md")
        cls.args = hashlib.sha256(json.dumps({"path": cls.target}, separators=(",", ":"),
                                             ensure_ascii=False).encode()).hexdigest()

    def fixture(self, label, decision, executed, tool):
        receipt = self.evidence / f"self-{label}-receipt.json"
        pub = self.evidence / f"self-{label}-receipt.pub.pem"
        doc = json.loads(receipt.read_text())
        # Exact digest pin comes from the controlled fixture capture only.
        # The production caller must obtain it from independent authority.
        expected = VeorExpected(hashlib.sha256(pub.read_bytes()).hexdigest(),
                                doc["digest"], self.policy, tool, self.args,
                                doc["body"]["resultDigest"] if executed else None,
                                decision, executed)
        return receipt, pub, expected

    def verify(self, receipt, pub, expected, **kwargs):
        return verify_receipt(self.node, self.cli, receipt, pub, expected, **kwargs)

    def test_allowed_read_is_not_semantic_proof(self):
        r,p,e = self.fixture("allow", "ALLOW", True, "filesystem.read_file")
        result = self.verify(r,p,e,require_os_isolation=False)
        self.assertTrue(result["executed"])
        self.assertFalse(result["semantic_verified"])
        self.assertFalse(result["os_isolation_evidenced"])

    def test_default_refuses_unisolated_effect(self):
        r,p,e = self.fixture("allow", "ALLOW", True, "filesystem.read_file")
        with self.assertRaisesRegex(Rejected, "OS isolation not evidenced"):
            self.verify(r,p,e)

    def test_deny_is_not_execution(self):
        r,p,e = self.fixture("deny", "DENY", False, "veor.self.delete")
        self.assertFalse(self.verify(r,p,e)["executed"])

    def test_wrong_expected_call(self):
        r,p,e = self.fixture("allow", "ALLOW", True, "filesystem.read_file")
        with self.assertRaisesRegex(Rejected, "receipt call or decision mismatch"):
            self.verify(r,p,replace(e,args_digest="0"*64),require_os_isolation=False)

    def test_wrong_public_key_pin(self):
        r,p,e = self.fixture("allow", "ALLOW", True, "filesystem.read_file")
        with self.assertRaisesRegex(Rejected, "receipt key pin mismatch"):
            self.verify(r,p,replace(e,public_key_sha256="0"*64))

    def test_tamper_rejected_by_native_signature(self):
        r,p,e = self.fixture("allow", "ALLOW", True, "filesystem.read_file")
        doc = json.loads(r.read_text())
        doc["signature"] = ("A" if doc["signature"][0] != "A" else "B") + doc["signature"][1:]
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d).resolve() / "receipt.json"
            fake.write_text(json.dumps(doc))
            with self.assertRaisesRegex(Rejected, "native VEOR verification failed"):
                self.verify(fake,p,e,require_os_isolation=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
