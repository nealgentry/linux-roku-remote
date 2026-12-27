PYTHON ?= python3
PREFIX ?= $(HOME)/.local

.PHONY: run test install uninstall mock

run:
	./scripts/roku-remote

test:
	PYTHONPATH=src:. $(PYTHON) -m unittest discover -s tests -v

install:
	PREFIX=$(PREFIX) ./scripts/install.sh

uninstall:
	PREFIX=$(PREFIX) ./scripts/uninstall.sh

mock:
	PYTHONPATH=src:. $(PYTHON) -m tests.mock_roku
