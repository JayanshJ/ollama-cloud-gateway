#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

echo ">> building test binary and running tests"
swiftc StatusState.swift StatusStateTests.swift -o statusbar-test
./statusbar-test

echo ">> building release app"
swiftc -O StatusState.swift main.swift -o ollama-status-bar
chmod 755 ollama-status-bar

echo ">> done: $(pwd)/ollama-status-bar"