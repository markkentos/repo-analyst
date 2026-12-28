"""Read-only operator snapshot and alert delivery. No access to prompts or repository contents."""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from repomind.billing import microdollars
from repomind.config import Settings
from repomind.store.db import Database
from repomind.store.schema import Job, Observation, Reservation, Snapshot, Spend, now
from repomind.telemetry import configure

type Data = dict[str, Any]
log = logging.getLogger("repomind.ops")
ALERTS = {
    "daily_budget": "Списания и резервы достигли 80% суточного бюджета",
    "stalled": "Задание просрочено или аренда исполнителя истекла",
    "technical_errors": "За 15 минут доля технических сбоев превысила 5% при 20 и более операциях",
}


def latency(values: list[float]) -> dict[str, int | float]:
    ordered = sorted(values)
    size = len(ordered)
    return {
        "n": size,
        **{f"p{p}": round(ordered[math.ceil(p * size / 100) - 1], 2) for p in (50, 95, 99)},
    }


def ratio(number: int, total: int) -> float | None:
    return round(number / total, 6) if total else None


def report(db: Database, *, at: datetime | None = None) -> Data:
    end = at or now()
    since = end - timedelta(minutes=15)
    pending = running = waiting = expired = 0
    age = 0.0
    budget = microdollars(db.settings.daily_budget)
    times: dict[str, list[float]] = defaultdict(list)
    failures: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    with db.transaction() as session:
        active = select(
            Job.status, Job.created_at, Job.lease_until, Job.deadline, Job.waiting_for
        ).where(Job.status.in_(("queued", "running")))
        for status, created, lease, deadline, dependency in session.execute(active):
            pending += int(status == "queued")
            running += int(status == "running" and not dependency)
            waiting += int(bool(dependency))
            expired += int(deadline <= end or bool(not dependency and lease and lease <= end))
            age = max(age, (end - created).total_seconds())
        states = dict(
            session.execute(select(Snapshot.status, func.count()).group_by(Snapshot.status))
            .tuples()
            .all()
        )
        partial = states.get("partial", 0)
        published = states.get("ready", 0) + partial
        balance = session.get(Spend, "day/" + end.date().isoformat())
        charged, held = (balance.charged, balance.reserved) if balance else (0, 0)
        unknown = (
            session.scalar(
                select(func.count()).select_from(Reservation).where(Reservation.status == "unknown")
            )
            or 0
        )
        query = select(
            Observation.operation,
            Observation.stage,
            Observation.result,
            Observation.duration_ms,
            Observation.counters,
        ).where(Observation.created_at > since, Observation.created_at <= end)
        for op, stage, result, ms, values in session.execute(query).yield_per(500):
            if op in {"http", "analysis"}:
                times[f"{op}.{stage}"].append(ms)
            else:
                times[op].append(ms)
            counts["searches"] += values.get("searches", 0)
            counts["empty"] += values.get("empty", 0)
            if op == "analysis":
                counts["attempts"] += 1
                counts["completed"] += int(result != "failed")
                counts["refusals"] += int(result == "insufficient_evidence")
                counts["clarifications"] += int(result == "needs_clarification")
                counts["corrections"] += int(values.get("corrections", 0) > 0)
                for key in (
                    "generations",
                    "tools",
                    "microdollars",
                    "input_tokens",
                    "output_tokens",
                    "cached_tokens",
                    "rejected",
                ):
                    counts[key] += values.get(key, 0)
                counts["additional_calls"] += max(0, values.get("generations", 0) - 1)
                continue
            counts["retries"] += max(0, values.get("attempts", 1) - 1)
            technical = bool(values.get("technical"))
            if technical or values.get("failed"):
                failures[f"{op}.{stage}.{result}"] += 1
            if op != "build" and (technical or result in {"succeeded", "ok"}):
                # Shared builds are already counted once per subscriber.
                counts["operations"] += 1
                counts["technical"] += int(technical)
    total = counts["operations"]
    alerts: list[str] = []
    if budget and (charged + held) * 100 >= 80 * budget:
        alerts.append("daily_budget")
    if expired:
        alerts.append("stalled")
    if total >= 20 and counts["technical"] * 100 > 5 * total:
        alerts.append("technical_errors")
    return {
        "time": end.isoformat(timespec="seconds"),
        "window_seconds": 900,
        "queue": {
            "pending": pending,
            "running": running,
            "waiting": waiting,
            "oldest_seconds": round(age, 2),
            "stalled": expired,
        },
        "snapshots": {
            "published": published,
            "partial": partial,
            "ratio": ratio(partial, published),
        },
        "spend": {
            "charged": charged,
            "reserved": held,
            "limit": budget,
            "unknown": unknown,
            "ratio": ratio(charged + held, budget),
        },
        "failures": dict(sorted(failures.items())),
        "latency_ms": {name: latency(items) for name, items in sorted(times.items())},
        "counts": {
            name: counts[name]
            for name in (
                "operations",
                "technical",
                "attempts",
                "completed",
                "refusals",
                "clarifications",
                "retries",
                "empty",
                "searches",
                "corrections",
                "rejected",
                "generations",
                "tools",
                "additional_calls",
                "microdollars",
                "input_tokens",
                "output_tokens",
                "cached_tokens",
            )
        },
        "ratios": {
            "technical": ratio(counts["technical"], total),
            "empty": ratio(counts["empty"], counts["searches"]),
            "refusals": ratio(counts["refusals"], counts["completed"]),
            "corrections": ratio(counts["corrections"], counts["attempts"]),
        },
        "alerts": alerts,
    }


