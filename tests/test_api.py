from datetime import date

from fastapi.testclient import TestClient

from sla import service
from sla.api import create_app
from sla.repository import InMemoryRepository
from sla.settings import Settings
from helpers import NOW, ZONES, row

KEY = {"X-API-Key": "test-key-1c"}
SETTINGS = Settings(report_now=NOW.isoformat(), api_keys="1c:test-key-1c,operator:test-key-op")


def post(c, body, headers=KEY):
    return c.post("/api/orders", headers=headers, json=body)


def make_client():
    repo = InMemoryRepository(ZONES.values(), holidays=[date(2026, 11, 4)])
    service.ingest([(2, row(order_no="A1")), (3, row(order_no="A2", delivered_at="2026-11-02 15:00"))], repo, NOW)
    service.recompute(repo, NOW)
    return TestClient(create_app(lambda: repo, SETTINGS)), repo


def test_summary():
    c, _ = make_client()
    body = c.get("/api/summary").json()
    assert (body["counted"], body["on_time"], body["sla_pct"], body["target"]) == (2, 1, 50.0, 95.0)


def test_filter_by_zone_and_period():
    c, _ = make_client()
    assert c.get("/api/summary?zone=OBL").json()["total"] == 0
    assert c.get("/api/daily?from=2026-11-02&to=2026-11-02").json()[0]["day"] == "2026-11-02"
    assert c.get("/api/summary?from=2026-11-03&to=2026-11-02").status_code == 422


def test_post_order_in_russian_values():
    c, repo = make_client()
    r = post(c, {"order_no": "A3", "channel": "телефон", "zone": "OBL", "tariff": "стандарт",
                 "created_at": "2026-11-05T09:00", "status": "в пути"})
    assert r.status_code == 201
    assert r.json()["deadline"] == "2026-11-10T21:00:00" and r.json()["outcome"] == "in_progress"
    assert len(repo.orders()) == 3


def test_post_invalid_order_gives_reason():
    c, _ = make_client()
    r = post(c, {"order_no": "A4", "channel": "сайт", "zone": "CTR", "tariff": "экспресс",
                 "created_at": "2026-11-05T09:00", "delivered_at": "2026-11-05T08:00",
                 "status": "доставлен"})
    assert r.status_code == 422 and r.json()["detail"] == "доставка раньше создания"


def test_post_malformed_body_gives_422():
    c, _ = make_client()
    assert c.post("/api/orders", headers=KEY, json={"order_no": "A5", "created_at": "вчера"}).status_code == 422


def test_late_and_by_zone():
    c, _ = make_client()
    assert c.get("/api/late").json()[0]["order_no"] == "A2"
    assert c.get("/api/by-zone").json()[0]["zone"] == "CTR"


def test_dashboard_takes_filters_from_url():
    c, _ = make_client()
    page = c.get("/?from=2026-11-02&to=2026-11-06&zone=OBL").text
    assert 'value="2026-11-02"' in page and 'value="2026-11-06"' in page
    assert '<option value="OBL" selected>' in page and '<option value="CTR">' in page


def test_dashboard_page_and_static():
    c, _ = make_client()
    page = c.get("/")
    assert page.status_code == 200 and "SLA доставки" in page.text and "CTR — Центральный район" in page.text
    assert c.get("/static/chart.umd.min.js").status_code == 200


def test_orders_list_for_1c():
    c, _ = make_client()
    rows = {r["order_no"]: r for r in c.get("/api/orders").json()}
    assert set(rows) == {"A1", "A2"}
    a2 = rows["A2"]
    assert (a2["channel"], a2["zone"], a2["status"]) == ("site", "CTR", "delivered")
    assert a2["created_at"] == "2026-11-02T10:00:00" and a2["reschedule_to"] is None
    assert a2["deadline"] == "2026-11-02T13:00:00" and a2["outcome"] == "late"


ORDER = {"order_no": "A9", "channel": "сайт", "zone": "CTR", "tariff": "экспресс", "created_at": "2026-11-05T09:00",
         "status": "доставлен", "delivered_at": "2026-11-05T11:00"}


def test_post_without_key_is_refused_and_changes_nothing():
    c, repo = make_client()
    assert c.post("/api/orders", json=ORDER).status_code == 401
    assert c.post("/api/orders", headers={"X-API-Key": "wrong-key"}, json=ORDER).status_code == 401
    assert len(repo.orders()) == 2


def test_key_from_review_cannot_rewrite_outcome_without_key():
    """Из отзыва: повторная отправка с тем же номером меняла «вовремя» на «просрочен». Без ключа - нельзя."""
    c, repo = make_client()
    late = dict(ORDER, order_no="A1", delivered_at="2026-11-05T20:00")
    assert c.post("/api/orders", json=late).status_code == 401
    assert next(r for r in repo.results() if r.order_no == "A1").outcome == "on_time"


def test_post_closed_when_keys_not_configured():
    repo = make_client()[1]
    c = TestClient(create_app(lambda: repo, Settings(report_now=NOW.isoformat())))
    assert c.post("/api/orders", headers=KEY, json=ORDER).status_code == 503


def test_reschedule_records_client_and_time():
    c, repo = make_client()
    body = dict(ORDER, status="в пути", delivered_at=None, reschedule_to="2026-11-06T12:00")
    assert c.post("/api/orders", headers={"X-API-Key": "test-key-op"}, json=body).status_code == 201
    o = repo.find_orders(["A9"])["A9"]
    assert (o.rescheduled_by, o.rescheduled_at) == ("operator", NOW)


def test_reschedule_too_far_is_rejected():
    c, _ = make_client()
    body = dict(ORDER, status="в пути", delivered_at=None, reschedule_to="2030-01-01T12:00")
    r = c.post("/api/orders", headers=KEY, json=body)
    assert r.status_code == 422 and r.json()["detail"] == "перенос более чем на 14 дней после создания"


def test_orders_are_paged_with_total_header():
    c, _ = make_client()
    r = c.get("/api/orders?limit=1&offset=1")
    assert r.headers["x-total-count"] == "2" and [x["order_no"] for x in r.json()] == ["A2"]
    assert r.json()[0]["outcome"] == "late"
    assert c.get("/api/orders?limit=0").status_code == 422


def test_post_updates_only_its_summary_row():
    c, repo = make_client()
    before = {(row["day"], row["zone"]): row["total"] for row in repo.daily()}
    assert c.post("/api/orders", headers=KEY, json=ORDER).status_code == 201
    after = {(row["day"], row["zone"]): row["total"] for row in repo.daily()}
    assert after == {**before, (date(2026, 11, 5), "CTR"): 1}


def test_recompute_requires_key():
    c, _ = make_client()
    assert c.post("/api/recompute").status_code == 401
    assert c.post("/api/recompute", headers={"X-API-Key": "wrong-key"}).status_code == 401
    r = c.post("/api/recompute", headers=KEY)
    assert r.status_code == 200 and r.json()["rows"] == 1
