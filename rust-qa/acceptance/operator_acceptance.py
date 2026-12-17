#!/usr/bin/env python3
"""Black-box operator acceptance, run in a separate CI job.
Uses only documented process interfaces. The reviewer is a scripted TEST
identity; it is not an independent AI or human security sign-off.
"""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[2]
QA=ROOT/"rust-qa/bridge/qa.py"
WC=ROOT/"skill/wincreator/scripts/wincreator.py"
CP=ROOT/"skill/wincreator/scripts/challenge_packet.py"
BINARY=Path(os.environ["QA_REPLAY_BINARY"]).resolve(strict=True)
PY=sys.executable


def invoke(argv, cwd=None, code=0):
    p=subprocess.run([str(x) for x in argv],cwd=cwd,text=True,capture_output=True,timeout=30)
    if p.returncode!=code:
        raise AssertionError(f"Expected {code}, got {p.returncode}: {argv!r}\n{p.stdout}\n{p.stderr}")
    return p.stdout


def check(ok, label):
    if not ok:
        raise AssertionError(label)
    print("ACCEPTANCE PASS:",label,flush=True)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp).resolve()
        target=base/"project";target.mkdir()
        remote="https://example.invalid/operator-project.git"
        def git(*args):
            return invoke(["git","-C",target,*args]).strip()
        git("init","-q");git("config","user.name","QA fixture");git("config","user.email","fixture@example.invalid")
        git("remote","add","origin",remote)
        (target/"app.py").write_text("def add(a,b):\n    return a+b\n")
        (target/"check.py").write_text("from app import add\nassert add(2,3)==5\nassert add(-2,3)==1\nprint('2 assertions passed')\n")
        (target/"mutant.py").write_text("from app import add\nassert add(2,3)==6\n")
        git("add",".");git("commit","-qm","fixture")
        revision=git("rev-parse","HEAD")
        cmd=[PY,"-B","check.py"]
        bad=[PY,"-B","mutant.py"]
        slow=[PY,"-B","-c","import time; time.sleep(2)"]
        def task(id,command,deps):
            return {"id":id,"claim":"check "+id,"command":command,"deps":deps,
                    "builder":"operator-fixture","reviewer":"skeptic-fixture"}
        plan={"project":"operator-project","remote":remote,"revision":revision,"run":"operator-run",
              "tasks":[task("a",cmd,[]),task("b",bad,["a"]),task("c",cmd,["b"]),
                       task("d",slow,[])]}
        pin=hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
        plan_path=base/"plan.json";plan_path.write_text(json.dumps(plan))
        db=base/"qa.sqlite"
        def cli(action,*args,code=0,pin_=pin):
            opts=[PY,"-B",QA,"--db",db,"--binary",BINARY,action,"--pin",pin_]
            if action!="register":opts+=["--run",plan["run"]]
            out=invoke(opts+list(args),code=code)
            return json.loads(out) if code==0 else None
        cli("register","--plan",plan_path,pin_="0"*64,code=2)
        cli("register","--plan",plan_path)
        check(cli("ready")==["a","d"],"approved plan and ready dependency graph")
        cli("reserve","--task","b",code=2)
        check(cli("status")["b"]=="Pending","dependent reservation refused")
        def capture(ticket,expected_code,timeout="10"):
            work=base/ticket["claim_id"];work.mkdir()
            ledger=work/"ledger.md"
            ledger.write_text("| ID | Level | Claim | Gate (what proves it) | Status | Evidence |\n"
              "|----|-------|-------|------------------------|--------|----------|\n"
              f"| {ticket['claim_id']} | Micro | {ticket['claim']} | {shlex.join(ticket['command'])} | CLAIMED | |\n")
            invoke([PY,"-B",WC,"prove",ticket["claim_id"],"--ledger",ledger,
                    "--attest-dir",work/"attestations","--tier","standard","--builder",ticket["builder"],
                    "--timeout",timeout,"--",*ticket["command"]],cwd=target,code=expected_code)
            paths=list((work/"attestations").rglob("attestation.json"))
            if len(paths)!=1:raise AssertionError("expected exactly one native capture")
            att=paths[0];digest=json.loads(att.read_text())["digest"]["value"]
            args=["--task",ticket["task"],"--directory",att.parent,"--ledger",ledger,"--capture-pin",digest]
            return work,ledger,att,args
        a=cli("reserve","--task","a")
        cli("reserve","--task","d",code=2)
        work,ledger,att,args=capture(a,0)
        check(cli("capture",*args)["a"]=="AwaitingReview","actual successful capture waits for review")
        check(cli("ready")==[],"pending independent review blocks dispatch")
        packet=work/"packet.json"
        invoke([PY,"-B",CP,"create","--attestation",att,"--out",packet])
        review_args=[PY,"-B",WC,"review",a["claim_id"],"--verdict","evidenced",
            "--challenge","TEST FIXTURE: checked output and negative input assertions",
            "--challenge-packet",packet,"--attestation",att,"--ledger",ledger]
        invoke(review_args+["--reviewer",a["builder"]],code=2)
        invoke(review_args+["--reviewer",a["reviewer"]])
        review=json.loads((att.parent/"review.json").read_text())
        rp=review["digest"]["value"]
        cli("review",*args,"--review-pin","0"*64,code=2)
        check(cli("status")["a"]=="AwaitingReview","invalid review pin leaves state unchanged")
        check(cli("review",*args,"--review-pin",rp)["a"]=="Evidenced","fixture review imports via public CLI")
        cli("review",*args,"--review-pin",rp,code=2)
        check(cli("ready")==["b","d"],"restart and duplicate review refusal")
        b=cli("reserve","--task","b");_,_,_,args=capture(b,1)
        check(cli("capture",*args)["b"]=="Failed","actual assertion failure detected")
        b2=cli("reserve","--task","b")
        check(b2["claim_id"]!=b["claim_id"],"retry receives fresh reservation")
        cli("capture",*args,code=2)
        _,_,_,args=capture(b2,1)
        check(cli("capture",*args)["b"]=="Escalated","second real failure escalates")
        cli("reserve","--task","c",code=2)
        d=cli("reserve","--task","d");_,_,_,args=capture(d,2,"0.1")
        check(cli("capture",*args)["d"]=="Escalated","timeout quarantines uncertain execution")
        cli("reserve","--task","d",code=2)
        check(cli("ready")==[] and cli("status")=={"a":"Evidenced","b":"Escalated","c":"Pending","d":"Escalated"},
              "final state survives new operator processes; unsafe work stays blocked")
        print("BLACK_BOX_ACCEPTANCE_COMPLETE; scripted reviewer only; no independent sign-off")


if __name__=="__main__":
    main()
