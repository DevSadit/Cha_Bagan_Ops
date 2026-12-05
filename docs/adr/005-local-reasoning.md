# 005 ? Bounded local inference and validated cache

Status: accepted for the local implementation.

## Context

CPU inference took minutes and blocked Replay; a smaller planner sometimes asked redundant questions instead of executing approved work.

## Decision

Publish measured impact first, run durable background work, combine semantic calls, bound output schemas, and cache validated semantic results by full evidence/model/code identity. Keep the tested 3B analysis plus 7B planner split.

## Alternatives

Caching actions would preserve stale authority. A smaller model alone did not reliably improve the workflow. Cloud inference would introduce an account/network dependency.

## Consequences

Repeated identical evidence can be fast; fresh inference still depends on hardware. Planner decisions and approvals are never cached. Cache hits and fallback are displayed separately.
