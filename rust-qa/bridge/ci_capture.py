#!/usr/bin/env python3
"""Trusted CI pilot only: reserve and capture a fixed project test gate.

Do not expose this entrypoint to an agent, an untrusted PR, or a production
machine. The CI workflow is the pilot authority, NOT a human signature.
It uses existing WinCreator capture and deliberately leaves review pending.
"""
import argparse
import json
from pathlib import Path
import secrets
import sys

from coordinator import Coordinator, sha
from verify_bundle import wc, cp, require
import quick_prove


PROFILES = {
    "node-test": (["npm", "test"], "The declared npm test suite succeeds"),
    "rust-core": (["cargo", "test", "--locked", "-p", "aevum-core"],
                  "The declared aevum-core Rust test suite succeeds"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--expected-remote", required=True)
    parser.add_argument("--expected-revision", required=True)
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument("--trusted-ci-pilot", action="store_true", required=True)
    args = parser.parse_args()
    root = args.repo.resolve(strict=True)
    out = args.out.resolve()
    require(root != out and root not in out.parents, "evidence must be outside target checkout")
    require(not out.exists(), "use a fresh evidence directory")
    before = wc.git_context(str(root))
    require(before.get("available") is True and before.get("dirty") is False,
            "clean Git checkout required")
    require(before.get("commit") == args.expected_revision and
            before.get("remote") == args.expected_remote, "unexpected target revision or remote")
    command, claim = PROFILES[args.profile]
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    plan = {"project": args.project, "remote": args.expected_remote,
            "revision": args.expected_revision, "run": "ci-" + secrets.token_hex(16),
            "tasks": [{"id": "test-suite", "claim": claim, "command": command,
                       "builder": "ci-builder", "reviewer": "independent-skeptic", "deps": []}]}
    pin = sha(plan)
    (out / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    host = Coordinator(out / "qa.sqlite", args.binary)
    try:
        host.register(plan, pin)
        ticket = host.reserve(plan["run"], pin, "test-suite")
        (out / "ticket.json").write_text(json.dumps(ticket, indent=2) + "\n", encoding="utf-8")
        ledger = out / "PROOF_LEDGER.md"
        quick_prove.ensure_claim(str(ledger), ticket["claim_id"], claim, command)
        capture, capture_path, code = wc.run_and_attest(
            ticket["claim_id"], command, ledger=str(ledger), cwd=str(root),
            attest_dir=str(out / "attestations"), tier="standard", builder="ci-builder",
            timeout=300, max_output_bytes=4*1024*1024)
        after = wc.git_context(str(root))
        if after != before:
            host.interrupt(plan["run"], pin, "test-suite", "Git state changed during trusted CI gate")
            raise RuntimeError("Gate changed Git state; proof quarantined")
        digest = capture["digest"]["value"]
        state = host.capture(plan["run"], pin, "test-suite",
                             Path(capture_path).parent, ledger, digest)
        cp.write_packet(cp.create_packet(capture_path), out / "challenge-packet.json")
        summary = {"kind": "trusted-ci-pilot/v1", "project": args.project,
                   "revision": args.expected_revision, "run": plan["run"],
                   "plan_pin": pin, "capture_pin": digest,
                   "capture_path": str(Path(capture_path).relative_to(out)),
                   "capture_status": capture["payload"]["capture"]["status"],
                   "state": state, "review": "NOT_PERFORMED",
                   "production_authority": False}
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2))
        return 0 if code == 0 and state == {"test-suite": "AwaitingReview"} else 2
    finally:
        host.close()


if __name__ == "__main__":
    sys.exit(main())
