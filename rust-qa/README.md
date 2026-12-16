# WinCreator QA kernel — experimental, Standard tier

This is a deterministic Rust coordination library, not a new authority or execution engine. It has no network, shell, cryptography, external dependencies or automatic deployment.

## Scope
- Validates a bounded DAG; rejects duplicates, missing dependencies and cycles.
- Issues coordination tickets bound to project, commit, run, approved plan, claim, exact gate digest, attempt and builder.
- A capture that passed only advances to AwaitingReview. Only an independently verified EVIDENCED review unlocks dependencies.
- Rejects mismatched tickets, reused artifact identifiers and identical builder/reviewer identifiers.
- Two verified failed attempts escalate; a changed gate or commit needs a new approved plan.
- In-memory only. A trusted host must persist state and reject cross-restart replay. A distinct string is not proof of distinct identity.

## Integration boundaries
1. AevumPrime is the sole authority/ledger for its own deployment. Its signed bus and constitution are unchanged. This library sits OUTSIDE its trust boundary; do not call layers directly or add event types without the required ADR.
2. VEOR authorizes/executes effects when used standalone; never turn a coordination ticket into a permission. Require actual isolation for untrusted tests. A signature is not semantic proof.
3. WinCreator owns capture, challenge packet, independent review and ledger verification. A trusted host implements ProofVerifier against real verified artifacts, authenticates the plan digest and identities, checks provenance and rejects stale or replayed events. The fixture verifier exists only under cfg(test). There is deliberately no production verifier, adapter or CLI yet.
4. Win Browser Harness is an external test producer, not an authority. Use a disposable browser profile and an authorized preview/test target. Never enable autonomous sensitive effects as a test shortcut.

## Gate
Run:
    cargo test --manifest-path rust-qa/Cargo.toml --locked

Use WinCreator Standard proof capture (from repository root, trusted checkout):
    python3 skill/wincreator/scripts/quick_prove.py "Rust QA kernel passes its declared state-machine test suite" --tier standard --timeout 120 -- cargo test --manifest-path rust-qa/Cargo.toml --locked

This claim is deliberately narrow; it does not prove security or project integration. Retain the capture and challenge it independently before claiming EVIDENCED. A green build is not sufficient. No project execution or production change is included.

## Remaining work
Production host/ProofVerifier, persistent replay protection, trusted canonical plan hashing, signed-bus compatibility vectors, VEOR boundary, WinCreator semantic review binding, browser test adapter, seeded regressions and actual project validation. Until then this is an isolated prototype, not a production engine.
