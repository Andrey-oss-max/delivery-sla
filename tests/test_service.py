from datetime import date

from sla import service
from sla.domain import LATE, ON_TIME
from sla.repository import InMemoryRepository
from helpers import NOW, ZONES, row


def repo():
    return InMemoryRepository(ZONES.values(), holidays=[date(2026, 11, 4)])


def test_ingest_splits_good_and_bad_rows():
    r = repo()
    rep = service.ingest([(2, row(order_no="A1")), (3, row(order_no="A2", zone="ZZZ"))], r, NOW, source="t")
    assert (rep.accepted, rep.added, len(rep.rejected)) == (1, 1, 1)
    assert r.rejected()[0]["reason"] == "неизвестная зона: ZZZ"
    assert r.rejected()[0]["line_no"] == 3


def test_duplicate_in_one_batch_is_rejected():
    rep = service.ingest([(2, row(order_no="A1")), (3, row(order_no="A1"))], repo(), NOW)
    assert rep.accepted == 1
    assert rep.rejected[0][3] == "повтор номера заказа A1 (впервые в строке 2)"


def test_reimport_updates_instead_of_duplicating():
    r = repo()
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at=""))], r, NOW)
    rep = service.ingest([(2, row(order_no="A1"))], r, NOW)
    assert (rep.added, rep.updated) == (0, 1)
    assert len(r.orders()) == 1 and r.orders()[0].status == "delivered"


def test_recompute_builds_results_and_daily_summary():
    r = repo()
    service.ingest([(2, row(order_no="A1")),
                    (3, row(order_no="A2", delivered_at="2026-11-02 13:30")),
                    (4, row(order_no="A3", zone="OBL", tariff="standard", created_at="2026-10-30 12:00",
                            delivered_at="2026-11-05 20:00"))], r, NOW)
    daily = service.recompute(r, NOW)
    outcomes = {x.order_no: x.outcome for x in r.results()}
    assert outcomes == {"A1": ON_TIME, "A2": LATE, "A3": ON_TIME}
    assert daily[(date(2026, 11, 2), "CTR")].sla_pct == 50.0
    assert r.daily(zone="OBL")[0]["day"] == date(2026, 11, 5)


def test_custom_rule_can_be_injected():
    def strict(row_, zones, now):
        return None, ["правило отключено"]
    rep = service.ingest([(2, row())], repo(), NOW, validate=strict)
    assert rep.accepted == 0 and rep.rejected[0][3] == "правило отключено"


def test_late_orders_sorted_by_delay():
    r = repo()
    service.ingest([(2, row(order_no="A1", delivered_at="2026-11-02 14:00")),
                    (3, row(order_no="A2", delivered_at="2026-11-02 18:00"))], r, NOW)
    service.recompute(r, NOW)
    assert [x["order_no"] for x in r.late_orders()] == ["A2", "A1"]


def test_reschedule_marks_who_and_when():
    r = repo()
    later = NOW.replace(hour=19)
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at="",
                            reschedule_to="2026-11-09 12:00"))], r, NOW, actor="1c")
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at="",
                            reschedule_to="2026-11-09 12:00"))], r, later, actor="operator")
    o = r.find_orders(["A1"])["A1"]
    assert (o.rescheduled_by, o.rescheduled_at) == ("1c", NOW)      # тот же перенос - отметка не меняется
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at="",
                            reschedule_to="2026-11-10 12:00"))], r, later, actor="operator")
    o = r.find_orders(["A1"])["A1"]
    assert (o.rescheduled_by, o.rescheduled_at) == ("operator", later)
    service.ingest([(2, row(order_no="A1"))], r, later, actor="operator")
    assert r.find_orders(["A1"])["A1"].rescheduled_by is None       # перенос снят


def test_file_import_records_source_as_who():
    r = repo()
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at="",
                            reschedule_to="2026-11-09 12:00"))], r, NOW, source="reestr.csv", kind="registry")
    assert r.find_orders(["A1"])["A1"].rescheduled_by == "reestr.csv"


def test_partial_recompute_matches_full_recompute():
    """Пересчёт одного заказа даёт ту же сводку, что и пересчёт всей базы, - в том числе при смене дня заказа."""
    rows = [(i, row(order_no=f"A{i}", created_at=f"2026-11-0{2 + i % 3} 10:00",
                    delivered_at=f"2026-11-0{2 + i % 3} 1{i % 6}:00")) for i in range(2, 9)]
    a, b = repo(), repo()
    for r in (a, b):
        service.ingest(rows, r, NOW)
        service.recompute(r, NOW)
    moved = [(2, row(order_no="A3", created_at="2026-11-05 10:00", delivered_at="2026-11-05 17:00"))]
    service.ingest(moved, a, NOW)
    service.recompute_orders(a, NOW, ["A3"])
    service.ingest(moved, b, NOW)
    service.recompute(b, NOW)
    assert a.daily() == b.daily()
    assert sorted(a.results(), key=lambda x: x.order_no) == sorted(b.results(), key=lambda x: x.order_no)
