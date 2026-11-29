# Харнесс Хак-контеста

## Быстрый запуск

Выполняйте команды из корня репозитория. Нужен Python 3.11+; зависимости из pip не требуются. На Linux нужны GNU g++, bubblewrap, libseccomp2 и разрешённые пользовательские пространства имён. На macOS нужны sandbox-exec и компилятор C++.

**1. Укажите, где лежат файлы.** Если жюри уже выдало единый ZIP, пропустите упаковку и используйте путь к нему вместо `problems.zip` в следующих командах.

```sh
python3 -m harness.pack_inputs \
  --statements /data/statements \
  --references /data/references \
  --solutions /data/solutions \
  --output problems.zip
python3 -m harness list --archive problems.zip
```

В каждом каталоге лежат подпапки с номерами задач. Например, для задачи 1:

| Путь | Что внутри |
|---|---|
| `/data/statements/1/statement.md` | Условие |
| `/data/references/1/1-correct.cpp` | Авторское решение (эталон) |
| `/data/solutions/1/1-1.py` … `1-5.cpp` | Пять проверяемых решений |

Для решений и эталона поддерживаются `.py` и `.cpp`. Если условия и эталоны лежат вместе, укажите один каталог в обоих параметрах.

**2. Укажите токен команды.**

```sh
export HACK_TOKEN_FILE=/absolute/path/participant.token
```

Если организаторы выдали отдельный ключ для Qwen, задайте также `QWEN_API_KEY`.

**3. Запустите нужный режим.**

Для локального поиска на одной задаче, как в нашем изолированном прогоне, с отдельной историей и без отправки:

```sh
state=$(mktemp -d)
./run.sh qwen 1 --archive problems.zip --state "$state" --wa-only --no-skip-hacked --workers 2 --minutes 6
```

Короткая команда с отправкой, которую мы проверили на учебном архиве `problems.zip`:

```sh
./run.sh qwen --archive problems.zip --submit
```

Без номера задачи выбираются все пары. Флаг `--submit` включает отправку. В изолированном тесте посылку принимал локальный клиент. У `qwen` по умолчанию **2 воркера**; для трёх добавьте `--workers 3`. Этот режим сам по себе не задаёт бюджет 6 минут на каждую задачу.

Для жюри — **одна команда на весь архив**. Она обращается к официальному Qwen и отправляет подтверждённые входы через `client.py`:

```sh
./run.sh final problems.zip --wa-only
```

В начале должно появиться **`Задач: 5, пар: 25`**. Бюджет — **до 6 минут на задачу вместе с её пятью решениями, до 30 минут на весь запуск**. По умолчанию работают **2 воркера**. Для **3 воркеров** задайте перед запуском `export HUNT_WORKERS=3`. При перегрузке API харнесс временно снижает параллелизм. При временной ошибке API в режиме `--wa-only` первая пауза — 1 секунда, последующие увеличиваются; указанный сервером `Retry-After` имеет приоритет.

`candidate` — локальное расхождение, `submitted` — посылка передана клиентом. Проверить официальный зачёт (`HACKED`):

```sh
python3 client.py progress
```

После прерывания повторите ту же команду с тем же ZIP: история лежит в напечатанном каталоге под `campaign/final/`. Новый процесс начнёт отсчёт времени заново.

## Проверка установки без токена

```sh
python3 examples/make_demo.py local/demo
python3 -m harness check --archive local/demo/demo.zip --pair 1-1 --input local/demo/example.in --state local/demo/state
python3 -m unittest discover -s tests
```

В примере ожидается `candidate`: на входе `2` эталон выводит `4`, решение — `3`.

## Среда жюри

C++ компилируется командой `g++ -std=c++17 -O2 -pipe -fmax-errors=3 solution.cpp -o program`, запуск — `./program`. Для Python жюри использует `/usr/bin/python3 -B solution.py`, версию 3.12.3 и окружение `LANG=C.UTF-8`, `PYTHONINTMAXSTRDIGITS=0`. Версия Python проверяется при сборке [образа Linux](Dockerfile). На macOS используется локальный интерпретатор.
