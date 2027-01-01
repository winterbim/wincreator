"""Read-only adapter to the real VEOR verifier, never an execution grant.

The receipt key, digest and all expected values must come from trusted host
configuration. A forwarded tool is not necessarily a successful tool. The
current VEOR gateway emits sandbox:null; production isolation checks fail
closed for that gateway. This module does not start a downstream tool.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import re
import subprocess

from verify_bundle import Rejected, regular, require


@dataclass(frozen=True)
class VeorExpected:
    public_key_sha256: str
    receipt_digest: str
    policy_digest: str
    tool: str
    args_digest: str
    result_digest: str | None
    decision: str
    executed: bool


def verify_receipt(node, cli, receipt, public_key, expected, *, require_os_isolation=True):
    require(isinstance(expected, VeorExpected), "trusted receipt expectations required")
    require(type(expected.executed) is bool and expected.decision in ("ALLOW", "REVIEW", "DENY"),
            "invalid expected decision")
    for value in (expected.public_key_sha256, expected.receipt_digest,
                  expected.policy_digest, expected.args_digest):
        require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value),
                "invalid receipt pin")
    require(expected.result_digest is None or
            re.fullmatch(r"[a-f0-9]{64}", expected.result_digest), "invalid result pin")
    receipt, public_key = regular(receipt), regular(public_key)
    require(hashlib.sha256(public_key.read_bytes()).hexdigest() == expected.public_key_sha256,
            "receipt key pin mismatch")
    try:
        doc = json.loads(receipt.read_text(encoding="utf-8"))
        body = doc["body"]
        require(doc["digest"] == expected.receipt_digest, "receipt pin mismatch")
        native = subprocess.run([str(node), str(cli), "verify", "receipt", str(receipt),
                                 "--public", str(public_key)], text=True,
                                capture_output=True, timeout=10, check=False)
        require(native.returncode == 0, "native VEOR verification failed")
        result = json.loads(native.stdout)
        require(result.get("kind") == "veor.receipt-verify/v1" and result.get("ok") is True
                and all(result.get("checks", {}).get(k) is True
                        for k in ("structure", "digest", "signature"))
                and result.get("digest") == expected.receipt_digest,
                "native receipt binding failed")
        fields = {"policyDigest": expected.policy_digest, "tool": expected.tool,
                  "argsDigest": expected.args_digest, "resultDigest": expected.result_digest,
                  "decision": expected.decision, "executed": expected.executed}
        require(all(k in body and body[k] == v for k, v in fields.items())
                and type(body["executed"]) is bool, "receipt call or decision mismatch")
        require((body["decision"] == "ALLOW") == body["executed"],
                "inconsistent executed/decision")
        require(body["executed"] or body["resultDigest"] is None, "blocked effect has result")
        isolation = body.get("sandbox")
        if require_os_isolation and body["executed"]:
            require(isinstance(isolation, dict) and isolation.get("osEnforced") is True,
                    "OS isolation not evidenced")
        return {"receipt_digest": expected.receipt_digest, "executed": body["executed"],
                "decision": body["decision"], "semantic_verified": body.get("verified") is True,
                "os_isolation_evidenced": isinstance(isolation, dict)
                    and isolation.get("osEnforced") is True}
    except Rejected:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.TimeoutExpired) as e:
        raise Rejected("malformed or unreadable VEOR receipt") from e
