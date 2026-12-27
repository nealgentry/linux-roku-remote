PYTHON ?= python3
PREFIX ?= $(HOME)/.local

.PHONY: run test test-backend test-frontend install uninstall mock

run:
	./scripts/roku-remote

test:
	PYTHONPATH=src:. $(PYTHON) -m unittest discover -s tests -v

test-backend:
	PYTHONPATH=src:. $(PYTHON) -m unittest tests.test_ecp tests.test_backend tests.test_discovery tests.test_playback_guard tests.test_youtube -v

test-frontend:
	PYTHONPATH=src:. $(PYTHON) -m unittest tests.test_gui tests.test_backend.FrontendContractTests -v

install:
	PREFIX=$(PREFIX) ./scripts/install.sh

uninstall:
	PREFIX=$(PREFIX) ./scripts/uninstall.sh

mock:
	PYTHONPATH=src:. $(PYTHON) -m tests.mock_roku
