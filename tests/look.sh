#!/bin/sh
# Pictures of every page, on a virtual screen: tests/look.sh <output folder>
here=$(cd "$(dirname "$0")/.." && pwd); mkdir -p "$1"
timeout 60 docker run --rm --init --name loadguard-look --memory 400m --network none -v "$here:/app:ro" -v "$(cd "$1" && pwd):/out" linux-app-tester timeout 50 ui python3 /app/tests/look.py
