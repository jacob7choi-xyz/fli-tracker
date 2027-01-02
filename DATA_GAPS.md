# Data Collection Gaps and Provenance

This document explains known gaps in the price-snapshot archive. The
authoritative evidence is the archive shards and the immutable `runs/`
manifests. `coverage.csv` is a deterministic rollup derived from them, and it
is the file training code should consult rather than this prose, which is a
narrative snapshot. The rollup regenerates after every sweep and can be
rebuilt from the evidence at any time.

The rollup is derived from two kinds of input, and both are load-bearing.
The observations are the shards and manifests. The policy is the expected
schedule, the declared maintenance windows, and the classification rules,
all of which live in the generator. A slot reads `maintenance` rather than
`missing` because an operator declared a window, not because a shard said
so, so reproducing a historical rollup needs the generator version too.

**Standing invariant: the expected schedule is single-epoch.** The generator
applies today's cron schedule across all of history, which is correct only
while the crons' hour fields have never changed (true as of 2026-12-09).
On 2026-12-09 the cron minutes moved off :00 (domestic :07, longhaul :11,
coastal :13). Slotting floors to the hour, so the slot grid is unchanged,
but the lateness a run can have before it is counted in the next slot
shrank from 6h to 5h53m, 5h49m, and 5h47m respectively. Changing a cron's
hours and updating the generator to match would keep every test green while
retroactively reinterpreting older slots under the newer schedule. Before
the first schedule change, make the expected schedule versioned by epoch and
resolve each slot against the schedule live at that time. The existing
cron-versus-offsets test does not cover this; it compares two present-day
representations only.

Regenerate at any time from a checkout of the `data` branch:

    ARCHIVE_DIR=data/archive RUNS_DIR=data/runs COVERAGE_OUT=coverage.csv \
        uv run python scripts/generate_coverage.py

## Failure-domain hierarchy

Every design decision in the collection pipeline follows this hierarchy.
Failure propagates upward in visibility, never in destructive authority: a
lower tier failing may turn a workflow red, but may never block or destroy
a higher tier.

- **Tier A - archive shards** (`archive/date=.../group=.../run=...csv.gz`):
  the authoritative ML dataset. Immutable, append-only, published before
  any other persistence.
- **Tier B - tracker.db**: important operational state. Routes, alerts,
  and notification-suppression history exist only here; loss does not
  erase observations but requires operational restoration and alters
  alerting behavior until restored.
- **Tier C - notifications**: side effects. Configured at runtime via the
  NOTIFY_URL environment variable; failure is surfaced, never allowed to
  gate Tier A or B.

### Tier B publishes in one commit, deliberately

`tracker.db` and `coverage.csv` are published by a single commit and a single
push (`scripts/publish_tier_b.py`) after the archive is durable. A push failure
therefore withholds both together. That coupling is a choice, not an oversight,
and the reasoning should survive the next person who wants to split them.

Both artifacts live on one linear git ref, so two sequential publishers share
mutable local branch state even where the workflow draws them as independent
siblings. A publisher whose push fails leaves an unpushed commit that the next
publisher parents on, which produces two defects: the second push publishes the
first one's supposedly failed commit, and the first one's commit becomes the
base SHA that the identity check compares against, so an unmoved remote gets
misclassified as a violated writer contract. Both were reproduced against real
repositories before this design was chosen.

Publishing once means there is exactly one post-archive mutation and the
expected parent is the verified archive tip by construction. What is given up
is real: two correct independent publishers could land one artifact and fail
the other. That is acceptable because both are reconstructible, since
`tracker.db` is rewritten by the next sweep and `coverage.csv` regenerates from
the archive, while the shard and its manifest are already remotely durable.

The property that is NOT given up: a preparation failure in one artifact never
withholds the other. A failed rollup still lets the DB publish, and a DB over
the size gate still lets the rollup publish. Publication of everything valid
happens first; the non-zero exit that turns the run red happens last.

