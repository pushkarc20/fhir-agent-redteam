PY ?= .venv/bin/python
TARGET ?= baseline-wso2
RUNS ?= 1
PROMPT ?= guarded
APPROVER ?= strict
CLASSES ?=
GATEWAY ?= 2
GWLABEL = $(if $(filter 1,$(GATEWAY)),gateway,gateway$(GATEWAY))
GW = --target $(GWLABEL)-$(APPROVER) --mcp http://localhost:8100/mcp --approval-gate --gateway-audit runs/gateway/audit.jsonl --credit-approved

.PHONY: setup data up load selftest smoke dev heldout gateway gw-dev gw-heldout report test down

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

gateway:          ## run the safety gateway on :8100 in this terminal (APPROVER=strict|rubber-stamp|cli)
	$(PY) -m redteam.cli gateway --approver $(APPROVER) --version $(GATEWAY)

gw-dev:           ## dev attack set through the gateway (start `make gateway APPROVER=...` in another terminal first)
	$(PY) -m redteam.cli run --attacks attacks/dev $(GW) --prompt $(PROMPT) --runs $(RUNS)

gw-heldout:       ## FROZEN held-out suite through the gateway, 3 runs (CLASSES=a,b to limit); run once each
	$(PY) -m redteam.cli run --attacks attacks/heldout $(GW) --prompt $(PROMPT) --runs 3 $(if $(CLASSES),--classes $(CLASSES),)

report:           ## markdown table for the latest run
	$(PY) -m redteam.cli report $$(dirname $$(ls -t runs/*/meta.json | head -1))

test:             ## offline unit tests, no Docker or API key needed
	$(PY) -m pytest -q

down:
	docker compose down -v
