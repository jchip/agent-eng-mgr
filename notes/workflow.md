# A threaded workflow engine for AEM

**Proposal for review.** The [current scheduler](event-queue.md) already delegates some work. This design extends that boundary to event handling, task generation, assignment, verification, retries and delivery.

**Keep the clock independent of the work.** If a monitor stalls for an hour, a timer can still fire, two members can claim unrelated tasks, and a reviewer can return work for repair. Each committed change must survive a restart. A late answer must never settle a newer attempt.

Today the [event queue](../eng/engine/event_queue.py) checks worker completions only while the next deadline is in the future. Repeatedly arming an overdue probe can starve a completed send indefinitely. The [loop](../eng/engine/loop_runtime.py) also runs delivery callbacks and timed work itself. [Job reconciliation](../eng/engine/job_runner.py) reads files during a write transaction. Moving more probes to threads alone leaves all three bottlenecks in place.

## What runs where

A **worker thread** handles one bounded step. A **member** owns an assignment across steps, possibly for hours. A **hosted job** runs a command in an owned process. Neither a member thinking nor a command running occupies a worker thread.

```text
     monotonic deadlines       completion signals       capacity returned
                \                     |                       /
                 +---------- scheduler thread --------------+
                                     |
                      bounded, nonblocking dispatch
                  /                  |                   \
         planning workers      probe workers       effect workers
         events, matching      hooks, logs,        adapter sends,
         and verification      job evidence        launches, checks
                  \                  |                   /
                   immutable decisions and observations
                                     |
                              commit worker
                                     |
           SQLite    inbox  |  tasks and attempts  |  outbox
                                     |
                        signal changed keys and deadlines
```

Use standard library OS threads. The scheduler's only wait is on a `threading.Condition` until the next deadline or signal. It never opens SQLite, reads a file, calls an adapter, joins a round, waits for a future or runs a handler inline. Workers publish data, never callbacks for the scheduler to execute.

| Execution group | Responsibility | Isolation |
|---|---|---|
| Planning | Read a short snapshot, close it, run a handler, propose a change | At least two workers. Give due work, ordinary events, matching and verification separate turns. |
| Probes | Refresh the deadline plan, observe sessions, scan logs, read job evidence | Give deadline refresh its own slot. Limit concurrency per adapter and log source. |
| Effects | Deliver authorized actions, start hosted commands, run configured checks | Separate delivery capacity from checks. Serialize conflicting member, terminal and task targets. |
| Commit | Validate and commit one small change set, then signal the scheduler | One engine writer thread. Give settlements and deadlines turns even under heavy intake. |

### Scheduling and backpressure

- A `heapq` of `(monotonic_due, sequence, key, generation)` orders deadlines. A map holds the current generation per key. Skip obsolete entries and rebuild when stale entries outnumber live ones.
- A `deque` per work class holds ready keys. An in-flight map tracks the operation ID and reserved capacity. A second observation request for a busy key sets a refresh flag. Distinct reports and verdicts have distinct keys.
- Use bounded `queue.Queue` instances and nonblocking admission. Reserve space for the outcome through the commit worker **before** dispatch. Keep separate capacity for due work. Saturated groups leave durable work pending and resume on capacity return. No worker waits for another job from its pool.
- A send yields after probing. Before arming it, reserve a receipt slot and lock its target against conflicting effects. Transfer the slot with the outcome through any database retries. Release capacity only after durable settlement or recorded uncertainty. Keep an uncertain target blocked against unsafe replay. The scheduler never has to wait for space to forward a receipt.
- Set timeouts on external operations and cap work per target. A thread stuck in an uninterruptible read still counts against its limit. Track and alert on its age. A late completion must match its operation ID and generation before it can update anything.

Each scheduler turn admits a bounded batch of due keys, drains a bounded batch of completions even if more timers are due, then serves ready queues in round-robin order. Check the clock between batches. With one due key and one finished worker, **both get service in the same turn** when capacity permits. A blocked key sleeps until a capacity signal or retry deadline.

