"""Уровень 3: настоящая MySQL. Пропускаются, если не задано RUN_DB_TESTS=1.
Каждый тест работает в отдельной базе sla_test, которая создаётся заново."""
import os
from datetime import date, datetime
from pathlib import Path

import pytest

from sla import service
from sla.domain import Zone
from sla.repository import MysqlRepository, connect_mysql
from sla.settings import Settings
from helpers import NOW, row

pytestmark = pytest.mark.skipif(not os.getenv("RUN_DB_TESTS"), reason="нужна база: RUN_DB_TESTS=1")
SCHEMA = (Path(__file__).resolve().parent.parent / "db" / "init.sql").read_text(encoding="utf-8")


@pytest.fixture
def repo():
    base = Settings.from_env()
    admin = connect_mysql(base, attempts=10)
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS sla_test")
        cur.execute("CREATE DATABASE sla_test CHARACTER SET utf8mb4")
    admin.close()
    conn = connect_mysql(Settings(**{**base.__dict__, "db_name": "sla_test"}))
    r = MysqlRepository(conn)
    r.apply_schema(SCHEMA)
    yield r
    conn.close()


def test_schema_is_idempotent_and_seeded(repo):
    repo.apply_schema(SCHEMA)
    assert sorted(repo.zones()) == ["CTR", "LEN", "MOS", "OBL", "PRG"]
    assert date(2026, 11, 4) in repo.holidays()


def test_zone_upsert_by_code(repo):
    added, updated = repo.upsert_zones([Zone("ZEL", "Зеленоградск", 8, 2), Zone("PRG", "Пригород (до 15 км)", 6, 2),
                                        Zone("CTR", "Центральный район", 3, 1)])
    assert (added, updated) == (1, 1)
    assert repo.zones()["PRG"].name == "Пригород (до 15 км)"


def test_ingest_recompute_and_reports(repo):
    rep = service.ingest([(2, row(order_no="A1")), (3, row(order_no="A2", delivered_at="2026-11-02 15:00")),
                          (4, row(order_no="A3", zone="ZZZ"))], repo, NOW, source="test")
    assert (rep.accepted, len(rep.rejected)) == (2, 1)
    service.recompute(repo, NOW)
    daily = repo.daily()
    assert daily[0]["zone"] == "CTR" and daily[0]["sla_pct"] == 50.0
    assert repo.late_orders()[0]["order_no"] == "A2"
    assert repo.rejected()[0]["reason"] == "неизвестная зона: ZZZ"


def test_reimport_does_not_duplicate(repo):
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at=""))], repo, NOW)
    rep = service.ingest([(2, row(order_no="A1"))], repo, NOW)
    assert (rep.added, rep.updated) == (0, 1)
    orders = repo.orders()
    assert len(orders) == 1 and orders[0].delivered_at == datetime(2026, 11, 2, 12, 0)


def test_cyrillic_is_stored(repo):
    service.ingest([(7, row(order_no="A1", zone="ZZZ"))], repo, NOW, source="реестр_доставок.csv")
    assert "неизвестная зона" in repo.rejected()[0]["reason"]


def test_period_filter_in_sql(repo):
    later = row(order_no="B1", created_at="2026-11-05 09:00", delivered_at="2026-11-05 10:00")
    service.ingest([(2, row(order_no="A1")), (3, later)], repo, NOW)
    service.recompute(repo, NOW)
    assert [r.order_no for r in repo.results(date_from=date(2026, 11, 5))] == ["B1"]
    assert [r.order_no for r in repo.results(date_to=date(2026, 11, 2))] == ["A1"]


def test_holidays_2027_and_working_saturday_seeded(repo):
    assert date(2027, 1, 1) in repo.holidays() and date(2027, 12, 31) in repo.holidays()
    assert repo.working_weekends() == frozenset({date(2027, 2, 20)})


def test_old_database_gets_reschedule_columns(repo):
    """База, созданная до появления колонок переноса, дополняется ими при init без потери данных."""
    service.ingest([(2, row(order_no="A1"))], repo, NOW)
    with repo.conn.cursor() as cur:
        cur.execute("ALTER TABLE orders DROP COLUMN rescheduled_by, DROP COLUMN rescheduled_at")
    repo.conn.commit()
    repo.apply_schema(SCHEMA)
    assert [o.order_no for o in repo.orders()] == ["A1"] and repo.orders()[0].rescheduled_by is None


def test_reschedule_who_and_when_are_stored(repo):
    service.ingest([(2, row(order_no="A1", status="in_transit", delivered_at="",
                            reschedule_to="2026-11-09 12:00"))], repo, NOW, actor="1c")
    o = repo.find_orders(["A1", "НЕТ"])["A1"]
    assert (o.rescheduled_by, o.rescheduled_at) == ("1c", NOW)


def test_orders_page_and_partial_recompute(repo):
    service.ingest([(2, row(order_no="A1")), (3, row(order_no="A2", delivered_at="2026-11-02 15:00"))], repo, NOW)
    service.recompute(repo, NOW)
    service.ingest([(2, row(order_no="A2", created_at="2026-11-05 09:00", delivered_at="2026-11-05 10:00"))],
                   repo, NOW)
    service.recompute_orders(repo, NOW, ["A2"])
    page, total = repo.orders_page(1, 1)
    assert total == 2 and page[0][0].order_no == "A2" and page[0][2] == "on_time"
    assert [(row["day"], row["total"]) for row in repo.daily()] == [(date(2026, 11, 2), 1), (date(2026, 11, 5), 1)]
