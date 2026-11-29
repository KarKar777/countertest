#!/bin/sh
# ./run.sh                 — прогнать примеры из условий через харнесс
# ./run.sh <архив или каталог> — конкурсный проход по всем парам
# ./run.sh qwen [пары] ... — параллельный поиск контртестов агентами Qwen (harness/hunt.py)
# ./run.sh solve [задачи]  — искать без лимита попыток и сразу отправлять: ./run.sh solve 5 4-5
# ./run.sh qwen-classic    — прежний последовательный поиск (harness/contest.py)
# ./run.sh task ...        — поиск по одной задаче/решению (harness/task.py)
# ./run.sh bundle          — проверить кандидатов и собрать ZIP
set -eu
caller_dir=$PWD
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
    solve)
        shift
        exec python3 -m harness.hunt --attempts 0 --submit "$@"
        ;;
    qwen-classic)
        shift
        exec python3 -m harness.contest "$@"
        ;;
    bundle)
        shift
        exec python3 -m harness.pack "$@"
        ;;
    ""|-*) ;;
    *)
        case "$1" in
            /*) archive=$1 ;;
            *) archive=$caller_dir/$1 ;;
        esac
        shift
        exec python3 -m harness.final "$archive" "$@"
        ;;
esac
exec python3 -m harness.examples "$@"
