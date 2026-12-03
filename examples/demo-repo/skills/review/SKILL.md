---
name: review
description: Review a diff for context-plane regressions
globs: ["docs/**", "*.md"]
priority: 120
---

# Review skill

Use this skill when a change touches documentation or rules.

- Read the diff before running anything.
- Never skip the tests when the diff touches `src/`.
- Check that `docs/adr/` has an entry for every behaviour change.
