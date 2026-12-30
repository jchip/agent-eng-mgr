# Engine deadlines

Continuous `eng run` queues the next 15-second team round, the next timed request, and a one-second change probe. The queue sleeps against the monotonic clock. Schedule and monitor deadlines retain their wall times, so a clock adjustment changes their queued wait. `eng run --rounds N` still performs one timed-work pass per round.

The probe checks SQLite's data version on a read-only connection and reloads the deadline plan after changes. It also checks the team configuration and shared machine database files. Waiting jobs retry after an eligibility change or a known resource expiry. A mode change or a newly scheduled earlier request can update the queue at the next probe.

The engine checks active jobs' exit and lock files for completion, cancellation, and adoption after restart. A timed event still uses the existing transactional claim, mode and ownership checks, and log scanning. In dry and off modes, the engine can reconcile existing jobs and keeps new timed work queued until live mode resumes.
