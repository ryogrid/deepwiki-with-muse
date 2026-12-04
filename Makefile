# deepwiki-with-muse — entry points
#
#   make wiki REPO=/path/to/repo OUT=./wiki   # full generation
#   make update REPO=... OUT=...             # incremental update
#   make verify REPO=... OUT=...             # consistency checks
#   make scan REPO=... OUT=...               # index only (no task packets)
#   make test / lint / clean-state
#   make mermaid-check [PATHS="sample/goopg ..."]               # mermaid parse check
#   make mermaid-setup                                        # npm install for checker
#
# Generation stops with exit code 3 while task packets are pending; the
# packets are fulfilled by Muse's subagents (see PROMPT.md), then the
# same command is re-run. REPO may also be a git clone URL
# (e.g. https://github.com/owner/repo).

REPO   ?=
OUT    ?= ./wiki
EXTRA  ?=

PY     := venv/bin/python
PYTEST := $(PY) -m unittest discover -s tests -v

.PHONY: setup wiki update verify scan plan generate test lint clean-state \
        mermaid-setup mermaid-check

setup: ## create venv + install (stdlib only — this just checks python)
	@test -d venv || python3 -m venv venv
	@$(PY) -c "import sqlite3; print('python ok, sqlite ok')"

wiki: ## full generation: scan -> plan -> generate -> verify
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm run --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

update: ## incremental update (git diff -> dirty pages -> regen)
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm update --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

verify: ## structural verification of an existing wiki
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm verify --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

scan: ## index the repository only (no task packets)
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm scan --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

plan: ## planning pass only (one task packet)
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm plan --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

generate: ## page loop only (assumes structure.json + wiki.db exist)
	@test -n "$(REPO)" || (echo "REPO=/path/to/repo required"; exit 1)
	$(PY) -m dwwm generate --repo "$(REPO)" --out "$(OUT)" $(EXTRA)

test: ## unit + packet-responder integration tests
	$(PYTEST)

lint: ## syntax-check all python
	$(PY) -m compileall -q dwwm tests

clean-state: ## remove generated state for OUT (next run is full)
	rm -rf "$(OUT)/.dwwm"

mermaid-setup: ## install the vendored mermaid validator deps (node + npm required)
	cd tools/mermaid-validator && npm install

PATHS ?= sample
mermaid-check: ## parse-check mermaid blocks with the real mermaid engine
	$(PY) -m dwwm mermaid-check $(PATHS)
