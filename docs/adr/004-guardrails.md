# 004 ? Deterministic execution boundary

Status: accepted for the local implementation.

## Context

Telemetry and model output are untrusted. A confident narrative is not permission to mutate infrastructure.

## Decision

Keep schema, tool, policy, evidence, state, role, approval and budget gates in code. Preserve exact approval arguments, fail closed, and require a human to close a verified incident.

## Alternatives

Letting the model grant approvals or choosing actions solely from narrative would make injected logs executable instructions.

## Consequences

Fallback rules are labelled and agent writes are blocked after AI failure or a comparable prior incorrect diagnosis. Model uncertainty remains visible; there is no invented confidence probability.
