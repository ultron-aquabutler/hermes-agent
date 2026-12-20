---
aliases:
  - MC kanban current-run heartbeat
  - mc-kanban-source heartbeat contract
tags:
  - infra/services
  - homelab
  - mission-control
  - kanban
---

# MC kanban source — current-run heartbeat

> Proposal for t_2f741145; not deployed. The existing live source exposes the task-level heartbeat, which may belong to a prior attempt. No service restart or rollout is authorized by this page.

## Overview

The proposed `GET /v1/boards/{name}/tasks` contract exposes a heartbeat tied to the current run rather than reusing `tasks.last_heartbeat_at`. The task-level field remains unchanged for existing clients and is not proof of run identity.

## Architecture

For each board, the source opens SQLite in read-only mode. Schema discovery and the task query run in the same read transaction. A single SELECT left-joins `tasks.current_run_id` to `task_runs.id` AND `task_runs.task_id = tasks.id`. The returned `current_run_id`, heartbeat and status therefore describe one SQLite snapshot, not independently fetched timestamps. They are still snapshots and may become stale after the response.

The companion Hermes producer proposal requires the worker's pinned run ID when writing a heartbeat and when extending a claim. A stale or unbound caller is rejected. Manual `hermes kanban heartbeat` calls need `--run-id`; dispatcher workers inherit their run ID. The CLI must never obtain a replacement worker's ID on behalf of an unbound worker.

Important rollout boundary: this is not a database-enforced fence. A process still running older code can write an unfenced heartbeat into the new run row; existing run rows can already contain such writes. An atomic join by itself proves the row selected, not the identity of the writer. Do not treat this as guaranteed liveness until all old producers are drained or otherwise fenced and the trust of pre-rollout heartbeat values is addressed. Source, producer, and consumer are separate components and require coordinated rollout and verification.

## Operation

The proposed additional fields per task are `current_run_heartbeat_status` and `current_run_last_heartbeat_at` (integer Unix seconds UTC or null):

- `ok`: matching run exists. Null heartbeat means that run has no recorded heartbeat; non-null is that row's value. Trust depends on the producer rollout boundary above.
- `no_current_run`: task has no current run ID; heartbeat is null.
- `missing_run`: ID is set but no run with both that ID and task ID exists; heartbeat is null.
- `unsupported`: legacy schema lacks `tasks.current_run_id`, the runs table, or a required runs column; heartbeat is null.
- Older source versions omit both fields entirely; consumers must treat absence as unsupported, not as `ok`.

Consumers must not fall back to `tasks.last_heartbeat_at` as a run-identified signal. When the current run is known and the heartbeat is null, use a trustworthy current-run start as the age baseline. For `missing_run`, `unsupported`, absent fields or an unverified producer rollout, surface unknown identity and avoid claiming strict current-run proof; any fallback alert policy is a separate explicitly documented consumer decision.

## Configuration

No new source settings are required. The existing bearer-token authentication and board/limit/status behavior remain unchanged. The service remains read-only. Source location is `services/mc-remote-hands/kanban-source/server.py` in `hermes-config`; producer code lives in the `hermes-agent` fork.

## Troubleshooting

A null heartbeat under `ok` may simply mean a run has not heartbeated; it is not equivalent to a missing run. A `missing_run` state indicates an inconsistent run reference or wrong task ownership; inspect the board read-only and do not infer identity by time. `unsupported` or absent fields indicates an old schema or source; do not silently use the task-level timestamp. For 500 errors inspect the service logs and SQLite WAL/SHM access; preserve the existing bounded fresh-connection retry behavior.

## Dependencies

Hermes dispatcher and its `tasks`/`task_runs` SQLite schema; the host-side `mc-kanban-source` systemd service; Mission Control's Shape B HTTP consumer. Strict producer identity additionally depends on coordinated retirement of old code in all potential heartbeat writers.

## See Also

- [[Homelab/10-Services/Mission_Control/MC-Alert-Sinks|Mission Control alert sinks]]
- Kanban tasks `t_2f741145` and `t_2d534aca`
