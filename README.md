# Codex Review Check

Observe an existing Codex Cloud review and report it as a native Actions job
named `codex-cloud-review` on the exact PR head. The job passes only for explicit
acceptance. The adapter never requests a review, changes application code,
resolves discussions, or merges PRs.

A repository that lists `codex-cloud-review` as a required status check blocks
merging until the job passes. A repository that does not list it gets the same
native job as an informational check. The job runs the same rules and reports
pass or fail, but GitHub does not block merging on it.

## Install

After the first tested `v1` release is published, copy [examples/caller.yml](examples/caller.yml)
to `.github/workflows/codex-cloud-review.yml` in each caller repository.
The caller has two jobs. On `pull_request_target`, the `required-review` job runs
the composite action as the native `codex-cloud-review` job. On the other events,
the `review` job calls the reusable workflow, which reruns that native job after
Codex review and disposition events. The workflow's `required-job` input names the
native job and defaults to `codex-cloud-review`.
Install on its default branch for `issue_comment`, `workflow_dispatch`, and
`pull_request_target`. `pull_request_review` and inline
`pull_request_review_comment` events use the PR merge-ref workflow, which must
also contain the subscriptions. Review permissions
before enabling. An unmerged installation PR cannot replace the default caller.

The caller uses this public action and reusable workflow with its own
repository-scoped `GITHUB_TOKEN`. It grants `contents`, `issues`, and
`pull-requests` read and `checks: write`. The observer job also needs
`actions: write` to rerun the native job; the reusable workflow inherits its
caller's permissions. No PAT, OpenAI key, source checkout, or inherited secrets are
needed. Private callers do not publish their code into this repository.
`checks: write` is repository-wide capability; the implementation limits writes
to its `codex-review-evidence` and `codex-review-feedback-event` checks, but token
permissions cannot restrict a check name.
Organization Actions policy must allow this reusable workflow and its caller's
`pull_request_target` event. Public callers need an applicable event policy that
permits `pull_request_target`: GitHub's default public-repository policy begins
enforcement on November 2, 2026. Private/internal callers are exempt from that
default policy. Review [GitHub's event-policy guidance](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)
before installing; this adapter does not change security policies. The public
reusable-workflow source itself only uses `workflow_call`, not this PR event.

Compatible releases update the moving `v1` reference centrally. Callers need no
update PRs for those releases. Event subscriptions, permissions, or breaking
interface changes may still require caller changes. A full commit SHA can be
used instead when per-repository adoption control is preferred.

## Native Actions job

The native job supports same-repository PRs except Dependabot PRs. It rejects fork,
Dependabot, and missing-source-repository payloads before evaluating acceptance.
Their review-event tokens cannot invalidate a successful native job. A trusted
writable relay is required before the native job can support those PRs.

Use a dedicated review workflow with no jobs depending on the native gate through
`needs`. GitHub reruns the selected job and its dependent jobs, so downstream
build, publish, or deployment jobs must stay in separate workflows.

Strict up-to-date branch protection is optional when `codex-cloud-review` is
required. Acceptance binds to the reviewed PR head and target branch name
(`base.ref`), not to a moving `base.sha`, so routine commits landing on `main`
do not invalidate an already-reviewed PR or its verified dispositions.
Retargeting a PR to a different base branch (`base.ref` change) fails closed
unless the PR diff's canonical `git patch-id --verbatim` (plus binary blob SHAs)
matches the previously observed diff.

Across pure stack rebases or retargets (`H1 -> H2` with an identical canonical
`git patch-id --verbatim` and binary blob set, no new Codex findings or failures,
and all threads still resolved), verified acceptance (`clean_codex` or
`verified_dispositions`) and prior disposition floors carry forward from the
same PR's trusted `codex-review-evidence` check run. Any code edit, whitespace
change, conflict resolution, or truncated (>299 file) compare diff fails closed
and requires a fresh Codex review of the new head.

GitHub can retarget a child PR to the main branch before the author
replays the child patch. The required job fails on the intermediate diff.
When the diff changes, that job leaves the original accepted evidence
intact. A delayed event for the old head cannot approve the new head.
The replay must match the accepted patch and pass two live observations.
The checker never reconstructs missing patch, inventory, or approval digests.
A newer failed check or restarted source review blocks reuse. Saved feedback
thresholds still apply, including decisions edited or deleted during retargeting.

GitHub can also move an inline thread to the new commit. For a resolved
line thread, the checker substitutes the source SHA for the current
`commit_id` on the root and all replies in a temporary copy. The original
anchor, file, hunk, line and side must agree across the thread. Both the
full inventory and the decision records must then match the accepted
digests. A partial move or any other field change blocks reuse. The next
observation records the live hashes so a later replay can repeat this check.

Merge queues are unsupported. Do not configure this gate as a required merge-queue
check. Reviews bind to a PR head and base, and do not attest the synthetic
`merge_group` commit. Queue support needs a separate review contract.

The native job named `codex-cloud-review` runs in a trusted `pull_request_target`
caller. Its step uses `kouariga/codex-review-check@v1` or a reviewed commit SHA
as a composite action, with the repository permissions shown above. Do not
check out or execute PR code. The native job rejects `pull_request` because that
event lets the PR replace its own workflow definition.

The action binds the event head to the live PR, polls the existing acceptance
rules, and exits zero only for explicit acceptance. Unfinished reviews,
unresolved threads, stale identity, API errors, and timeouts do not succeed.
It persists retry state in `codex-review-evidence`, including migration from
observations saved by the retired report-only observer. The native job supplies
the check result. The reusable workflow re-evaluates this native job after
comment events. Callers must also subscribe to `pull_request_review` with `submitted`,
`edited`, and `dismissed` so review-body changes trigger re-evaluation. Reviews
use the same immutable Codex author ID as the snapshot evaluator.

Thread resolution changes do not trigger Actions. After resolving threads,
manually dispatch the caller workflow to re-evaluate the native job. Reopening
a resolved thread after a successful check does not automatically invalidate
that result. Automatic handling of this case is outside the supported contract;
do not treat a completed check as a continuous guarantee of thread state.
Retargeting a PR while an older `pull_request_target` run is queued is also
unsupported. That run is not bound to the event's original base. Cancel stale
runs and start a new run for the current target before relying on its result.

For each authenticated Codex update or authorized disposition, the observer
finds the latest native job for the current PR head and base. It verifies the
job's check, original `pull_request_target` event, PR identity, and caller
workflow path before requesting a job rerun. GitHub queues a new attempt in the
original Actions suite to re-evaluate the required job. The native
action then applies the existing acceptance rules to current review evidence.
If the latest native attempt started after this observer's server timestamp and
any saved feedback event, that attempt already covers the update. The observer
uses it without another rerun. Equal-second timestamps require another attempt.
After a competing rerun, the observer rechecks only when GitHub confirms the
owning run's attempt number advanced. Other API denials remain failures.
An active workflow is allowed to finish before the observer requests the job rerun. This
covers a job that was about to succeed using evidence from before the update.
Each observer run has its own concurrency group so later updates cannot
replace a pending feedback event. Before waiting for the native job, the observer
appends authorized disposition edits and deletions to `codex-review-feedback-event`.
The native evaluator reads these records for the current PR head and base and
keeps the highest decision ID for each finding. An active native job cannot
overwrite these records, and an older reply cannot become valid again when a
newer decision disappears. The observer never creates a `codex-cloud-review`
check.

Pin both paths to tested commits when using per-repository adoption. The trusted
default caller must be updated before its installation PR can exercise this native
job or the updated observer. Verify the
actual merge box after adoption, including a review restart on the same commit.
Invalidation waits for comment delivery, runner availability, and any active
native job to finish. The observer waits up to 30 minutes for a completed native
workflow and has a 35-minute job limit. This leaves time for the native job's
20-minute observation window and 25-minute job limit.
GitHub limits reruns to runs less than 30 days old and at most 50 attempts.
An unavailable job, denied rerun, or exhausted limit fails the observer visibly;
it cannot revoke an old result without a successful rerun request. A new PR
commit creates a new native run when an existing run cannot be rerun.

An ordinary required status check selects a check name and its GitHub App. It
does not bind that check to a specific trusted workflow. The rerun observer
verifies workflow provenance, but these changes do not configure a workflow-bound
branch ruleset. A PR author whose workflows execute can create another Actions
job with the same name, including a fork author allowed by workflow approval
policy. An author with a writable Actions token can also forge auxiliary checks
or saved state. Merge-box acceptance of those checks is unverified here.

## Evidence and limits

Every 30 seconds, for at most 20 minutes, the adapter reads the trusted Codex
summary and the complete finding inventory. The summary must have author ID
`199175422` and GitHub App ID `1144995`. It captures the full PR head SHA and base
identity at startup, checks both after collection and immediately before success,
and publishes only to the check created for that captured head.

Automatic clean acceptance uses one trusted `codex-review-state:v1` JSON marker.
For every required review, the same object must contain:

- `commit_sha` equal to the captured full 40-character PR head SHA.
- `status` equal to `"completed"`.
- `has_any_findings` equal to the boolean `false`.
- `has_unresolved_findings` equal to the boolean `false`.

Code Review is mandatory. The marker must contain exactly `code_review` and
`security_review`, each with these four fields. Security Review is optional only
when all four of its JSON fields are null. A populated Security Review must also satisfy the clean rule, even when
there is no display row. An all-null object never counts as a successful review.
Missing or null finding flags do not mean false.
Review scope comes only from the JSON objects. An all-null `security_review`
means no Security Review is reported; a populated object is mandatory for acceptance.
Markdown labels, table layout, display timestamps, receipts and reactions do not
supply review scope or a verdict.

The adapter trusts Codex's reported reviewed SHA. This is observed, undocumented
Codex output, not a verified stable public API contract. An unsupported version,
duplicate marker or JSON field, malformed value, contradictory flag, or ambiguous
trusted summary cannot pass. Missing or unavailable metadata retries until the
20-minute deadline and then fails. A result for another SHA or a running, queued,
or pending review waits. An explicit failed review fails the current attempt.
Findings block automatic clean acceptance and remain distinct from unavailable
results. Terminal non-success evidence checks use `failure`, never `neutral` or
`skipped`. The native required job exits nonzero unless acceptance succeeds.

A PR-level 👍 is informational for structured clean acceptance. Its absence, age,
identity, or timing does not authorize or veto a structured verdict. An old 👀
also cannot veto it. Markdown wording, table layout, display status, display
timestamps, and the summary's update time do not establish the structured verdict.
An observer that starts or restarts after completion can accept an existing result
for the captured head. This removes the reproduced false rejection where an older
running-summary read and a newer thumbs-up read advanced a freshness boundary past
that thumbs-up. The original incident's API responses were not retained, so that
precise historical interleaving is not established.

Two observations at least 30 seconds apart must agree on the canonical metadata,
head and base, and independent finding and review inventories. Cosmetic summary
edits and reaction changes do not reset that confirmation. Check output records
the expected SHA, comment ID, reported SHAs, statuses, finding flags, observation
time, and decision reason. Observation time is diagnostic for this path and does
not identify the reviewed commit. Malformed metadata reports a bounded diagnostic
without copying external comment bodies.

Independent finding protections still apply. Every thread page is read through
GraphQL and joined to REST comments by root comment ID. Unresolved Codex threads
block, including outdated threads and threads on older heads. Missing thread
mappings, partial reads, and incomplete pagination cannot supply acceptance.
Priority-badge issue findings have no reliable reviewed SHA and block conservatively.
Substantive unthreaded reviews also block. The adapter does not delete comments.

Resolving a thread alone is not approval. Structured metadata has no completion
time or review-run ID, so it cannot prove that another contradictory finding
predates the clean result. Resolved findings therefore require verified
dispositions when using this path, including resolved findings on the same head.
Markdown completion timestamps cannot erase those blockers. Bare free-text review
bodies are treated conservatively as findings, even when they use an old clean
review phrase; the checker never interprets that phrase as approval.

An observed same-head structured running or queued review invalidates an earlier
clean proof. A subsequent completed clean result can pass after two stable
observations without a new reaction. SHA identity cannot distinguish every rerun.
An unobserved overlapping rerun that returns to identical metadata is not
identifiable without an upstream review-run ID. Poll time and summary edit time
do not supply that identity. Event delivery and native job rerun limitations
above still apply.

There is no legacy approval fallback. Missing structured metadata or completed
results with null finding flags remain pending until the observation deadline,
even if a receipt says the review is clean or a thumbs-up is present. Historical
receipt wording is not parsed. Older Codex responses that provide only prose or
unknown results are intentionally unsupported.

Finding chronology still uses creation/update metadata from GitHub. Dispositions
must follow the latest summary update, every bot review update, and later
non-decision replies on their finding. Their text must be unedited, proven by
fresh GraphQL `lastEditedAt` and `editor` fields matching the selected REST comment.
Both edit fields must be explicitly null; missing or unavailable edit evidence
blocks acceptance. A later REST `updated_at` alone does not mean the reply was edited.
Bot review update times come from the complete GraphQL connection, joined by
review database ID. Display completion timestamps are never used for chronology.

### Finding the running review summary

Codex maintains a review-summary issue comment as reviews start and finish. A
rerun can update that existing comment instead of posting a new running message.
The rendered comment shows a status table; its raw Markdown contains the hidden
`<!-- codex-review-state:v1 ... -->` JSON marker. The observer reads that raw body
through GitHub's issue-comments API, including while the review is still running.
It does not wait for a final review receipt or request a review itself.

For an accessible repository, locate the trusted summary with:

```sh
gh api repos/OWNER/REPO/issues/PR/comments --paginate --jq '
  .[] | select(.user.id == 199175422 and .performed_via_github_app.id == 1144995)
  | select(.body | startswith("<!-- codex-pull-request-review-summary -->"))
  | {html_url, created_at, updated_at, body}'
```

The summary's created/edited events can trigger the caller's `issue_comment`
subscription; an active observer also polls it every 30 seconds. A running result
keeps acceptance pending. The existing 20-minute timeout is unchanged: if no valid
terminal result arrives, the attempt fails, and a later authorized observation can
re-evaluate the current JSON.

A separate proof kind, `verified_dispositions`, accepts accountable handling of
feedback. It does not mean Codex gave a clean review. An authorized decision
author replies directly to each inline finding and resolves
its thread. Use this exact first line and these fields, replacing the example
revisions with the current full 40-character SHAs.

```text
Codex review: fixed
Head: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Base: main@dddddddddddddddddddddddddddddddddddddddd
Reason: The transaction now checks the lease before saving.
Evidence: Commit URL and the test command or run URL showing the fix.
```

For an accepted decision not to change the code, use `Codex review: won't-fix`
and explain the reason and supporting evidence. `wont-fix` is also accepted.
`Reason` and `Evidence` may continue on subsequent lines. Field names are
case-sensitive, cannot repeat, and must be nonempty. The inline reply's parent
identifies the finding automatically. Do not add a `Finding` field inline.

A finding posted as a top-level issue comment or a substantive review body has
no inline thread to resolve. Post a top-level PR comment with the same fields
and one additional `Finding: issue:123` or `Finding: review:456` field, using
that finding's REST comment or review ID. Every finding needs its own decision.
Old aggregate JSON verification comments are not accepted.

Wait for the current Codex review to finish before posting decisions. Verify
all findings, including older resolved threads. Post a new unedited reply after
the latest review completion, summary update, and any change or non-decision follow-up
to that finding, including human context. Decisions must also follow every bot
review submission or update. Replies bind the reviewed `Head` (`Base` is optional
and advancing `main` SHAs on the same target branch do not invalidate them). A new
commit with a changed diff requires fresh review and replies; a pure patch-id-equivalent
stack rebase carries forward verified acceptance and dispositions automatically. Clicking Resolve
alone is insufficient. A running or failed review, or an unresolved thread, cannot pass.
Codex sets `has_unresolved_findings` only when a review completes, so resolving
threads afterwards leaves it `true`. Decision acceptance therefore uses the live
thread state instead of that flag. Clean acceptance still requires it to be `false`.

After replying and resolving the threads, explicitly dispatch the caller
workflow for the PR. GitHub has no supported review-thread-resolution Actions
trigger. The example caller subscribes to `pull_request_review_comment` and
`issue_comment` creation, edit, and deletion, plus pushes via
`pull_request_target`. Install the default-branch subscriptions and the PR merge-ref inline subscription
before relying on them. For a manual recheck, run:

```sh
gh workflow run codex-cloud-review.yml --repo owner/repo -f pr=123
```

The full inventory includes old and current inline findings, authoritative
resolution states and replies, priority-badge issue findings, and substantive
unthreaded reviews. Only the exact known Codex boilerplate wrapper is deduplicated
against its inline findings. Unknown or additional review text needs a decision.

For each finding, only the newest privileged recognized decision is eligible.
Malformed or edited newest decisions block older ones. The observer persists
per-finding reply ID boundaries, including across successful-check renewal.
Once an authorized edit or deletion event is saved, it preserves the previous
target as well as the new target, so that event cannot restore an older reply.
A current maintainer can invalidate an edited or deleted decision even if its
author no longer has write access. Creation still requires a privileged author;
acceptance always rechecks the decision author's authority.
A newer valid reply recovers it. Unauthorized senders cannot advance these boundaries.

If an observer fails before saving a deletion, a manual dispatch cannot rebuild
the missing payload. Rerun the original failed event with its retained payload,
or post a new decision reply and verify it with a manual dispatch. Do not treat
a resolved thread or a later green observer as proof that the deletion was saved.
Fork and Dependabot review and inline-comment events normally receive read-only tokens, so
they cannot persist these records or rerun the native job. Their inline event
handling is unsupported without a trusted writable route. See [GitHub event
permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request_review_comment).

For accounts of type `User`, the checker verifies repository permissions. The collaborator permission
endpoint must currently grant write, maintain, or admin and return the same
immutable user ID. Author associations cannot authorize a decision. Permission
lookups are shared across the same author's comments within one snapshot and
rechecked in each new snapshot. A noncollaborator's 404 is ignored; other errors
cannot authorize. This checks authority and evidence bindings, not whether the
semantic judgment is correct or a human personally inspected the code. An agent
can publish a delegated audit under an authorized account.

### Optional Devin decisions

By default only authorized users can record decisions. To delegate this
authority to Devin, set `allow-devin-dispositions: true` under `with` on
both the reusable observer workflow call and the required action step.
Keep both settings in sync so the observer and required check agree.
Enable this only if you trust the integration to assess and document
feedback on behalf of your maintainers.

With this option enabled, the checker also accepts decisions from GitHub
account `devin-ai-integration[bot]` with type `Bot` and numeric ID `158243242`.
Devin can invalidate only its own decisions. It must supply the same evidence
as a human author. It cannot provide the Codex review or clean approval.

### Proof and confirmation

Canonical fingerprints include substantive comment and review fields, immutable
user and app IDs, and thread resolution. Viewer-dependent author associations,
profile URLs, avatars, and reaction counters are excluded. The same content has
the same fingerprints under a user token and the workflow token. Two identical
observations at least 30 seconds apart are required. Changes to review evidence
reset confirmation; an observed new review cycle requires newer decisions.

Successful titles distinguish `Clean Codex approval confirmed on current head`
from `Feedback handling verified by maintainer attestation` and
`Verified feedback handling includes Devin dispositions`. Both feedback
summaries explicitly distinguish handling from clean approval. Check output records the proof kind, each finding's
reply ID, author ID and digest, plus a combined proof digest. Switching proof
kinds restarts confirmation. Clean Codex approval takes precedence when both
paths qualify. The workflow is event-driven, not a continuous monitor; changes
are detected on its next invocation.

An observer starting after completion can use an existing explicit structured
verdict for the captured head. No receipt-start or reaction baseline is recovered.
An observed structured running, queued, pending or failed state invalidates prior
approval and advances the disposition freshness floor once per semantic lifecycle
change. Repeated identical active polls and cosmetic summary edits do not advance
that floor. Existing persisted observations retain their head/base binding and
disposition floors, but old receipt proofs cannot establish acceptance.

Security Review alone cannot approve the check. Ordinary issue comments do not
start the observer. All inline comment events trigger
revalidation because a new reply can invalidate a prior decision. Receipt creation, edits,
and deletions require an authorized sender as described above. The checker
verifies the sender before any check write. Marker removal uses the previous
comment body supplied with an edit event. A restart resumes an incomplete run. A new authorized invocation creates a new
run when renewing a completed lifecycle, retaining head/base and disposition
floors while clearing candidate confirmation. Completed runs remain history; only
the latest owned run supplies resumable state. Multiple active runs block as ambiguous.
Failed or expired attempts get a renewed deadline. Each attempt is
still bounded to 20 minutes and recovery requires two stable observations.
Observers retain separate event runs and read the latest live head.
Same-head review restarts invalidate previous success when running evidence is
observed. A head or base change during evidence collection is rejected. The caller
subscribes to `edited` to observe retargeting. Base-branch pushes alone may not
produce a caller event, so base advancement is detected on the next observation;
this adapter cannot attest an unobserved base update. A change after
the last API read can briefly race check publication; the check is still bound
to the captured SHA and subsequent events re-evaluate evidence.

This is a practical lifecycle observation, not a cryptographic review attestation.
Webhook delay remains a limitation. Only review scopes populated in the JSON are
observed; an all-null optional Security object does not prove a security review ran.
Unsupported structured metadata fails closed.
Check creation uses the GitHub Actions App, not a dedicated adapter App; other
trusted writable workflows share that identity. Do not execute untrusted PR code
with this write token. Validate live behavior and repository policies before
listing `codex-cloud-review` as a required status check.

Authenticated conditional GETs reuse unchanged responses (304) without consuming
GitHub's primary REST quota; identical check outputs are not repeatedly written.
A denied/rate-limited API response (403/429) stops the job without retrying.
After the API recovers, a later authorized event can resume observation. The
last published check may remain unchanged when GitHub refuses writes; inspect
the failed observer job rather than treating old check evidence as a new pass.

## Development

`tools/codex_review_gate.py` is the canonical implementation. The generator embeds
it once in the central reusable workflow, avoiding checkout of caller code and
version mismatches between the workflow and adapter. Do not edit generated code.

```sh
python3 tools/render_codex_review_gate.py .github/workflows/review.yml
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

Tests cover freshness, head changes, failed/unavailable evidence, restart,
repository isolation, same-head reruns, and the exact generated workflow.
CI runs tests with read-only permissions. No live check write is part of unit tests.

## Release and rollback

1. Open an implementation PR; run tests and obtain required review on its exact head.
2. Merge only after those requirements pass. Record the tested commit SHA.
3. Validate an explicitly authorized caller that does not yet require
   `codex-cloud-review` against that SHA; inspect
   pending, two-observation success, and head binding. Do not request paid reviews
   or push empty application commits merely to exercise the adapter.
4. Create an immutable version tag such as `v1.0.0` at the validated commit, then
   create or move `v1` to the same commit. Only maintainers release this pointer;
   merging main does not automatically publish a stable release.
5. Record old/new SHAs. To roll back, move `v1` to the prior tested release.
   Future runs resolve the restored version; already-running jobs do not change.
   Re-running only failed/specific jobs can retain the original workflow SHA,
   so start a fresh authorized observation when validating rollback.

Moving `v1` trades per-repository update work for simultaneous central rollout.
Keep the write-capable workflow small and review release changes carefully.
There is no release daemon, App backend, or new credential to operate.

See GitHub's [reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows)
and [caller permissions/context](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations).

This observer validates during authorized workflow invocations. It is not a
continuous monitor after a run ends. Receipt marker events invalidate stored
proof when delivered, and later invocations revalidate live evidence. The shared
`v1` release is unchanged until its owner explicitly adopts a reviewed release.
