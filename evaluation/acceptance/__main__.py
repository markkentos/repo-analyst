"""Record the revision around an acceptance run and publish a redacted report."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from evaluation.acceptance.catalog import CASES
from evaluation.acceptance.results import Data, collect, fingerprints, read, revision

REPO = "https://github.com/markkentos/repo-analyst"


def write(path: Path, data: Data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8", newline="\n")


def markdown(results: Data) -> str:
    env = results["environment"]
    rev = env["revision"]
    tally = results["counts"]
    passed = sum(results["cases"].values())
    lines = [
        "# Проверка пользовательских сценариев",
        "",
        f"**{passed} из {len(CASES)} сценариев** на [коммите `{rev[:10]}`]({REPO}/commit/{rev}). "
        f"Начало {env['started'][:19].replace('T', ' ')} UTC, "
        f"окончание {results['finished'][:19].replace('T', ' ')} UTC.",
        "",
        f"{env['platform']}, Python {env['python']}, {env['hardware']}.",
        "",
        "| Набор | Успешные | Всего |",
        "|---|---:|---:|",
        *(
            f"| {title} | {tally[k]['passed']} | {tally[k]['total']} |"
            for k, title in (
                ("python", "pytest, включая SQLite и PostgreSQL"),
                ("web", "Playwright, 1440 × 900 и 390 × 844"),
                ("docker", "Docker, совпадение исхода и очистка"),
            )
        ),
        "",
        "Числа в правой колонке ведут к проверкам именно этого коммита. "
        "Наблюдения кратко пересказывают прошедшие утверждения. "
        "Пропуск, дубликат, повторная попытка браузера и отсутствие одной из конфигураций "
        "не дают зачесть сценарий. Один тест может подтверждать несколько наблюдений.",
        "",
        "Браузер работает с API и статическим анализом. Материалы Flask взяты из закреплённого архива. "
        "Для ошибок импорта, смены публичности, ответов модели и платежей используются управляемые имитации. "
        "Исполнитель проверен в локальном Docker. "
        "Эти результаты сами по себе не подтверждают внешнее развёртывание, "
        "качество генерации или пропускную способность.",
        "",
        "[Данные и время отдельных проверок](scenarios.json) · [Результаты Docker](runner.json) · "
        "[Повторный запуск](../../evaluation/acceptance/README.md) · "
        "[Нагрузка](../performance.md) · [Качество](../../evaluation/README.md)",
        "",
        "| Сценарий | Вход | Ожидание | Наблюдение | Итог | Проверки |",
        "|---|---|---|---|---|---|",
    ]
    for code, case in CASES.items():
        labels = []
        for i, key in enumerate(case.probes, 1):
            evidence = results["probes"][key]
            if key.startswith("docker:"):
                link = f"[{key[7:]}](runner.json)"
            else:
                href = f"{REPO}/blob/{rev}/{evidence['path']}#L{evidence['line']}"
                link = f'[{i}]({href} "{key}")'
            labels.append(link if evidence["passed"] else "**×** " + link)
        ok = results["cases"][code]
        result = "Пройден" if ok else "**Не зачтён**"
        actual = case.observed if ok else "Не все обязательные проверки прошли."
        lines.append(
            f"| {code} | {case.given} | {case.expected} | {actual} | {result} | {' · '.join(labels)} |"
        )
    return "\n".join(lines) + "\n"


def begin(folder: Path, hardware: str) -> None:
    head = revision()
    folder.mkdir(parents=True, exist_ok=False)
    write(
        folder / "environment.json",
        {
            "revision": head,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "hardware": hardware,
            "started": datetime.now(UTC).isoformat(),
        },
    )


def seal(folder: Path) -> None:
    head = revision()
    if (folder / "completed.json").exists() or read(folder / "environment.json")[
        "revision"
    ] != head:
        raise ValueError("This run is already sealed or the revision has changed")
    write(
        folder / "completed.json",
        {
            "revision": head,
            "finished": datetime.now(UTC).isoformat(),
            "files": fingerprints(folder),
        },
    )


def publish(folder: Path, out: Path) -> bool:
    data = collect(folder)
    out.mkdir(parents=True, exist_ok=True)
    write(out / "scenarios.json", data)
    # This file is produced by repomind.runner.acceptance with no stdout or paths.
    if out.resolve() != folder.resolve():
        shutil.copyfile(folder / "runner.json", out / "runner.json")
    (out / "matrix.md").write_text(markdown(data), "utf-8", newline="\n")
    return bool(data["passed"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    start = modes.add_parser("start")
    start.add_argument("folder", type=Path)
    start.add_argument("--hardware", required=True)
    for name in ("finish", "report"):
        command = modes.add_parser(name)
        command.add_argument("folder", type=Path)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "start":
        begin(args.folder, args.hardware)
        return
    if args.action == "finish":
        seal(args.folder)
    if not publish(args.folder, args.out):
        sys.exit("One or more required tests are missing or unsuccessful")


if __name__ == "__main__":
    main()
