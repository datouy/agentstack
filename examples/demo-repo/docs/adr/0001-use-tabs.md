# ADR 0001 — Tabs over spaces

- Status: accepted
- Date: 2026-04-02

## Context

The team bikeshedded indentation for three sprints.  `AGENTS.md` picks tabs and
the editor configuration follows it.

## Decision

- Use tabs for indentation everywhere in this repository.
- Keep the diff minimal so reviews stay cheap.

## Consequences

Windows contributors must configure their editor, but the diff noise dropped by
roughly 40% because the formatter stopped rewriting whole files.
