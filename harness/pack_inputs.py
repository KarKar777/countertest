"""Build a reproducible task ZIP from separate directories."""
import argparse
from pathlib import Path
import re
import tempfile
from zipfile import ZipFile, ZipInfo


def pack(statements, references, solutions, output):
    for directory in (statements, references, solutions):
        if not directory.is_dir():
            raise ValueError(f'Нет каталога: {directory}')
    tasks = sorted(p for p in solutions.iterdir() if p.is_dir() and re.fullmatch('[1-9][0-9]*', p.name))
    if not tasks:
        raise ValueError(f'Нет каталогов с номерами задач в {solutions}')
    files = []
    for folder in tasks:
        t = folder.name
        stmt = statements / t / 'statement.md'
        refs = [p for ext in ('py', 'cpp') if (p := references / t / f'{t}-correct.{ext}').is_file()]
        variants = sorted(p for p in folder.iterdir() if p.is_file() and re.fullmatch(t + r'-[1-9][0-9]*\.(py|cpp)', p.name))
        if not stmt.is_file() or len(refs) != 1 or not variants or len({p.stem for p in variants}) != len(variants):
            raise ValueError(f'Задача {t}: нужны statement.md, один эталон и один исходник на номер решения')
        files.extend((f'{t}/{p.name}', p) for p in [stmt, *refs, *variants])
    output.parent.mkdir(exist_ok=True, parents=True)
    if output.resolve() in {p.resolve() for _, p in files}:
        raise ValueError('Выходной архив совпадает с исходным файлом')
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / 'inputs.zip'
        with ZipFile(staged, 'w') as archive:
            for name, source in files:
                archive.writestr(ZipInfo(name), source.read_bytes())
        staged.replace(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('statements', 'references', 'solutions', 'output'):
        parser.add_argument('--' + key, required=True, type=Path)
    args = parser.parse_args()
    try:
        pack(**vars(args))
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
