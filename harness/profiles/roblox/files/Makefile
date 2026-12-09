# Managed by harness (roblox profile).
.PHONY: setup dev test lint build check

setup:
	rokit install

dev:
	rojo serve

test:
	@set -e; for f in tests/*.spec.luau; do echo "lune run $$f"; lune run "$$f"; done

lint:
	selene src
	stylua --check src tests

build:
	rojo build -o build.rbxl

check: lint test build
