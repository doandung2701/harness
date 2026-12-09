# Managed by harness (video profile). Engine verbs; episode checks are in .harness/tools/check_episode.py.
.PHONY: setup dev test check episode

setup:
	@if [ -f package.json ]; then npm install; fi
	@if [ -f scripts/vieneu-requirements.txt ] && [ ! -d .venv ]; then python3 -m venv .venv && .venv/bin/pip install -q -r scripts/vieneu-requirements.txt; fi

dev:
	@if [ -f package.json ]; then npm run --if-present dev; fi

test:
	@if [ -f package.json ]; then npm test; else echo "no package.json: add the engine first"; exit 1; fi

check:
	@if [ -f package.json ]; then npm run --if-present build && npm run --if-present lint && npm test; else echo "no package.json"; exit 1; fi

# make episode EP=projects/<channel>/<episode> [STAGE=render]
episode:
	python3 .harness/tools/check_episode.py $(EP) --stage $(or $(STAGE),all)