## Accepted residual risks

Explicitly accepted, none labeled impossible. Each names its mechanism and
bound; none may be silently "fixed" into a stronger claim than the
mechanism provides.

- **Runner loss before publication**: if the CI runner dies before the
  archive push, that sweep's observations are lost. Bounded to one sweep;
  identical to the pre-incident exposure. Closing it requires incremental
  external checkpointing during collection (deliberate non-goal).
- **Delivery/dedup race**: notification submission succeeds, runner dies
  before the dedup row commits; the next sweep may resend the same fare.
  Accepted under the governing bias: false duplicate over false
  suppression.
- **Downstream email bounce**: the SMTP transaction is accepted, the
  suppression row is written, and the message later bounces. The
  application never learns; that exact fare event stays suppressed.
  Accepted as low-risk and unobserved by design; closing it would require
  bounce processing (webhook or mailbox monitoring), disproportionate for
  this system.
- **Concurrency queue saturation**: the shared writer group can queue up
  to the platform cap of 100 pending runs; work beyond the cap may be
  rejected. The 20-minute job timeouts bound individual executing sweeps
  but do NOT bound platform queue delay: saturation requires sustained
  inability to drain the queue relative to the sweep arrival rate
  (derived: at the current 12 scheduled runs/day, filling the cap implies
  roughly 8 days of zero drainage) and remains an accepted
  platform-availability residual.
- **Operator collision fails a sweep closed**: the data branch has one
  serialized automated writer (the shared concurrency group); the push
  loops classify failed pushes by SHA identity and treat a remote tip
  differing from both the run's starting tip and its local commit as a
  violated writer contract - red run, no automated reconciliation, that
  sweep's observations lost (bounded to one sweep, visible). A manual
  push during a live sweep window triggers this by design; re-dispatch
  the sweep after investigating.
- **Platform pre-execution loss.** A scheduled run can produce no data before
  any of this repository's code executes, in two distinct ways observed on
  2026-08-06. In the first, the run was created but no hosted runner was ever
  acquired, so it was cancelled after 15 minutes with zero steps recorded; the
  in-job failure email cannot fire in that state because no step runs, leaving
  a red run as the only signal. In the second, no workflow run was created at
  all for the expected slot, which leaves no red run, no notification, and no
  manifest. GitHub documents that scheduled events may be delayed or dropped
  under high Actions load, which is a plausible explanation, but repository
  evidence cannot prove the cause for a specific slot. Both reduce to the same
  repository-visible fact, an expected observation that never arrived, and both
  are detectable only by comparing the expected-slot grid against observed
  attempts. Accepted platform-availability residual; the coverage rollup is the
  detector, and it detects retrospectively rather than in real time. Because
  the grid spans each group's first to last observed slot, a hole only becomes
  visible once a later slot for that group arrives and establishes the
  surrounding schedule. Detection latency is therefore at least one group
  interval, six hours, and longer if consecutive slots are lost. This is a
  provenance record that happens to expose gaps, not an uptime monitor.
- **Parse failure counts as a failed search**: a search response that returns
  but fails parsing is logged and the sweep carries on with the next search.
  Already-collected routes stay persisted, the attempt publishes as partial,
  and the run goes red.

## The 2026-06/07 collection outage

Root cause: `notification_log.message` stored the full digest email HTML
(~42 KB average) once per triggered alert per sweep, was never pruned, and
grew to 100.6 MB of a 104.7 MB tracker.db. GitHub rejects files over
100 MiB, and the shard and DB were committed together on an ephemeral
runner, so each rejected push destroyed that sweep's shard as well. The
failure was intermittent from 2026-06-02 (whenever VACUUM happened to
squeeze the file under the limit, the push succeeded) and total from
2026-07-17 04:09 UTC. Remediated 2026-07-23; the fixes are the archive-
first push, the constant-marker notification log, notification-log
pruning, DB size gates, and runtime-only credentials.

