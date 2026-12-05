# 001 ? Durable work and transactional state

Status: accepted for the local implementation.

## Context

HTTP-bound investigations vanished on restart and two APIs must share action keys.

## Decision

Use a leased SQLite work queue and append-only incident checkpoints, with command/outbox records committed transactionally. Keep action-effect idempotency in the simulator.

## Alternatives

An in-memory queue loses accepted work. PostgreSQL plus a broker improves multi-host operation but adds operational requirements to the local demo.

## Consequences

Supports local process restart and one-host Compose. SQLite on a remote shared filesystem is unsupported; incident checkpoint replay is narrower than a full database rebuild.
