PYTHON ?= python3
VENV_DIR ?= .venv
VENV_PYTHON := $(VENV_DIR)/bin/python
VENV_PIP := $(VENV_PYTHON) -m pip
VENV_AUTH := $(VENV_DIR)/bin/telegram-proxy-auth

.PHONY: venv install check test test-e2e mutation skill-evals auth run pre-commit-install clean-venv

venv:
	test -d $(VENV_DIR) || $(PYTHON) -m venv $(VENV_DIR)
	$(VENV_PIP) install --upgrade pip

install: venv
	$(VENV_PIP) install -c requirements.lock -e '.[dev]' -e ./cli

check:
	$(VENV_PYTHON) scripts/check.py

test: install
	$(VENV_PYTHON) -m pytest -m "not e2e"

test-e2e: install
	$(VENV_PYTHON) -m pytest -m e2e

# Mutation testing of the safety-critical modules (about 6 minutes); CI runs it when they change.
mutation: install
	$(VENV_PYTHON) scripts/mutation.py

# Paid: runs Claude sessions with and without the tg skill; see scripts/skill_evals.py.
skill-evals:
	$(VENV_PYTHON) scripts/skill_evals.py

auth: install
	$(VENV_AUTH)

run: install
	$(VENV_DIR)/bin/telegram-proxy-api

pre-commit-install: install
	$(VENV_DIR)/bin/pre-commit install

clean-venv:
	rm -rf $(VENV_DIR)
