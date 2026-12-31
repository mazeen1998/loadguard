#!/bin/sh
# Start Load Guard from this folder. With arguments it is the command line: ./run.sh run --mem 4G -- make
exec /usr/bin/python3 -I "$(dirname "$(readlink -f "$0")")/data/loadguard" "$@"
