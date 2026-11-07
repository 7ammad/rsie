## Operating the daily Codex worker

The Windows daily task invokes `daily_review.py` with a sibling private
`review-config.json` containing the absolute Codex executable (`codex`), chat
index (`index`) and worker directory (`state`). The worker reserves one model
call per UTC day before submitting up to three eligible exchanges. Feedback,
sampled excerpts, proposals and receipts stay in the private state directory.

The separate trusted inbox is `~/.rsie/instruction-fixes/independently-reviewed`.
Only an independent evaluator should place a JSON file there. Treat write access
as authority to edit Codex standing instructions. Never connect the model
proposal output to this directory. The evaluator checks the original incident,
identical task and fixtures, exact instruction assignment, and a behavioral
outcome independent of model claims. The receipt names the source, proposer,
reviewer, instruction and versioned id, with one entry per fresh session under
`runs` (arm, session, passed, trace, sha256). The installer rechecks the trace
digests, distinct completed sessions and comparison threshold. Two failing
controls and equally many passing treatments (minimum two) are required. A
fixed ID is immutable. A changed instruction needs a new evaluation and ID.

To restore the exact previous file, run the installed `instruction_fix.py
--rollback ID` with the worker Python. The installer retains both versions in
the private SQLite database and respects rollbacks on subsequent sweeps. If
other edits intervened, automatic rollback stops to preserve them. The task
records outcomes and review failures in the private state's `last-attempt.json`.

The daily task now designs and judges new tests automatically. On alternating UTC dates it spends
the same single call on the next trial stage. Discovery uses the other dates, and also runs on
trial dates with an empty queue. A private progress file records the source, shuffled assignment,
frozen design, independent answer key, actual per-chat artifacts and traces. The grader accepts
only an improvement in both matched pairs. A failed comparison installs nothing. A retry can
consume the next trial day. Each case gets at most three operational failures before it is marked
for investigation.

The first test form produces a structured decision record. The second gives the model four
temporary files and executes the model's selected copy operation. A separate judge must establish
that the outcome represents the original incident and fix the expected state before trials begin.
The file grader reads the resulting files including the unrelated delivery. Cases these mechanisms
cannot faithfully represent are recorded as unsuitable. Candidate prose is never installed:
eligible trials select a versioned instruction from the worker's catalog. Daily trial stages
normally run over several days to stay within the single-call limit.

Contextual feedback review reads attributable ordinary Codex owner replies with their preceding
assistant answers. It skips excluded or unverifiable data and stores source pointers and candidate
classifications in the private review database. A candidate can prioritize a full behavior review.
The classifier can flag a new request as a correction, so an owner intervention needs independent
source verification before it enters the confirmed ledger. Feedback review alternates recent and
oldest eligible exchanges across successful batches. Up to three interactive sessions and 23,000
serialized input bytes share a call. A feedback review receives one in four UTC dates, plus unused
trial dates. The other discovery dates and the single daily reservation are preserved.
