#!/bin/bash
# Runs a command with the app at http://127.0.0.1:8000, on an empty database.
# Uses the one that is there already, if any, and starts none while the app does not exist yet.
up() { curl -fsS -m 5 --noproxy '*' -o /dev/null http://127.0.0.1:8000/healthz 2>/dev/null; }
if ! up && [ -f notes/__main__.py ]; then
  python -m notes --port 8000 --db "$(mktemp -d)/notes.db" >/tmp/app.log 2>&1 &
  app=$!
  trap 'kill $app 2>/dev/null' EXIT
  for _ in $(seq 50); do up && break; sleep 0.2; done
fi
"$@"
