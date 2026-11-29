#!/bin/sh
# ./run.sh                 — прогнать примеры из условий через харнесс
# ./run.sh qwen [пары] ... — параллельный поиск контртестов агентами Qwen (harness/hunt.py)
# ./run.sh qwen-classic    — прежний последовательный поиск (harness/contest.py)
# ./run.sh task ...        — поиск по одной задаче/решению (harness/task.py)
# ./run.sh bundle          — проверить кандидатов и собрать ZIP
set -eu
cd "$(dirname "$0")"
case "${1:-}" in
    final)
        shift
        exec python3 -m harness.final "$@"
        ;;
    task)
        shift
        exec python3 -m harness.task "$@"
        ;;
    qwen)
        shift
        exec python3 -m harness.hunt "$@"
        ;;
    qwen-classic)
        shift
        exec python3 -m harness.contest "$@"
        ;;
    bundle)
        shift
        exec python3 -m harness.pack "$@"
        ;;
esac
exec python3 -m harness.examples "$@"