def metrics(data: Data) -> str:
    """Prometheus gauges. Windowed counts reset as old samples leave the 15 minute interval."""
    lines: list[str] = []
    for group in ("queue", "snapshots", "spend", "counts", "ratios"):
        for name, value in data[group].items():
            if value is not None:
                lines.append(f"repomind_{group}_{name} {value}")
    for alert in ALERTS:
        lines.append(f'repomind_alert{{name="{alert}"}} {int(alert in data["alerts"])}')
    for operation, summary in data["latency_ms"].items():
        for key in ("p50", "p95", "p99"):
            lines.append(
                f'repomind_latency_ms{{operation="{operation}",percentile="{key}"}} {summary[key]}'
            )
    for failure, value in data["failures"].items():
        lines.append(f'repomind_failures{{reason="{failure}"}} {value}')
    return "\n".join(lines) + "\n"


def _ratio(value: float | None) -> str:
    return "—" if value is None else f"{100 * value:.1f}%"


def _usd(value: int) -> str:
    return f"\u0024{value / 1000000:.6f}"


def dashboard(data: Data) -> str:
    c, r, s, q, b = (data[key] for key in ("counts", "ratios", "snapshots", "queue", "spend"))
    cards = (
        ("В очереди", q["pending"], f"Исполняются {q['running']}, ждут сборку {q['waiting']}"),
        ("Возраст старейшего", f"{q['oldest_seconds']:.1f} с", f"Зависли {q['stalled']}"),
        (
            "Частичные снимки",
            _ratio(s["ratio"]),
            f"{s['partial']} из {s['published']} опубликованных",
        ),
        (
            "Расход суток UTC",
            _ratio(b["ratio"]),
            f"{_usd(b['charged'])} списано, {_usd(b['reserved'])} в резерве",
        ),
        (
            "Технические сбои",
            _ratio(r["technical"]),
            f"{c['technical']} из {c['operations']} операций",
        ),
        ("Пустая выдача", _ratio(r["empty"]), f"{c['empty']} из {c['searches']} поисков"),
        (
            "Мало доказательств",
            _ratio(r["refusals"]),
            f"{c['refusals']} из {c['completed']} ответов",
        ),
        (
            "Попытки исправления",
            _ratio(r["corrections"]),
            f"{c['corrections']} из {c['attempts']} разборов",
        ),
    )
    grid = "".join(
        f"<article>{title}<b>{number}</b><small>{details}</small></article>"
        for title, number, details in cards
    )
    alarms = "".join(f'<p class="alarm">{ALERTS[key]}</p>' for key in data["alerts"])
    durations = "".join(
        f"<tr><td>{escape(name)}</td><td>{values['n']}</td><td>{values['p50']}</td><td>{values['p95']}</td><td>{values['p99']}</td></tr>"
        for name, values in data["latency_ms"].items()
    )
    problems = "".join(
        f"<tr><td>{escape(name)}</td><td>{value}</td></tr>"
        for name, value in data["failures"].items()
    )
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RepoMind · Состояние сервиса</title>
<style>
*{{box-sizing:border-box}}body{{margin:3vw auto;padding:16px;max-width:1180px;background:#f3f6f5;color:#182d2d;font:16px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}}
header{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap}}h1{{font-size:clamp(24px,3vw,34px);letter-spacing:-.04em}}
h2{{margin:30px 0 8px;font-size:20px}}section{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:12px}}
article,table,.alarm{{padding:16px;border:1px solid #d5e0dc;background:white;border-radius:12px}}b{{display:block;font-size:30px;color:#075e4b}}small,time{{color:#385653}}
table{{width:100%;text-align:right;padding:8px}}th,td{{padding:.5em;overflow-wrap:anywhere}}th:first-child,td:first-child{{text-align:left}}td{{border-top:1px solid #e8eded}}
.alarm{{color:#842618;background:#ffe8de;border-color:#ffc6b4}}@media(max-width:600px){{table{{font-size:13px}}td,th{{padding:4px}}}}
</style>
<header><h1>RepoMind · Состояние сервиса</h1><time>{escape(data["time"])}</time></header>
{alarms}<section>{grid}</section>
<h2>За последние 15 минут</h2>
<p>Вызовы модели {c["generations"]} · Дополнительные вызовы {c["additional_calls"]} · Повторы заданий {c["retries"]} · Инструменты {c["tools"]} · Уточнения {c["clarifications"]}</p>
<p>Токены на входе {c["input_tokens"]}, из кеша {c["cached_tokens"]}, на выходе {c["output_tokens"]}. Расход на генерацию {_usd(c["microdollars"])}. Суточный лимит {_usd(b["limit"]) if b["limit"] else "отключён"}. Ожидают сверки {b["unknown"]}.</p>
<h2>Задержки, мс</h2><table><thead><tr><th>Операция</th><th>N</th><th>p50</th><th>p95</th><th>p99</th></tr></thead><tbody>
{durations or '<tr><td colspan="5">Нет наблюдений</td></tr>'}</tbody></table>
<h2>Сбои по стадиям</h2><table><thead><tr><th>Операция · стадия · причина</th><th>Всего</th></tr></thead>
<tbody>{problems or '<tr><td colspan="2">Нет сбоев</td></tr>'}</tbody></table>
<p><small>Длительность заданий включает ожидание в очереди. Уведомления учитывают долю технических ошибок среди выполненных операций. Прочерк означает отсутствие знаменателя.</small></p></html>"""


def watch(db: Database) -> None:
    active: set[str] = set()
    while True:
        try:
            snapshot = report(db)
            current = set(snapshot["alerts"])
            for name in sorted(current - active):
                log.warning("alert.firing", extra={"code": name, "counts": snapshot["counts"]})
            for name in sorted(active - current):
                log.info("alert.resolved", extra={"code": name})
            active = current
        except Exception as exc:
            log.error("monitor.unavailable", extra={"exception_type": type(exc).__name__})
        time.sleep(30)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--html", type=Path, help="Write an aggregate standalone dashboard")
    mode.add_argument("--watch", action="store_true", help="Log alert transitions every 30 seconds")
    args = parser.parse_args()
    db = Database(Settings())
    try:
        if args.watch:
            configure(db.settings, "ops")
            watch(db)
        elif args.html:
            args.html.write_text(dashboard(report(db)), encoding="utf-8")
        else:
            sys.stdout.write(json.dumps(report(db), indent=2) + "\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
