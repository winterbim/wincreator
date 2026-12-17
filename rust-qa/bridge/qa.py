#!/usr/bin/env python3
"""Trusted host CLI for QA coordination (no effect execution or signing).

Pins are obtained out of band from the authority; the CLI never treats an
agent-supplied digest as permission. Do not expose this CLI to agents.
"""
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from coordinator import Coordinator
from verify_bundle import Rejected, regular


def strict_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate plan field")
        out[key] = value
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--binary", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("register", "status", "ready", "reserve", "capture", "review", "interrupt"):
        p = sub.add_parser(name)
        p.add_argument("--pin", required=True)
        if name == "register":
            p.add_argument("--plan", required=True, type=Path)
        else:
            p.add_argument("--run", required=True)
        if name in ("reserve", "capture", "review", "interrupt"):
            p.add_argument("--task", required=True)
        if name in ("capture", "review"):
            p.add_argument("--directory", required=True, type=Path)
            p.add_argument("--ledger", required=True, type=Path)
            p.add_argument("--capture-pin", required=True)
        if name == "review":
            p.add_argument("--review-pin", required=True)
        if name == "interrupt":
            p.add_argument("--reason", required=True)
    a = parser.parse_args()
    host = None
    try:
        host = Coordinator(a.db, a.binary)
        if a.action == "register":
            plan = json.loads(regular(a.plan.absolute()).read_text(encoding="utf-8"),
                              object_pairs_hook=strict_object)
            host.register(plan, a.pin)
            value = {"run": plan["run"], "state": host.status(plan["run"], a.pin)}
        elif a.action in ("status", "ready"):
            value = getattr(host, a.action)(a.run, a.pin)
        elif a.action == "reserve":
            value = host.reserve(a.run, a.pin, a.task)
        elif a.action == "interrupt":
            value = host.interrupt(a.run, a.pin, a.task, a.reason)
        elif a.action == "capture":
            value = host.capture(a.run, a.pin, a.task, a.directory.absolute(),
                                 a.ledger.absolute(), a.capture_pin)
        else:
            value = host.ingest(a.run, a.pin, a.task, a.directory.absolute(),
                                a.ledger.absolute(), a.capture_pin, a.review_pin)
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return 0
    except (Rejected, ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as e:
        print(f"QA rejected: {e}", file=sys.stderr)
        return 2
    finally:
        if host is not None:
            host.close()


if __name__ == "__main__":
    sys.exit(main())
