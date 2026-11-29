"""Create two original, synthetic tasks and one valid example input."""
from pathlib import Path
from zipfile import ZipFile
import argparse


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    with ZipFile(args.directory / 'demo.zip', 'w') as archive:
        for task in ('1', '2'):
            archive.writestr(f'{task}/statement.md', 'На входе одно целое n от 1 до 10. Выведите 2*n.\n')
        archive.writestr('1/1-correct.py', 'print(2 * int(input()))\n')
        archive.writestr('1/1-1.py', 'print(int(input()) + 1)\n')
        archive.writestr('2/2-correct.cpp',
                         '#include <iostream>\nint main(){int n; std::cin >> n; std::cout << 2*n;}\n')
        archive.writestr('2/2-1.cpp',
                         '#include <iostream>\nint main(){int n; std::cin >> n; std::cout << n+1;}\n')
    (args.directory / 'example.in').write_bytes(b'2\n')


if __name__ == '__main__':
    main()
