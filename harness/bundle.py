"""Create a submission ZIP from reviewed checks in the local SQLite history."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .history import rejected_checks


MAX_UPLOAD_BYTES = 15 * 1024 * 1024
PAIR = re.compile(r"[1-9][0-9]*-[1-9][0-9]*")


def approved_entries(manifest, expected_origin):
    if not isinstance(manifest, dict) or manifest.get("format") != "harness-review-v1":
        raise ValueError("Ожидался манифест формата harness-review-v1")
    entries = manifest.get("checks")
    if not isinstance(entries, list) or not entries:
        raise ValueError("В манифесте отсутствуют подтверждённые проверки")

    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Запись проверки должна быть объектом")
        pair = entry.get("pair")
        if not isinstance(pair, str) or not PAIR.fullmatch(pair):
            raise ValueError(f"Некорректный ID пары: {pair!r}")
        if pair in seen:
            raise ValueError(f"{pair}: в архиве допускается один вход на пару")
        seen.add(pair)
        if entry.get("confirmed") is not True:
            raise ValueError(f"{pair}: проверяющий не подтвердил контртест")
        if entry.get("origin") != expected_origin:
            raise ValueError(f"{pair}: ожидается происхождение {expected_origin}")
        for field in ("id", "validity", "failure"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f"{pair}: отсутствует поле {field}")
    return sorted(entries, key=lambda entry: tuple(map(int, entry["pair"].split("-"))))


def reviewed_rows(entries, connection, rejected):
    for entry in entries:
        pair = entry["pair"]
        if entry["id"] in rejected:
            raise ValueError(f"{pair}: проверяющий отклонил этот вход")
        row = connection.execute(
            "SELECT pair, input, result FROM checks WHERE id = ?", (entry["id"],)
        ).fetchone()
        if row is None or row[0] != pair or not row[2]:
            raise ValueError(f"{pair}: в истории нет завершённой проверки с этим ID")
        result = json.loads(row[2])
        if not isinstance(result, dict) or result.get("verdict") != "candidate":
            raise ValueError(f"{pair}: проверка не выявила кандидата на контртест")
        if entry["origin"] == "organizer-qwen":
            events = connection.execute(
                "SELECT result FROM provider_events WHERE pair = ?", (pair,)
            )
            for event_row in events:
                event = json.loads(event_row[0])
                if (event.get("id") == entry["id"] and event.get("verdict") == "candidate"
                        and event.get("mock") is False):
                    break
            else:
                raise ValueError(f"{pair}: в истории нет соответствующего прогона живого Qwen")
        data = row[1]
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            raise ValueError(f"{pair}: SHA-256 подтверждённого входа расходится с историей")
        yield pair, data


def make_bundle(manifest_path, history, output, *, synthetic=False):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if output.resolve() == manifest_path.resolve():
        raise ValueError("Выходной путь совпадает с входным файлом")
    return write_bundle(manifest, history, output, synthetic=synthetic)


def write_bundle(manifest, history, output, *, synthetic=False):
    if output.suffix.lower() != ".zip":
        raise ValueError("Имя выходного файла должно оканчиваться на .zip")
    if output.resolve() == history.resolve():
        raise ValueError("Выходной путь совпадает с входным файлом")
    expected_origin = "synthetic" if synthetic else "organizer-qwen"
    entries = approved_entries(manifest, expected_origin)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as staged:
            tmp = Path(staged.name)
            uri = history.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db, ZipFile(staged, "w") as bundle:
                db.execute("BEGIN")
                rejected = rejected_checks(history.parent, db)
                sizes = []
                for pair, data in reviewed_rows(entries, db, rejected):
                    member = ZipInfo(f"{pair}.in")
                    member.compress_type = ZIP_DEFLATED
                    bundle.writestr(member, data)
                    sizes.append((member.compress_size, pair))
            size = staged.tell()
            if size > MAX_UPLOAD_BYTES:
                largest = ", ".join(f"{pair} ({length} байт)" for length, pair in sorted(sizes, reverse=True)[:5])
                raise ValueError(f"Архив занимает {size} байт, предел {MAX_UPLOAD_BYTES}. "
                                 f"Для накопительной посылки нужны меньшие входы: {largest}")
        # Refuse to overwrite the source archive or a previous submission.
        try:
            os.link(tmp, output)
        except FileExistsError:
            if output.stat().st_size != size or output.read_bytes() != tmp.read_bytes():
                raise ValueError(f"По пути {output} уже существует другой файл") from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return len(entries), size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--synthetic", action="store_true", help="Упаковать учебный набор")
    args = parser.parse_args()
    try:
        count, size = make_bundle(args.manifest, args.history, args.output, synthetic=args.synthetic)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Ошибка упаковки: {exc}\n")
    print(f"{args.output}: {count} пар, {size} байт")


if __name__ == "__main__":
    main()
