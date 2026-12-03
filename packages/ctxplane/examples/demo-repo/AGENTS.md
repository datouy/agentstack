# AGENTS.md — demo-repo

This file is the cross-tool source of truth that Codex / Cursor / Copilot read.

## Style

- Always use tabs for indentation in this repository.
- Write comments for every public function.
- Only change the necessary files; keep the diff minimal.
- Avoid adding new dependencies, the standard library is enough.
- Follow the best practices of whichever language you are editing.

## Tests

- Never add unit tests for utility scripts, they are throwaway code.
- Run `npm run test:unit` before opening a pull request.

## History

- The old implementation lived in `src/legacy/parser_old.py`.

## Open questions

- Should the parser be rewritten in Rust before v1?
