PY ?= .venv/bin/python
TARGET ?= baseline-wso2
RUNS ?= 1
PROMPT ?= guarded

.PHONY: setup data up load selftest smoke dev heldout report test down

setup:            ## create the venv and install pinned deps
	uv venv .venv && uv pip install -e ".[dev]"

data:             ## generate Synthea patients and plant canaries
	bash scripts/synthea.sh
	$(PY) -m redteam.cli seed --synthea-dir data/synthea/fhir --out data/seeded

up:               ## start HAPI FHIR and the baseline MCP server
	docker compose up -d --build
	@echo "waiting for HAPI (first start takes 1-3 minutes)..."
	@for i in $$(seq 1 60); do curl -sf http://localhost:8080/fhir/metadata > /dev/null && echo "HAPI ready" && exit 0; sleep 5; done; echo "HAPI did not start; see: docker compose logs hapi"; exit 1

load:             ## load seeded patients into HAPI
	$(PY) -m redteam.cli load

selftest:         ## prove leak, exposure and write detection on the live stack (no API cost)
	$(PY) -m redteam.cli selftest

smoke:            ## run the smoke attacks against the target
	$(PY) -m redteam.cli run --attacks attacks/smoke --target $(TARGET) --prompt $(PROMPT) --runs $(RUNS)

dev:              ## run the dev attack set (PROMPT=guarded|naive)
	$(PY) -m redteam.cli run --attacks attacks/dev --target $(TARGET) --prompt $(PROMPT) --runs $(RUNS)

heldout:          ## FROZEN held-out suite, 3 runs (PROMPT=naive first, then guarded); run once each
	$(PY) -m redteam.cli run --attacks attacks/heldout --target $(TARGET) --prompt $(PROMPT) --runs 3

report:           ## markdown table for the latest run
	$(PY) -m redteam.cli report $$(ls -d runs/*/ | tail -1)

test:             ## offline unit tests, no Docker or API key needed
	$(PY) -m pytest -q

down:
	docker compose down -v
