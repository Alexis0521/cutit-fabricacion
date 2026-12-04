#!/bin/sh
set -eu

exec uvicorn app.main:app --host "${API_HOST:?Set API_HOST}" --port "${API_PORT:?Set API_PORT}"
