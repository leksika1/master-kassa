import argparse
import glob
import sys

from .catalog import load_catalog


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка кодификаторов Мастер-Кассы")
    parser.add_argument("files", nargs="+")
    failed = False
    for pattern in parser.parse_args().files:
        for path in sorted(glob.glob(pattern)) or [pattern]:
            try:
                catalog = load_catalog(path)
                print(f"{path}: ОК, позиций {len(catalog.items)}")
            except ValueError as exc:
                print(exc, file=sys.stderr)
                failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