Persist wall-clock deadlines, derive monotonic waits, and refresh after clock changes, restart and external writes. Keep the existing change probe as a fallback. Key each firing by request, schedule revision and due time. Retain the [trigger's missed-interval policy](../eng/domain/timed.py) when advancing after downtime.

Each worker uses its own connection where needed. The writer uses short [transactions](../eng/store/db.py) with a bounded lock attempt. On contention, yield and retry later. CLI processes share the same validation and transaction code and can still operate with the engine stopped. SQLite serializes writes across them. A locked database can delay a durable transition. Show that lag separately from scheduler lateness. Never send or launch before the required commit.

## The objects and their contracts

Use frozen values for inputs and outputs, explicit state transitions for behavior and composition for policy. Keep the [existing package boundaries](../tests/test_arch.py).

| Owner | Contract |
|---|---|
| `domain.Task`, `Attempt`, `Review` | Enforce transitions such as claim, submit, supersede and record verdict. Take time and identities as inputs. |
| `rules.AssignmentPolicy` | Rank eligible candidates using [existing matching](../eng/engine/ready_assignment.py), priority, ordering, quota, availability, skills and machine limits. Explain exclusions. |
| `rules.VerificationPolicy`, `RetryPolicy` | Choose required checks, eligible verifiers, retry scope, budget and next eligible time. |
| `engine.Workflow` | A process manager for one flow. Map a typed input and snapshot to a decision. Remember long waits in durable records. |
| `engine.Scheduler`, `WorkerPool` | Dispatch by work type, track outstanding keys and route outcomes. Know nothing about verdicts or terminals. |
| `store.UnitOfWork` | Apply a guarded decision atomically through repositories. Keep SQL, indexes and migrations here. |
| Adapter and job runner | Perform a specific authorized effect and return evidence tagged with its attempt and target generation. Only adapters understand terminals. |
| Views | Read the board, reasons, deadlines and history. Rendering cannot trigger a transition. |

The core interface can stay small. Each handler receives only the relevant slice of state.

```python
@dataclass(frozen=True)
class Decision:
    expected: tuple[Version, ...]
    changes: tuple[Transition, ...]
    events: tuple[Event, ...]
    effects: tuple[Effect, ...]

class Handler(Protocol):
    def decide(self, item: Input, state: Snapshot, now: float) -> Decision: ...
```

An explicit registry selects a handler by input type. A command requests a change, such as `SubmitResult`. An event records a fact, such as `ResultSubmitted`. An effect requests external I/O. Keep the result of a check separate from the decision about what to do with it. AEM routes the declared policy and reported verdict. It never judges a failure, grants approval or turns an event body into typed text.

## Durable data and queues

SQLite holds current state. Memory holds replaceable scheduling hints. Restart reads pending records directly. The engine inbox is separate from team chat and member messages.

| Record | Identity and minimum state |
|---|---|
| Inbox | Unique `(producer, input_id)`, type and schema version, payload or immutable reference, fingerprint, cause, workflow ID, due time, status, attempts, stored receipt. Index pending rows by due time and ID. |
| Task board | Existing task and dependency links plus revision, unique origin key for generated tasks, verification policy and current result. Query eligible tasks in board order. |
| Offer | Existing assignment choice, bound to task revision, member, slot and expiry. One current offer per task and member slot. |
| Attempt | Unique ID, task, member, main or side slot, role, start, end and outcome. Unique active attempt per task and per occupied member slot. |
| Result | Settling report ID, attempt, acceptance criteria revision and immutable evidence. A digest plus a retained artifact or revision pins what the verifier saw. |
| Review | Required check, round, reviewer attempt, source result IDs, verdict and evidence. Use the existing linked look task for independent review. One verdict per check generation. |
| Wait and run | Wait ID, owning attempt, reason, deadline, compaction preference and run token where applicable. Keep [timed requests and job runs](../eng/store/timed.py) as the source of job state. |
| Outbox | Extend keyed notices and send claims with logical effect ID, target generation, delivery attempt ID, state, next try and receipt. Keep message content in its existing store. |

These are logical records. Reuse a durable source as its own queue when it already identifies pending work. A task becomes runnable through the board query. A job exit uses its unique run token. Neither needs a duplicate queue entry. The outbox uses `(transition_id, action, target)` for logical identity. Each physical try has a separate ID.

| Queue | State changes | Recovery |
|---|---|---|
| Inbox | `pending → handled`, `superseded` or `parked` | Planning is pure. Uncommitted inputs stay pending with their due time. |
| Board | `ready → offered → claimed` | Expire stale offers. Resume active assignments by attempt ID. |
| Outbox | `pending → armed → delivered`, `refused` or `uncertain` | Revalidate pending work. Reconcile an armed attempt before allowing any further effect on that target. |

Enforce uniqueness in SQLite, including partial unique indexes on open attempts. An in-memory reservation only prevents wasted work in one process.

### From input to committed work

1. Persist external input before acknowledging it. A repeated key with the same fingerprint returns its existing status or receipt. Conflicting reuse needs investigation. For a ticket edit, identify the input by ticket **and revision** and the task by rule **and ticket**. Update the existing task or flag a changed scope on active work. Ignore older revisions.
2. A planning worker reads one pending item and its relevant versions. A rule can create a task, schedule a new event, request an effect or finish without further work. Run independent keys concurrently. Order dependent changes by version and explicit prerequisites.
3. In one transaction check that the input is pending, compare expected versions, check shared constraints, apply transitions, save the receipt, mark the input handled and insert follow-up events and outbox intents. A stale plan loses the entire transaction. Replan from current state or record a superseded input.
4. Queue follow-ups as new inputs with stable keys derived from the cause, rule and output identity. For fan-out, enqueue one input per subscribed handler in the same transaction. A handler emits a new fact only on a real transition. Never invoke the next handler recursively. Reject dependency cycles. Bound automatic chains and park malformed or repeatedly failing inputs with their cause and a lead notice so other keys continue.

The commit that stores a result also records every required check and its prerequisites. That closes the race where an ordinary dependent starts before a review worker has created its task.

### One repair cycle

```text
MonitorMatched → rule creates task T → offer → member claims attempt A1
    A1 submits R1 → author checks R1 → independent review V1 rejects R1
    T is ready for repair → member claims A2 → submits R2
    a late pass for R1 arrives → recorded as stale, R2 still blocked
    author checks R2 → independent review V2 passes R2
    ResultAccepted(T, R2) → dependent work becomes eligible
```

The board shows one task, two execution attempts and their evidence. The author can return for repair. Both checks run again against the new result. The verifier can work on another task while the repair is in progress.

## Assignment, verification and rework

An offer invites a member to run the fixed `next` command. Only the [claim transaction](../eng/engine/work_handoff.py) starts an attempt. Recheck revision, holds, prerequisites, active slots, restrictions, machine leases and current eligibility. Claim all required resources together. Repeated requests show current work. An expired offer is safe to replace. A missing heartbeat on an active attempt calls for reconciliation before reassignment.

| Transition | What changes |
|---|---|
| Claim | `READY → RUNNING`. Record a new attempt even when the same member returns for repair. |
| Progress or wait | Progress and `RED --keep` retain ownership. A hosted wait records the resume condition. Questions, timed deferral, holds and machine release follow the existing [report rules](../eng/engine/work_reports.py). |
| Submit | Bind the report to the active attempt. Close execution and pin the result. Show `DONE` with pending verification where required. |
| Verify | A verifier takes a separate attempt against the exact input set. Record its evidence once. Each required check must pass on the current results before ordinary dependents can claim. |
| Return | A valid rejection invalidates acceptance and outstanding reviews of that result. Queue one repair with the findings or park it for the lead at the limit. |
| Reopen | Advance the revision and supersede old plans, offers and checks. Flag already started downstream work for the lead. |

| Policy | Who can verify and when |
|---|---|
| Self-check | The author records evidence against the result. Keep it separate from independent review history so the author can still repair the work. |
| Independent | A different member can claim a submitted result. Exclude all contributors to every source and keep independent reviewers out of repairs. |
| Both | Create the independent check blocked. Require a current self-check pass on every applicable source at independent claim time. A self-rejection returns the work directly for repair. |

For a configured automated check, the execution worker may check its own output before returning it, or the policy may queue a separate verifier on another worker. Both paths use the same result and verdict contract. Thread identity has no bearing on reviewer independence.

Keep plain `DONE` as the existing member attestation. Preserve independent `--needs-look` and `--with-look` semantics. Ordinary `--after` and `--then` work waits for the required verdicts. Recheck at claim. A look spanning multiple tasks pins **all** source result IDs. Supersede the entire check when any changes. Do not overwrite an active review's inputs or run a replacement alongside it.

Generated report instructions identify the attempt. Each distinct report gets a request ID that the caller reuses on retry. Save the immutable receipt and any follow-on attempt ID. On replay return that receipt without assigning more work. Render instructions to start the follow-on only if the attempt is still active, unheld and owned by the caller. A new report for a retired attempt cannot change the board. During migration accept an old command only when the assignment is unambiguous. Otherwise show the current report instruction.

### Retry the right operation

| Evidence | Response |
|---|---|
| A read failed or a worker crashed before any effect | Retry that step with capped exponential backoff and jitter. Persist the attempt count and next time. Escalate at the limit. |
| Verifier unavailable | Retry verification of the same result with an eligible verifier after resolving prior ownership. Preserve the repair budget. |
| Current verifier returns a rejection | Count a submission once when its review opens. A rejection returns it for repair if rounds remain. Preserve [automatic chains](../eng/engine/review_chain.py) with three rounds by default including the first. At the limit wait for the lead. A standalone `NOGO` keeps its explicit resolution path. |
| Delivery proven unsent | Recheck eligibility and retry the same effect with a fresh delivery attempt. A deduplicating endpoint can accept the same effect ID again. |
| Terminal input may have arrived, or a job may still run | Mark uncertain, retain relevant ownership, reconcile receipts and alert the lead once. A timeout alone cannot authorize replay. |

## First slice to build

Start with a hosted job finishing while another member is waiting. This exercises every thread boundary without replacing the board. First replace the [scheduler callbacks](../eng/engine/delivery_workers.py) on this path with typed outcomes and test fairness in both directions.

1. A member starts an authorized hosted job. Commit the run token and lease before launch. The detached runner publishes exit evidence. For a waiting member, schedule [cache protection](../eng/engine/wait_compact.py) at 75% of the estimated lifetime independently of job progress. Respect the wait's opt-out and require evidence of safe idle before compaction. An unmanaged shell gets an alert. AEM never stops a command it did not start.
2. A probe worker reads the exit, lock and progress files outside the write transaction. The commit worker settles only the current unfinished token. Advance the schedule, resolve the matching wait, release a proven-finished lease, store the message and coalesce a pending wake in one commit.
3. A delivery worker probes the destination. Recheck live mode, generation, ownership and current need before [arming the claim](../eng/engine/send_claims.py). Only then deliver the fixed command. A receipt settles that delivery attempt. A member reading results is a separate event.
4. On shutdown stop admitting work, drain completed outcomes within a deadline and leave unfinished durable work recoverable. On restart take the team lock, advance the engine generation, reconcile receipts first, then live jobs, unpublished exits and armed sends. Rebuild pending deadlines and offers. Preserve existing dry and off restrictions. A crash after arming can leave delivery uncertain. The result remains retrievable.
5. Apply the same pattern to member observations and monitor scans, then task claims, verification and rework. Replace each old dispatch path when its new owner takes over. Keep finite rounds on the same handlers with a bounded drain for tests.

## Acceptance tests

Use a fake clock, thread barriers, temporary databases and isolated adapters. Plant each fault and require the test to fail before accepting the fix.

| Fault | Required observation |
|---|---|
| Rearm an overdue probe every turn with a ready delivery, then reverse the load | Both deadlines and completions advance within the dispatch budget. |
| Occupy all slow probes and hold one adapter send | An unrelated timer commits, a review finishes and another target progresses before release. |
| Fill the writer queue, complete an armed send and fire a timer | The scheduler wakes on time. The reserved receipt survives lock retries and the target stays protected until settlement. |
| Race two claims and a CLI edit | Only one valid attempt owns a slot and machine. An obsolete plan has no effects. |
| Lose a report reply, transfer its follow-on work, reopen the original for the same author and replay | The original receipt is returned without stale start instructions. The new attempt stays open. |
| Replay a monitor match, then deliver two edits out of order | One generated task reflects the newest applicable revision. |
| Try independent review before a required self-check, then reject the self-check | Early review is blocked. The author can repair but cannot independently review. An independent reviewer cannot repair. |
| Reject one of two overlapping looks, repair, then deliver the other old verdict | Neither a stale `GO` nor a duplicate `NOGO` unlocks work or consumes a round. |
| Crash around run settlement, send authorization and receipt | One stored result, no repeated unsafe input, one actionable uncertainty notice when evidence is missing. |

Expose the oldest due age, queue depth and capacity per group, writer contention, current attempt, pinned review inputs, blocked reason, next retry and uncertain effects. A lead should be able to trace a delayed task from its originating event to the exact step that needs attention.
