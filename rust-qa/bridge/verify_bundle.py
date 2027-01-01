"""Read-only WinCreator bridge for a trusted QA host.

Expected values MUST originate in the authenticated authority, never the agent
or the evidence bundle. This is not an authority, sandbox, or identity service.
Only immutable, host-owned snapshots are supported; no concurrent untrusted
writers. The bridge deliberately does not execute project code.
"""
from dataclasses import dataclass
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skill" / "wincreator" / "scripts"))
import wincreator as wc
import challenge_packet as cp


class Rejected(ValueError):
    pass


@dataclass(frozen=True)
class Expected:
    project_remote: str
    revision: str
    claim_id: str
    claim: str
    command: tuple[str, ...]
    builder: str
    reviewer: str
    capture_digest: str
    review_digest: str


@dataclass(frozen=True)
class Verified:
    capture_digest: str
    review_digest: str
    capture_status: str
    verdict: str
    reviewer: str


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def regular(path):
    path = Path(path)
    require(path.is_absolute(), "absolute host path required")
    require(not any(p.is_symlink() for p in (path, *path.parents)), "symlink refused")
    require(path.is_file() and path.stat().st_size <= 16 * 1024 * 1024, "invalid evidence file")
    return path


@dataclass(frozen=True)
class CaptureExpected:
    project_remote: str
    revision: str
    claim_id: str
    claim: str
    command: tuple[str, ...]
    builder: str
    capture_digest: str


def _read_capture(directory, expected):
    require(isinstance(expected, (CaptureExpected, Expected)), "trusted expectations required")
    require(bool(re.fullmatch(r"[0-9a-f]{64}", expected.capture_digest)), "invalid digest pin")
    require(bool(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected.revision)),
            "invalid revision")
    require(bool(expected.project_remote and expected.claim_id and expected.claim.strip()
                 and expected.command and expected.builder), "missing expected binding")
    directory = Path(directory)
    capture = regular(directory / "attestation.json")
    c = wc._load_json(capture)
    wc.validate_attestation_document(c)
    p = c["payload"]
    require(c["digest"]["value"] == expected.capture_digest
            and wc.canonical_digest(p) == expected.capture_digest, "capture pin mismatch")
    require(p["policy"]["tier"] in ("standard", "regulated"), "review tier insufficient")
    require(p["git"].get("available") is True
            and p["git"].get("dirty") is False
            and p["git"].get("commit") == expected.revision
            and p["git"].get("remote") == expected.project_remote, "project/revision mismatch")
    require(p["claim"]["id"] == expected.claim_id and p["claim"]["text"] == expected.claim,
            "claim mismatch")
    require(tuple(p["command"]) == expected.command, "command mismatch")
    require(p["builder"] == expected.builder, "identity mismatch")
    require(not p["files"], "external attested files not supported in this bridge")
    for name in ("stdout", "stderr"):
        require(p[name]["path"] == name + ".log", "unexpected log path")
        require(p[name]["body_stored"] is True and p[name]["truncated"] is False,
                "incomplete retained log")
        regular(directory / p[name]["path"])
    ok, errors = wc.verify_attestation(str(capture))
    require(ok, "native capture verification: " + "; ".join(errors))
    status = p["capture"]["status"]
    code = p["capture"]["exit_code"]
    require(status in ("CAPTURED_PASS", "CAPTURED_FAIL", "CAPTURE_ERROR"), "invalid capture status")
    if status == "CAPTURED_PASS":
        require(type(code) is int and code == 0, "inconsistent passing capture")
    if status == "CAPTURED_FAIL":
        require(type(code) is int and code != 0, "inconsistent failing capture")
    return capture, p


def verify_capture_only(directory, ledger, expected: CaptureExpected):
    """Verify a capture before review; a passing capture is still pending."""
    try:
        require(isinstance(expected, CaptureExpected), "trusted capture expectations required")
        capture, p = _read_capture(directory, expected)
        ledger = regular(ledger)
        row = wc.read_claim(str(ledger), expected.claim_id)
        require(row["row_sha256"] == p["claim"]["row_sha256"], "ledger claim mismatch")
        expected_status = {"CAPTURED_PASS": "PENDING", "CAPTURED_FAIL": "DISPROVEN",
                           "CAPTURE_ERROR": "BLOCKED"}[p["capture"]["status"]]
        require(row["status"] == expected_status, "ledger capture status mismatch")
        require(row["evidence"] == wc.capture_evidence_sentence(
            p, str(capture), expected.capture_digest, p["environment"]["cwd"]),
            "ledger does not bind this exact capture")
        return p["capture"]["status"]
    except Rejected:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Rejected("malformed or unreadable capture") from error


def verify_bundle(directory: Path, ledger: Path, expected: Expected) -> Verified:
    """Verify completed Standard/Regulated capture + review, not semantic truth."""
    try:
        require(isinstance(expected, Expected), "trusted expectations required")
        require(bool(re.fullmatch(r"[0-9a-f]{64}", expected.review_digest)), "invalid digest pin")
        require(bool(expected.reviewer) and expected.builder != expected.reviewer, "same identity")
        capture, p = _read_capture(directory, expected)
        directory = Path(directory)
        review = regular(directory / "review.json")
        ledger = regular(ledger)
        r = wc._load_json(review)
        wc.validate_review_document(r)
        q = r["payload"]
        require(r["digest"]["value"] == expected.review_digest
                and wc.canonical_digest(q) == expected.review_digest, "review pin mismatch")
        require(q["reviewer"] == expected.reviewer, "identity mismatch")
        require(q["automatic"] is False, "automatic review refused")
        require(q["capture_status"] == p["capture"]["status"], "capture status mismatch")
        binding = q.get("challenge_packet")
        require(isinstance(binding, dict) and binding.get("path") == "challenge-packet.json",
                "invalid challenge packet path")
        packet = regular(directory / "challenge-packet.json")
        ok, errors = wc.verify_review(str(review), str(capture))
        require(ok, "native review verification: " + "; ".join(errors))
        actual = cp.load_packet(str(packet))
        require(actual == cp.create_packet(str(capture)), "challenge projection mismatch")
        row = wc.read_claim(str(ledger), expected.claim_id)
        require(row["row_sha256"] == p["claim"]["row_sha256"], "ledger claim mismatch")
        require(row["status"] == q["verdict"], "ledger verdict mismatch")
        sentence = wc.review_evidence_sentence(p, str(capture), expected.capture_digest,
                                              r, str(review), str(ledger.parent))
        require(row["evidence"] == sentence, "ledger does not bind this exact review")
        if q["verdict"] == "EVIDENCED":
            require(p["capture"]["status"] == "CAPTURED_PASS"
                    and type(p["capture"]["exit_code"]) is int
                    and p["capture"]["exit_code"] == 0, "nonpassing capture cannot be evidenced")
        return Verified(expected.capture_digest, expected.review_digest,
                        p["capture"]["status"], q["verdict"], q["reviewer"])
    except Rejected:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise Rejected("malformed or unreadable evidence") from error
