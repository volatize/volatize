# Offline project continuity

Carry a dated project checkpoint and its activity history to a future worker. Python 3.9 or newer runs the core with only the standard library. The owner review opens with changes, current status and next actions. The plain-text handoff opens with instructions for resuming the work and finding the authoritative queue. Both include the baseline, evidence, event IDs, revision and upstream reconciliation steps.

## Try it

Run these commands from this directory. The files in `examples/` contain synthetic data.

```sh
python3 continuity.py init --state-dir demo-state --seed examples/seed.json
python3 continuity.py add --state-dir demo-state --event examples/event.json
python3 continuity.py add --state-dir demo-state --event examples/event.json
python3 continuity.py render --state-dir demo-state --out-dir demo-reports
python3 -m unittest -v test_continuity
```

The second add reports `already recorded`. Read `demo-reports/owner-review.md` and `demo-reports/handoff.txt`. The core opens no network connection. For the real checkpoint, substitute the project's seed JSON and a separate state directory. A future chat needs access to these files or to a supplied handoff.

## Records

- **Seed.** Require `schema_version: 1`, `project`, timezone-aware `as_of`, `baseline` (list of text lines), and `tasks` (list). Optional `changes`, `evidence` and `next_steps` are lists of lines. Every task has a unique `id`, `status` and `summary`. It may add `owner`, `next_step`, `evidence` (list) and explicitly shareable `handoff_context`. Use original task IDs and receipt URLs. Record only the verified upstream Artist OS interface in an Independent Ventures checkpoint.
- **Event.** `id`, timezone-aware `at` and a single-line `change` are required. An optional `task_id` ties the observation to a task. The same task fields can update its local status, summary, owner, next action, shareable context or evidence. Omitted fields preserve prior values. An empty `next_step`, `owner` or `handoff_context` clears that value. Project-wide events can carry evidence without a task ID.
- **Identity and time.** Use a stable source receipt ID or generate an ID once and retain it with the timestamp for retries. IDs accept letters, numbers, dot, colon, underscore, hyphen and slash. Times normalize to UTC. Events dated at or before the seed checkpoint stay in the history. Newer events overlay only explicit fields; ties use the event ID for repeatability. Reconcile conflicting simultaneous observations with the upstream owner. An unfamiliar task is labeled `Unreported` until a status is recorded.

`--seed -` and `--event -` accept one JSON object on standard input. Python callers may use `init_state(directory, seed_dict)`, `add_event(directory, event_dict)`, `load_state(directory)` and `current_tasks(seed, events)`. The loader returns a validated seed and chronological activities. Init and add return a Boolean indicating whether anything was written. A conflicting ID, different installed seed, or damaged journal stops the operation.

## Sharing and reconciliation

Context is excluded by default. Add `--include-context` only for previously reviewed, shareable task text. Use `--redact-file PATH` for additional case-sensitive literals, one per line. Rendering masks common email and credential patterns and supplied literals in both outputs. Review the result before sharing. Keep credentials, tokens, raw customer details and private conversations out of the seed and journal; the files are local plaintext. A report's revision identifies its source state. It does not confer access to any linked account.

The recent-changes section includes up to 20 events by default; `--limit N` adjusts that view. Full history remains in `activity.jsonl`. Snapshot-level priorities retain their recorded order, followed by current task next steps. To reconcile, inspect the original linked queue row and receipts, apply an authorized update there, then append the acknowledgement or discrepancy as another event. Offline entries and public-feed observations do not change any upstream record.

## Local file safety

Use a local filesystem that supports advisory locks and atomic rename. Cooperating writers serialize access; a valid retry preserves the prior bytes. Each write stages and flushes a replacement that retains the previous journal prefix. The OS releases the lock if its process exits. Copy `seed.json` and `activity.jsonl` together while writers are idle when moving state between machines. Independent copies need explicit reconciliation.

Generated reports are replaceable views. Re-rendering preserves edited or unrelated reports by refusing to overwrite them; choose a fresh output directory to retain your annotations. An interrupted render can be rerun to finish the pair. Each report is replaced atomically and carries a common revision to identify matching copies. To install a newer checkpoint, initialize a new state directory and retain the original journal.
