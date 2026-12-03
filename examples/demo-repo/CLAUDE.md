# CLAUDE.md

Agent specific overrides for Claude Code.  Kept in the same repository as
`AGENTS.md`, which is exactly why conflicts happen.

## Formatting

- Use 4 spaces, never tabs — `.editorconfig` is authoritative here.
- Always add unit tests for every new function you write.
- Do not commit changes automatically, a human reviews the diff first.

## Language

- Reply in Chinese when explaining a change to the user.

## Known issues

- The refresh path in `src/refresh_tokens.py` is still stubbed.
- Run `make release` once the changelog is updated.
