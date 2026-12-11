"""Сценарии конвейера: приём строк заказов (проверка -> запись) и пересчёт SLA с агрегацией.
Хранилище, календарь и время передаются параметрами."""
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime

from .calendar import WorkCalendar
from .metrics import by_day_zone, evaluate
from .rules import validate_row

log = logging.getLogger(__name__)


@dataclass
class IngestReport:
    accepted: int = 0
    added: int = 0
    updated: int = 0
    rejected: list = field(default_factory=list)   # (номер строки, номер заказа, исходная строка, причина)


def raw_line(row: dict) -> str:
    return ";".join(str(v or "") for v in row.values())


def mark_reschedule(order, old, now: datetime, actor: str):
    """Кто и когда перенёс срок: при новом или изменённом переносе - сейчас и этот клиент,
    при том же переносе - прежние отметки, без переноса - пусто."""
    if order.reschedule_to is None:
        return replace(order, rescheduled_at=None, rescheduled_by=None)
    if old is not None and old.reschedule_to == order.reschedule_to:
        return replace(order, rescheduled_at=old.rescheduled_at, rescheduled_by=old.rescheduled_by)
    return replace(order, rescheduled_at=now, rescheduled_by=actor[:64])


def ingest(rows, repo, now: datetime, source: str = "api", kind: str = "api",
           validate=validate_row, actor: str = None) -> IngestReport:
    """rows: список (номер строки, словарь полей). Повтор номера заказа в одном пакете отклоняется.
    actor - кто передал данные (клиент API); по умолчанию - источник пакета."""
    zones = repo.zones()
    batch = repo.start_batch(source, kind)
    report = IngestReport()
    good, first_line = [], {}
    for line_no, row in rows:
        order, errors = validate(row, zones, now)
        if order is not None and order.order_no in first_line:
            errors = [f"повтор номера заказа {order.order_no} (впервые в строке {first_line[order.order_no]})"]
            order = None
        if errors:
            report.rejected.append((line_no, (row.get("order_no") or "").strip(), raw_line(row), "; ".join(errors)))
            continue
        first_line[order.order_no] = line_no
        good.append(order)
    old = repo.find_orders([o.order_no for o in good])
    good = [mark_reschedule(o, old.get(o.order_no), now, actor or source) for o in good]
    report.added, report.updated = repo.upsert_orders(good, batch)
    report.accepted = len(good)
    repo.add_rejected(batch, report.rejected)
    repo.finish_batch(batch, report.accepted, len(report.rejected))
    log.info("пакет %s (%s): принято %d (новых %d, обновлено %d), отклонено %d",
             batch, source, report.accepted, report.added, report.updated, len(report.rejected))
    return report


def work_calendar(repo) -> WorkCalendar:
    return WorkCalendar(holidays=repo.holidays(), workdays=repo.working_weekends())


def recompute(repo, now: datetime, calendar: WorkCalendar = None) -> dict:
    """Шаг агрегации: исход SLA по каждому заказу и сводка по дням и зонам. Возвращает сводку."""
    calendar = calendar or work_calendar(repo)
    zones = repo.zones()
    results = [evaluate(o, zones[o.zone], calendar, now) for o in repo.orders()]
    daily = by_day_zone(results)
    repo.save_results(results)
    repo.save_daily(daily)
    log.info("пересчёт SLA на %s: заказов %d, строк сводки %d", now.strftime("%Y-%m-%d %H:%M"),
             len(results), len(daily))
    return daily


def recompute_orders(repo, now: datetime, order_nos, calendar: WorkCalendar = None) -> list:
    """Пересчёт только указанных заказов и тех строк сводки (день, зона), которых они касаются, -
    вместо пересчёта всей базы после каждого заказа из API. Возвращает результаты этих заказов."""
    calendar = calendar or work_calendar(repo)
    zones = repo.zones()
    orders = repo.find_orders(order_nos)
    affected = {(r.day, r.zone) for r in repo.results_for(order_nos)}   # где заказ был раньше
    results = [evaluate(o, zones[o.zone], calendar, now) for o in orders.values()]
    repo.save_results(results, replace=False)
    affected |= {(r.day, r.zone) for r in results}
    daily = {}
    for day, zone in affected:
        daily.update(by_day_zone(repo.results(day, day, zone)))
    repo.save_daily(daily, keys=affected)
    return results
