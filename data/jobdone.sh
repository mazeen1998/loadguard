#!/bin/sh
# systemd runs this when a job has ended, however it ended.
echo "$SERVICE_RESULT|$EXIT_CODE|$EXIT_STATUS|$(date +%s)" > "$1.tmp" && mv "$1.tmp" "$1"
