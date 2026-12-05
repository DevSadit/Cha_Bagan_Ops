# 002 ? SLO evidence, history and missing data

Status: accepted for the local implementation.

## Context

The basic fixtures supply short windows; advanced fixtures supply cumulative samples with resets, gaps and breakdowns.

## Decision

Retain samples; compute long/short windows independently, skip unknown intervals, count resets from their new value, and disclose coverage and low traffic. Keep occurrences and timeslices distinct.

## Alternatives

Extrapolating all advanced windows hides incident shape. Counting missing samples as success falsely indicates recovery.

## Consequences

Part I estimates stay labelled. Advanced histories have 4,319 observed intervals when 4,320 values are supplied. Historical budget and current-window ledger are shown separately.
