"""Run the examples published with each problem through the local harness."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
from zipfile import BadZipFile

from .__main__ import check
from .source import Archive


PROJECT = Path(__file__).resolve().parents[1]
DATA = PROJECT.parent if (PROJECT.parent / 'problems.zip').is_file() else PROJECT / 'private'
EXAMPLE = re.compile(r'^\*\*Ввод\*\*\s*^```[^\n]*\n(.*?)^```[ \t]*$', re.M | re.S)


def main():
    parser = argparse.ArgumentParser(description='Локальный прогон примеров из условий ZIP')
    parser.add_argument('--archive', type=Path, default=DATA / 'problems.zip')
    parser.add_argument('--state', type=Path, default=PROJECT / 'local/examples')
    args = parser.parse_args()
    archive = Archive(args.archive)
    totals = Counter()
    try:
        pairs = archive.list()
        if not pairs:
            raise ValueError('Архив не содержит пар')
        for pair_id, _ in pairs:
            pair = archive.pair(pair_id)
            examples = EXAMPLE.findall(pair.statement.replace('\r\n', '\n'))
            if not examples:
                raise ValueError(f'{pair_id}: не найдены примеры ввода')
            for index, sample in enumerate(examples, 1):
                result = check(pair, sample.encode(), args.state.resolve(), True,
                               f'Пример {index} из условия')
                verdict = result['verdict']
                totals[verdict] += 1
                print(f"{pair_id} пример {index}: {verdict} — {result.get('reason', '')}", flush=True)
                if result.get('infrastructure'):
                    return 1
        print(json.dumps(totals, ensure_ascii=False))
        print(f'История и найденные входы: {args.state.resolve()}')
        return int(bool(totals['inconclusive'] or totals['invalid_input'] or totals['running']))
    except (ValueError, OSError, KeyError, BadZipFile) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
