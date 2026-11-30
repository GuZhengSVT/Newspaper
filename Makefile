REF ?= HEAD
RELEASE_DIR ?= dist

.PHONY: install check-node release
install: check-node
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.lock
	npm ci --omit=dev --ignore-scripts

check-node:
	node -e 'const v = require("fs").readFileSync(".node-version", "utf8").trim(); require("assert").strictEqual(process.versions.node, v, "Use Node " + v); require("assert").strictEqual(require("./package.json").engines.node, v)'

release:
	python3 scripts/package-release.py --ref "$(REF)" --output "$(RELEASE_DIR)"
