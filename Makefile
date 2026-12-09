.DEFAULT_GOAL := help

UV ?= uv
HOST ?= 127.0.0.1
PORT ?= 8000
FRONTEND_PORT ?= 3000
# Optional backend extras kept installed by `make install` / `make run`: Kokoro (the
# default Story Mode voice), FLUX via mflux (AI scene pictures, Apple silicon only) and
# Smart Edit (WhisperX word alignment, speaker labels, face tracking).
# Use EXTRAS= for a smaller install.
EXTRAS ?= --extra kokoro --extra images --extra smartedit
BACKEND_DIR := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))backend
FRONTEND_DIR := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))frontend
# backend/.env configures the servers when present. Tests deliberately don't load it.
ENV_FILE := $(if $(wildcard $(BACKEND_DIR)/.env),--env-file .env)

.PHONY: help install run frontend test test-frontend lint format worker factory smart-edit

help:
	@echo "make run      Start the backend (auto-reload) and the video processing worker"
	@echo "make worker   Run the social publishing worker (same environment as backend)"
	@echo "make factory  Run Clip Factory overnight (intake, mining, renders, QA) until UNTIL=07:00"
	@echo "make install  Install backend dependencies (EXTRAS=\"--extra kokoro\" by default)"
	@echo "make smart-edit SOURCE=video.mp4 START=12 END=45  Smart Edit one clip from the command line"
	@echo "make frontend Serve the frontend at http://localhost:$(FRONTEND_PORT) (run in a second terminal)"
	@echo "make test     Run backend tests"
	@echo "make test-frontend Run frontend service and HTTP integration tests"
	@echo "make lint     Check code style and formatting"
	@echo "make format   Format backend code and tests"
	@echo "Override server settings: make run HOST=127.0.0.1 PORT=8001"

# Clip Factory: watched folders -> transcription -> moment mining -> variant renders.
# Overnight by default: stops at UNTIL (machine time) and prints the morning summary.
# `make factory UNTIL=` runs without stopping.
UNTIL ?= 07:00
factory:
	cd "$(BACKEND_DIR)" && $(UV) run --locked $(ENV_FILE) python -m app.factory --until "$(UNTIL)"

# Smart Edit one clip from the command line: make smart-edit SOURCE=talk.mp4 START=12 END=45
# (optional OUT=short.mp4 STYLE=bold-karaoke ARGS="--ai --emoji --aggressiveness high").
OUT ?= smart-edit.mp4
STYLE ?= bold-karaoke
smart-edit:
	cd "$(BACKEND_DIR)" && $(UV) run --locked $(ENV_FILE) python -m app.smartedit "$(abspath $(SOURCE))" --start "$(START)" --end "$(END)" --out "$(abspath $(OUT))" --style "$(STYLE)" $(ARGS)

# Social publishing worker. (Video processing runs with `make run`.)
worker:
	cd "$(BACKEND_DIR)" && $(UV) run --locked $(ENV_FILE) python -m app.social.worker

install:
	cd "$(BACKEND_DIR)" && $(UV) sync --locked $(EXTRAS)

# API plus the video processing worker: uploads are transcribed and analyzed by the
# worker, so the two always run together. Ctrl-C stops both. Both reload when backend
# code changes (uvicorn --reload; watchfiles restarts the worker).
run:
	cd "$(BACKEND_DIR)" && $(UV) sync --locked --quiet $(EXTRAS) && trap 'kill 0' INT TERM; \
		$(UV) run --locked $(ENV_FILE) watchfiles --filter python "python -m app.jobs.worker" app & \
		$(UV) run --locked $(ENV_FILE) uvicorn app.main:app --reload --host "$(HOST)" --port "$(PORT)" & \
		wait

frontend:
	@echo "Open http://localhost:$(FRONTEND_PORT)"
	cd "$(BACKEND_DIR)" && $(UV) run --locked python scripts/serve_frontend.py "$(FRONTEND_PORT)" "$(FRONTEND_DIR)"

test:
	cd "$(BACKEND_DIR)" && $(UV) run --locked pytest -q

test-frontend:
	node "$(FRONTEND_DIR)/tests.js"
	node --test "$(FRONTEND_DIR)/http-client.test.cjs"

lint:
	cd "$(BACKEND_DIR)" && $(UV) run --locked ruff check app tests
	cd "$(BACKEND_DIR)" && $(UV) run --locked ruff format --check app tests

format:
	cd "$(BACKEND_DIR)" && $(UV) run --locked ruff format app tests