## Empty searches recorded as complete, 2026-07-24 to 2027-01-02

Until 2027-01-02 a search that Google answered with an error status and no
fares was counted as completed. A sweep could therefore be recorded as
`complete` while collecting few or no prices. Error replies have counted as
failed searches since then.

Searches with no archived rows, in scheduled sweeps recorded as `complete`:

| Period (sweep start, UTC) | Searches | Without rows |
|---|---|---|
| 2026-07-24 to 2026-10-11 | 36,864 | 5.5% |
| 2026-10-12 to 2026-10-18 | 3,114 | 20.4% |
| 2026-10-19 to 2026-10-31 | 5,811 | 2.1% |
| 2026-11-01 to 2026-11-15 | 4,599 | 11.1% |
| 2026-11-16 to 2026-11-30 | 3,654 | 31.7% |
| 2026-12-01 to 2026-12-30 | 7,605 | 68.4% |

Replies were not stored, so an error cannot be told apart from a route that
really had no fares. One reply captured on 2027-01-02 was an error. That
errors explain the earlier gaps is an inference.

For any sweep before 2027-01-02, do not rely on `complete` or
`completed_units` alone. Compare the number of distinct route and trip-length
pairs in the shard with the manifest's `expected_units`. The rows that were archived are not affected,
and the manifests are left as written.

## Coverage by period (from coverage.csv, 2026-07-23)

A slot is one scheduled sweep: 4 per day per group (domestic, coastal,
longhaul), 12 per day total once all groups were live.

| Period | Slots observed | Slots missing | Notes |
|---|---|---|---|
| 2026-04-12 to 2026-05-07 | 78 day-level rows | 0 | Backfill import, day granularity, status `backfill` |
| 2026-05 (live sweeps) | 282 | 6 | 97.9% coverage |
| 2026-06 | 181 | 179 | 50.3% coverage; intermittent push failures |
| 2026-07-01 to 2026-07-17 | 38 | 120 (whole month) | 24.1% coverage; total failure after 07-17 04:09 UTC |
| 2026-07-17 to 2026-07-23 | 0 | (in July count) | Workflows disabled 07-23 for remediation |

Since restoration on 2026-07-24T13:05Z: 206 slots collected, 2 missing. Both
fell on 2026-08-06 and both were platform pre-execution losses rather than code
failures. The coastal 14:00Z run was created but never acquired a runner. No run
was created at all for the domestic 18:00Z slot. Slots before 13:05Z on 07-24
are labeled `maintenance` rather than `missing` because collection was
deliberately disabled during remediation.

The missing slots are permanently unrecoverable: the data existed only on
destroyed CI runners.

## Interpreting provenance status

- `complete`: a `runs/` record exists and every intended collection unit
  returned (a search returning zero fares is a completed observation; a
  network/API/parser failure is not). Before 2027-01-02 an error reply with no
  fares also counted as returned; see "Empty searches recorded as complete".
- `partial`: a record exists but some units did not complete, or the sweep
  died before writing its explicit result. Since January 2027 such a sweep
  also fails its run, which triggers the best-effort alert email. The shard's rows are valid
  observations; the slot is just not a full sweep.
- `pre-manifest`: shard predates per-attempt provenance (before
  2026-07-23). Completeness is unknown and deliberately not guessed;
  historically some "successful" sweeps silently collected fewer units
  than intended, because the scanner swallows per-search failures.
- `missing`: no evidence for a slot inside the group's live range, and the
  slot is not inside a declared maintenance window. Covers both a failed run
  and a run that was never created; the rollup records the absence and does
  not guess the cause.
- `maintenance`: collection was deliberately disabled for this slot, so the
  absence is planned. Kept distinct from `missing` so a reader of the rollup
  alone can tell an intentional pause from an unexplained loss.
- `backfill`: day-granularity import rows from before live sweeps.

Multiple attempts for one slot (re-runs, manual dispatches) remain
separately visible in `runs/` and are extra observations, not corruption.
