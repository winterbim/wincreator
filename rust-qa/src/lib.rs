#![forbid(unsafe_code)]
//! Deterministic QA coordination only. The trusted host owns authentication,
//! authorization, execution, persistence and semantic proof verification.
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RunKey {
    pub project: String,
    pub revision: String,
    pub run_id: String,
    pub approved_plan: [u8; 32],
}
#[derive(Clone, Debug)]
pub struct Task {
    pub id: String,
    pub claim: String,
    pub gate_digest: [u8; 32],
    pub depends_on: Vec<String>,
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ticket {
    pub run: RunKey,
    pub task: String,
    pub claim: String,
    pub gate_digest: [u8; 32],
    pub attempt: u8,
    pub builder: String,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CaptureResult { Passed, Failed, Error }
#[derive(Clone, Debug)]
pub struct Capture {
    pub ticket: Ticket,
    pub artifact_id: String,
    pub result: CaptureResult,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict { Evidenced, Insufficient, Disproven }
#[derive(Clone, Debug)]
pub struct Review {
    pub ticket: Ticket,
    pub capture_id: String,
    pub artifact_id: String,
    pub reviewer: String,
    pub verdict: Verdict,
}
/// Implement ONLY in a trusted host, not in an agent or project under test.
/// Verify authenticated identity, exact run/commit/claim/gate, freshness,
/// authorization and WinCreator capture/review linkage. Never trust raw JSON
/// or an exit code as semantic evidence. No production verifier is shipped.
pub trait ProofVerifier {
    fn verify_capture(&self, capture: &Capture) -> bool;
    fn verify_review(&self, review: &Review) -> bool;
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Status {
    Pending, Running, AwaitingReview, Evidenced, Failed, Escalated,
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Error {
    InvalidPlan, DuplicateTask, MissingDependency, Cycle, UnknownTask,
    NotReady, InvalidIdentity, InvalidTransition, BindingMismatch,
    ReplayedArtifact, Unverified, RetryLimit,
}
#[derive(Clone, Debug)]
struct Entry {
    task: Task,
    status: Status,
    attempt: u8,
    ticket: Option<Ticket>,
    capture_id: Option<String>,
}
pub struct Engine<V> {
    run: RunKey,
    entries: BTreeMap<String, Entry>,
    used: BTreeSet<String>,
    verifier: V,
}
fn valid_id(id: &str) -> bool {
    !id.is_empty() && id.len() <= 128 &&
        id.bytes().all(|b| b.is_ascii_alphanumeric() || b"-_.:/".contains(&b))
}
impl<V: ProofVerifier> Engine<V> {
    /// Caller must authenticate the approved plan and bind its digest to
    /// these exact tasks before constructing an engine.
    pub fn new(run: RunKey, tasks: Vec<Task>, verifier: V) -> Result<Self, Error> {
        if !valid_id(&run.project) || !valid_id(&run.run_id) ||
            !matches!(run.revision.len(), 40 | 64) ||
            !run.revision.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) ||
            run.approved_plan == [0; 32] || tasks.is_empty() || tasks.len() > 1024 {
            return Err(Error::InvalidPlan);
        }
        let mut entries = BTreeMap::new();
        for task in tasks {
            if !valid_id(&task.id) || task.claim.trim().is_empty() ||
                task.claim.len() > 4096 || task.gate_digest == [0; 32] ||
                task.depends_on.len() > 1024 {
                return Err(Error::InvalidPlan);
            }
            let unique: BTreeSet<_> = task.depends_on.iter().collect();
            if unique.len() != task.depends_on.len() { return Err(Error::InvalidPlan); }
            let id = task.id.clone();
            if entries.insert(id, Entry { task, status: Status::Pending,
                attempt: 0, ticket: None, capture_id: None }).is_some() {
                return Err(Error::DuplicateTask);
            }
        }
        for entry in entries.values() {
            if entry.task.depends_on.iter().any(|id| !entries.contains_key(id)) {
                return Err(Error::MissingDependency);
            }
        }
        // Validate DAG without recursion, including disconnected cycles.
        let mut visited = BTreeSet::new();
        loop {
            let before = visited.len();
            for (id, entry) in &entries {
                if entry.task.depends_on.iter().all(|d| visited.contains(d)) {
                    visited.insert(id.clone());
                }
            }
            if visited.len() == entries.len() { break; }
            if visited.len() == before { return Err(Error::Cycle); }
        }
        Ok(Self { run, entries, used: BTreeSet::new(), verifier })
    }
    pub fn status(&self, id: &str) -> Result<Status, Error> {
        self.entries.get(id).map(|e| e.status.clone()).ok_or(Error::UnknownTask)
    }
    pub fn ready(&self) -> Vec<String> {
        // Sequential by design: a capture awaiting independent review
        // does not free the slot for the next task.
        if self.entries.values().any(|e| matches!(e.status, Status::Running | Status::AwaitingReview)) {
            return Vec::new();
        }
        self.entries.iter().filter(|(_, e)| e.status == Status::Pending &&
            e.task.depends_on.iter().all(|d| self.entries.get(d).is_some_and(|p| p.status == Status::Evidenced)))
            .map(|(id, _)| id.clone()).collect()
    }
    /// Issues a coordination ticket, NOT permission to execute a tool.
    pub fn start(&mut self, id: &str, builder: &str) -> Result<Ticket, Error> {
        if !valid_id(builder) { return Err(Error::InvalidIdentity); }
        if !self.entries.contains_key(id) { return Err(Error::UnknownTask); }
        if !self.ready().iter().any(|x| x == id) { return Err(Error::NotReady); }
        let e = self.entries.get_mut(id).ok_or(Error::UnknownTask)?;
        e.attempt += 1;
        let ticket = Ticket { run: self.run.clone(), task: id.to_owned(),
            claim: e.task.claim.clone(), gate_digest: e.task.gate_digest,
            attempt: e.attempt, builder: builder.to_owned() };
        e.ticket = Some(ticket.clone());
        e.capture_id = None;
        e.status = Status::Running;
        Ok(ticket)
    }
    pub fn capture(&mut self, c: Capture) -> Result<(), Error> {
        let e = self.entries.get_mut(&c.ticket.task).ok_or(Error::UnknownTask)?;
        if e.status != Status::Running { return Err(Error::InvalidTransition); }
        if e.ticket.as_ref() != Some(&c.ticket) { return Err(Error::BindingMismatch); }
        if !valid_id(&c.artifact_id) { return Err(Error::Unverified); }
        if self.used.contains(&c.artifact_id) { return Err(Error::ReplayedArtifact); }
        if !self.verifier.verify_capture(&c) { return Err(Error::Unverified); }
        self.used.insert(c.artifact_id.clone());
        e.capture_id = Some(c.artifact_id);
        e.status = match c.result {
            CaptureResult::Passed => Status::AwaitingReview,
            CaptureResult::Error => Status::Escalated,
            _ if e.attempt >= 2 => Status::Escalated,
            _ => Status::Failed,
        };
        Ok(())
    }
    pub fn review(&mut self, r: Review) -> Result<(), Error> {
        let e = self.entries.get_mut(&r.ticket.task).ok_or(Error::UnknownTask)?;
        if e.status != Status::AwaitingReview { return Err(Error::InvalidTransition); }
        if e.ticket.as_ref() != Some(&r.ticket) ||
            e.capture_id.as_ref() != Some(&r.capture_id) { return Err(Error::BindingMismatch); }
        if !valid_id(&r.reviewer) || r.reviewer == r.ticket.builder { return Err(Error::InvalidIdentity); }
        if !valid_id(&r.artifact_id) { return Err(Error::Unverified); }
        if self.used.contains(&r.artifact_id) { return Err(Error::ReplayedArtifact); }
        if !self.verifier.verify_review(&r) { return Err(Error::Unverified); }
        self.used.insert(r.artifact_id);
        e.status = match r.verdict {
            Verdict::Evidenced => Status::Evidenced,
            _ if e.attempt >= 2 => Status::Escalated,
            _ => Status::Failed,
        };
        Ok(())
    }
    /// Explicit retry after a verified failure; never after two failures.
    /// A changed claim/gate/commit requires a new authenticated plan/run.
    pub fn retry(&mut self, id: &str) -> Result<(), Error> {
        let e = self.entries.get_mut(id).ok_or(Error::UnknownTask)?;
        if e.attempt >= 2 { return Err(Error::RetryLimit); }
        if e.status != Status::Failed { return Err(Error::InvalidTransition); }
        e.status = Status::Pending;
        e.ticket = None;
        e.capture_id = None;
        Ok(())
    }
    /// A crash or uncertain effect is not a verified failure. Quarantine it:
    /// no automatic retry and no dependent task may treat it as evidenced.
    pub fn interrupt(&mut self, id: &str) -> Result<(), Error> {
        let e = self.entries.get_mut(id).ok_or(Error::UnknownTask)?;
        if !matches!(e.status, Status::Running | Status::AwaitingReview) {
            return Err(Error::InvalidTransition);
        }
        e.status = Status::Escalated;
        Ok(())
    }
    pub fn all_evidenced(&self) -> bool {
        self.entries.values().all(|e| e.status == Status::Evidenced)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    // Test double only; not a cryptographic verifier.
    struct FixtureVerifier(bool);
    impl ProofVerifier for FixtureVerifier {
        fn verify_capture(&self, _: &Capture) -> bool { self.0 }
        fn verify_review(&self, _: &Review) -> bool { self.0 }
    }
    fn key() -> RunKey { RunKey { project: "demo".into(), revision: "a".repeat(40),
        run_id: "run-1".into(), approved_plan: [1;32] } }
    fn task(id: &str, deps: &[&str]) -> Task {
        Task { id: id.into(), claim: format!("claim {id}"), gate_digest: [2;32],
            depends_on: deps.iter().map(|d| (*d).to_owned()).collect() }
    }
    fn engine() -> Engine<FixtureVerifier> {
        Engine::new(key(), vec![task("b", &["a"]), task("a", &[])], FixtureVerifier(true)).unwrap()
    }
    fn cap(t: &Ticket, id: &str, result: CaptureResult) -> Capture {
        Capture { ticket: t.clone(), artifact_id: id.into(), result }
    }
    fn rev(t: &Ticket, capture: &str, reviewer: &str, verdict: Verdict) -> Review {
        Review { ticket: t.clone(), capture_id: capture.into(), artifact_id: format!("review-{capture}"),
            reviewer: reviewer.into(), verdict }
    }
    #[test] fn rejects_empty() {
        assert!(matches!(Engine::new(key(), vec![], FixtureVerifier(true)), Err(Error::InvalidPlan)));
    }
    #[test] fn rejects_duplicate() {
        assert!(matches!(Engine::new(key(), vec![task("a",&[]),task("a",&[])], FixtureVerifier(true)), Err(Error::DuplicateTask)));
    }
    #[test] fn rejects_missing() {
        assert!(matches!(Engine::new(key(), vec![task("a",&["b"])], FixtureVerifier(true)), Err(Error::MissingDependency)));
    }
    #[test] fn rejects_disconnected_cycle() {
        assert!(matches!(Engine::new(key(), vec![task("a",&[]),task("b",&["c"]),task("c",&["b"])], FixtureVerifier(true)), Err(Error::Cycle)));
    }
    #[test] fn rejects_duplicate_edges() {
        assert!(matches!(Engine::new(key(), vec![task("a",&[]),task("b",&["a","a"])], FixtureVerifier(true)), Err(Error::InvalidPlan)));
    }
    #[test] fn green_capture_is_not_proof() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"c1",CaptureResult::Passed)).unwrap();
        assert_eq!(e.status("a"), Ok(Status::AwaitingReview));
        assert!(e.ready().is_empty()); assert!(!e.all_evidenced());
        assert_eq!(e.start("b","builder"), Err(Error::NotReady));
    }
    #[test] fn independent_review_unlocks_dependency() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"c1",CaptureResult::Passed)).unwrap();
        e.review(rev(&t,"c1","skeptic",Verdict::Evidenced)).unwrap();
        assert_eq!(e.ready(), vec!["b".to_owned()]);
        let t2 = e.start("b","builder").unwrap();
        e.capture(cap(&t2,"c2",CaptureResult::Passed)).unwrap();
        e.review(rev(&t2,"c2","skeptic",Verdict::Evidenced)).unwrap();
        assert!(e.all_evidenced());
    }
    #[test] fn rejects_self_review_and_wrong_capture() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"c1",CaptureResult::Passed)).unwrap();
        assert_eq!(e.review(rev(&t,"c1","builder",Verdict::Evidenced)),Err(Error::InvalidIdentity));
        assert_eq!(e.review(rev(&t,"c2","skeptic",Verdict::Evidenced)),Err(Error::BindingMismatch));
        assert_eq!(e.status("a"),Ok(Status::AwaitingReview));
    }
    #[test] fn rejects_cross_run_and_wrong_gate() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        let mut bad = t.clone(); bad.run.run_id = "other".into();
        assert_eq!(e.capture(cap(&bad,"c1",CaptureResult::Passed)),Err(Error::BindingMismatch));
        let mut bad = t; bad.gate_digest = [3;32];
        assert_eq!(e.capture(cap(&bad,"c1",CaptureResult::Passed)),Err(Error::BindingMismatch));
    }
    #[test] fn unverified_capture_is_fail_closed() {
        let mut e = Engine::new(key(),vec![task("a",&[])],FixtureVerifier(false)).unwrap();
        let t = e.start("a","builder").unwrap();
        assert_eq!(e.capture(cap(&t,"c1",CaptureResult::Passed)),Err(Error::Unverified));
        assert_eq!(e.status("a"),Ok(Status::Running));
    }
    #[test] fn stale_and_replayed_artifacts_rejected() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"c1",CaptureResult::Failed)).unwrap();
        e.retry("a").unwrap();
        let t2 = e.start("a","builder").unwrap();
        assert_eq!(e.capture(cap(&t,"c2",CaptureResult::Passed)),Err(Error::BindingMismatch));
        assert_eq!(e.capture(cap(&t2,"c1",CaptureResult::Passed)),Err(Error::ReplayedArtifact));
    }
    #[test] fn capture_error_quarantines_uncertain_effect() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"error",CaptureResult::Error)).unwrap();
        assert_eq!(e.status("a"),Ok(Status::Escalated));
        assert_eq!(e.retry("a"),Err(Error::InvalidTransition));
        assert!(e.ready().is_empty());
    }
    #[test] fn uncertain_execution_never_retries() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.interrupt("a").unwrap();
        assert_eq!(e.status("a"),Ok(Status::Escalated));
        assert_eq!(e.retry("a"),Err(Error::InvalidTransition));
        assert_eq!(e.capture(cap(&t,"late",CaptureResult::Passed)),Err(Error::InvalidTransition));
        assert!(e.ready().is_empty());
    }
    #[test] fn two_failures_escalate() {
        let mut e = engine();
        let t = e.start("a","builder").unwrap();
        e.capture(cap(&t,"c1",CaptureResult::Failed)).unwrap();
        e.retry("a").unwrap();
        let t2 = e.start("a","builder").unwrap();
        e.capture(cap(&t2,"c2",CaptureResult::Passed)).unwrap();
        e.review(rev(&t2,"c2","skeptic",Verdict::Insufficient)).unwrap();
        assert_eq!(e.status("a"),Ok(Status::Escalated));
        assert_eq!(e.retry("a"),Err(Error::RetryLimit)); assert!(e.ready().is_empty());
    }
}
