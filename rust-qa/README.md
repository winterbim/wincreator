# WinCreator QA kernel — experimental v0.2 (Standard)

A deterministic Rust coordinator, native WinCreator proof adapter, and
transactional SQLite projection for a trusted host. No new authorization
boundary. No automatic deployment or production keys.

## Lifecycle

    approved plan -> reserve unique claim -> native capture -> AwaitingReview
                  -> blind independent review -> Evidenced / Failed
                  -> at most one retry -> Escalated
    uncertain execution -> Escalated (never silently replay)

- Rust validates a bounded DAG and all transitions. A successful command alone
  never unlocks a dependent task. The internal qa-replay binary is a projection
  of trusted host history, not an authority or a cryptographic verifier.
- SQLite transactions persist reservations, capture/review digests and state.
  Digests are unique across runs in one protected database. Crash recovery
  restores the projection; the database is not a signed ledger and is not
  rollback-resistant against an attacker who controls the host.
- Native WinCreator verifies exact project/revision, claim nonce, command,
  identities, full retained logs, ledger linkage and blind challenge packet.
  Trusted pins must originate outside the agent. A distinct string does not
  authenticate a distinct human.
- A VEOR receipt adapter uses the native verifier and pins public key, policy,
  arguments and result. The current gateway's sandbox:null is refused by the
  default isolation check. It is not a successful semantic proof.
- External governance stays outside this module; one-shot authorization and
  signed ledger remain the responsibility of the existing authority. No
  production adapter is allowed to bypass that boundary.

## Build and tests

    cargo test --manifest-path rust-qa/Cargo.toml --locked
    cargo build --manifest-path rust-qa/Cargo.toml --locked --bin qa-replay
    QA_REPLAY_BINARY="$PWD/rust-qa/target/debug/qa-replay" \
      python3 -B -m unittest discover -s rust-qa/bridge -p 'test_*.py' -v

CI captures these gates via WinCreator Standard and exercises live VEOR
receipts at a pinned revision. Reviewers in integration tests are fixtures.
The actual capture status is PENDING until separate review.

## Trusted operator CLI

Store the binary, database and evidence in a directory inaccessible to agents.
Use `python3 -B rust-qa/bridge/qa.py --help` for the register, status, ready,
reserve, capture, review and interrupt commands. Example status (the values
come from the authenticated host, not from an untrusted artifact):

    python3 -B rust-qa/bridge/qa.py --db /trusted/qa.sqlite \
      --binary /trusted/qa-replay status --run RUN --pin APPROVED_PLAN_SHA256

Reserve before running a gate. The returned claim_id must be used for native
WinCreator capture. Register the native capture before asking the independent
Skeptic to review the retained challenge packet. Ingest a review only with
separately authenticated capture/review pins. The CLI itself executes no gate.

## Trusted CI pilot

`bridge/ci_capture.py` runs only a fixed test profile on an explicitly pinned
clean repository in disposable trusted CI. It verifies the Git state before
and after execution and records a real capture in the Rust/SQLite lifecycle.
Artifacts include plan, reservation, database, ledger, capture, full logs,
challenge packet and summary. The CI pilot is not human authorization or OS
isolation. Do not run it on untrusted PRs or a host containing secrets.
Successful pilot state is AwaitingReview, never an invented EVIDENCED.

For review on another trusted host, retain the whole artifact; use the
original capture registration (do not re-register it at a different path).
WinCreator review binds the original capture digest and writes the new review
link. Authenticate the downloaded archive and reviewer through the external
authority before importing the verdict.

## Remaining production work

Live authorized execution and exact application-specific result binding to
the signed authority, isolated execution of untrusted project code, verified
identity/keys and rollback-resistant storage, independent semantic review,
and live multi-agent/model dispatch. Until these are proven, this is a
trusted CI QA pilot and a read-only coordination library, not a production
autonomous correction engine.
