# 003 ? GitOps ownership and local Saga

Status: accepted for the local implementation.

## Context

A direct patch to a reconciled object can be undone, and a reverted commit may include unrelated emergency changes.

## Decision

Prefer a reviewed field-level Git path. Use real isolated local commits with durable PR, CI, review, merge and simulated-sync steps; compensate in reverse order on failure. Refuse a changed baseline and controller deny windows.

## Alternatives

A blind whole-commit revert risks undoing unrelated changes. Calling GitHub or a live cluster would require external account configuration and authorization.

## Consequences

The local PR/CI/controller stand-in is explicit. Actual controller sync and delayed-regression validation remain external checks. No remote commits or PRs are created.
