from dataclasses import dataclass
from pathlib import Path
import re
from zipfile import ZipFile


@dataclass(frozen=True)
class Pair:
    id: str
    statement: str
    reference: bytes
    reference_language: str
    candidate: bytes
    language: str
    cpu_seconds: float
    memory_mib: int


class Archive:
    def __init__(self, path: Path):
        self.path = path

    def list(self):
        with ZipFile(self.path) as archive:
            pairs = []
            for name in archive.namelist():
                match = re.fullmatch(r'(\d+)/(\d+)-(\d+)\.(py|cpp)', name)
                if match and match[1] == match[2]:
                    pairs.append((f'{match[1]}-{match[3]}', match[4]))
        return sorted(pairs, key=lambda row: tuple(map(int, row[0].split('-'))))

    def pair(self, pair_id):
        if not re.fullmatch(r'[1-9][0-9]*-[1-9][0-9]*', pair_id):
            raise ValueError(f'Некорректный ID пары: {pair_id}')
        task = pair_id.split('-')[0]
        with ZipFile(self.path) as archive:
            names = set(archive.namelist())

            def source(stem):
                paths = [(f'{task}/{stem}.{ext}', ext) for ext in ('py', 'cpp')]
                matches = [(path, ext) for path, ext in paths if path in names]
                if len(matches) != 1:
                    raise ValueError(f'Не найден единственный исходник {stem}')
                path, ext = matches[0]
                return archive.read(path), ext

            statement = archive.read(f'{task}/statement.md').decode('utf-8')
            reference, reference_language = source(f'{task}-correct')
            candidate, language = source(pair_id)
        limits = re.search(r'([0-9]+(?:[,.][0-9]+)?)\s+секунд\w* CPU,\s+(\d+) МиБ', statement)
        cpu_seconds, memory_mib = (2.0, 256)
        if limits:
            cpu_seconds = float(limits[1].replace(',', '.'))
            memory_mib = int(limits[2])
        return Pair(pair_id, statement, reference, reference_language, candidate, language,
                    cpu_seconds, memory_mib)
