# demo-repo Makefile — only `build` exists on purpose: CLAUDE.md documents
# `make release`, which is exactly the stale command ctxplane reports.

.PHONY: build clean

build:
	python -m compileall -q src

clean:
	rm -rf src/__pycache__ src/legacy/__pycache__
