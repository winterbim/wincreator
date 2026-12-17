#![forbid(unsafe_code)]
// Internal projection process. Its input MUST come from the trusted host's
// authenticated plan and verified journal. This is not a public verifier.
use std::io::{self, Read};
use wincreator_qa_kernel::{Capture,CaptureResult,Engine,ProofVerifier,Review,RunKey,Task,Ticket,Verdict};

struct HostProjection;
impl ProofVerifier for HostProjection {
    fn verify_capture(&self, _: &Capture) -> bool { true }
    fn verify_review(&self, _: &Review) -> bool { true }
}
fn bytes(s: &str) -> Result<Vec<u8>, String> {
    if s.len()%2 != 0 || !s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        return Err("invalid hex".into());
    }
    (0..s.len()).step_by(2).map(|i| u8::from_str_radix(&s[i..i+2],16).map_err(|_|"invalid hex".into())).collect()
}
fn digest(s: &str) -> Result<[u8;32],String> {
    bytes(s)?.try_into().map_err(|_| "invalid digest length".into())
}
fn err<T: std::fmt::Debug>(e:T)->String { format!("{e:?}") }
fn run(input:&str)->Result<String,String> {
    let mut lines=input.lines();
    let first=lines.next().ok_or("missing plan")?.split('\t').collect::<Vec<_>>();
    let ["R", project, revision, run_id, plan] = first.as_slice() else { return Err("invalid header".into()); };
    let key=RunKey{project:(*project).into(),revision:(*revision).into(),run_id:(*run_id).into(),approved_plan:digest(plan)?};
    let mut tasks=Vec::new();
    let mut ids=Vec::new();
    let mut ended=false;
    for line in lines.by_ref() {
        if line=="END" { ended=true; break; }
        let fields=line.split('\t').collect::<Vec<_>>();
        let ["T", id, claim, gate, deps]=fields.as_slice() else { return Err("invalid task".into()); };
        ids.push((*id).to_owned());
        tasks.push(Task{id:(*id).into(),claim:String::from_utf8(bytes(claim)?).map_err(err)?,
            gate_digest:digest(gate)?,depends_on:if deps.is_empty(){vec![]}else{deps.split(',').map(str::to_owned).collect()}});
        if tasks.len()>1024 { return Err("too many tasks".into()); }
    }
    if !ended { return Err("missing END".into()); }
    let mut engine=Engine::new(key,tasks,HostProjection).map_err(err)?;
    let mut active:Option<Ticket>=None;
    for (i,line) in lines.enumerate() {
        if i>=8192 { return Err("too many transitions".into()); }
        let fields=line.split('\t').collect::<Vec<_>>();
        match fields.as_slice() {
            ["S",id,builder] => { active=Some(engine.start(id,builder).map_err(err)?); }
            ["C",artifact,result] => {
                let t=active.clone().ok_or("missing active ticket")?;
                let result=match *result {"Passed"=>CaptureResult::Passed,"Failed"=>CaptureResult::Failed,"Error"=>CaptureResult::Error,_=>return Err("invalid capture result".into())};
                engine.capture(Capture{ticket:t,artifact_id:(*artifact).into(),result}).map_err(err)?;
                if result!=CaptureResult::Passed {active=None;}
            }
            ["V",capture,artifact,reviewer,verdict] => {
                let t=active.take().ok_or("missing active ticket")?;
                let verdict=match *verdict {"EVIDENCED"=>Verdict::Evidenced,"INSUFFICIENT"=>Verdict::Insufficient,"DISPROVEN"=>Verdict::Disproven,_=>return Err("invalid verdict".into())};
                engine.review(Review{ticket:t,capture_id:(*capture).into(),artifact_id:(*artifact).into(),reviewer:(*reviewer).into(),verdict}).map_err(err)?;
            }
            ["X",id] => engine.retry(id).map_err(err)?,
            ["I",id] => { engine.interrupt(id).map_err(err)?; active=None; }
            _ => return Err("invalid transition".into()),
        }
    }
    ids.sort();
    let mut out=String::from("HOST_PROJECTION_ONLY\n");
    for id in ids { out.push_str(&format!("{id}\t{:?}\n",engine.status(&id).map_err(err)?)); }
    Ok(out)
}
fn main()->std::process::ExitCode {
    let mut input=String::new();
    let result=io::stdin().take(16*1024*1024+1).read_to_string(&mut input)
        .map_err(err).and_then(|_|if input.len()>16*1024*1024{Err("oversize input".into())}else{run(&input)});
    match result {Ok(out)=>{print!("{out}");std::process::ExitCode::SUCCESS},Err(e)=>{eprintln!("{e}");std::process::ExitCode::FAILURE}}
}
