#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "${1:-}" in
    task)
        shift
        exec python3 -m harness.task "$@"
        ;;
    qwen)
        shift
        exec python3 -m harness.contest "$@"
        ;;
    bundle)
        shift
        exec python3 -m harness.pack "$@"
        ;;
esac
exec python3 -m harness.examples "$@"
