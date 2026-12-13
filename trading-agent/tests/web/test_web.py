"""The web app (X5): login, sessions, lockout, every page with data, the confirmed actions,
the security headers, and the hub's live snapshot. All with a test client; no browser."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from starlette.testclient import TestClient

from papertrader.b.models import IntradayPlan, PostMortem
from papertrader.c.models import BacktestRun, Order, Plan
from papertrader.config import Settings
from papertrader.db import models as m
from papertrader.db.provision import provision
from papertrader.db.session import make_session_factory, make_system_engine
from papertrader.db.state import TRADING_PAUSED_KEY, get_state, set_state
from papertrader.experiment.measure import set_start
from papertrader.ingest.timeutil import at_new_york
from papertrader.trading import control
from papertrader.trading.broker import Account, Position
from papertrader.web import actions, auth, live
from papertrader.web.app import _safe_next, create_app

from ..conftest import PROJECT_ROOT
from ..dashboard.test_dashboard import seed
from ..ingest.helpers import shipped_config
from ..trading.helpers import MONDAY

CFG = shipped_config()
PASSWORD = "correct horse battery staple"
NOW = at_new_york(MONDAY, time(9, 0))  # before B's planned trade and A's 09:35 orders
FOLDER = PROJECT_ROOT / "config"


@dataclass
class Clock:
    at: datetime = NOW

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def systems(engine: Engine, database_url: str) -> Iterator[dict[str, Engine]]:
    out = {"A": engine}
    for name in ("B", "C"):
        out[name] = make_system_engine(database_url, name)
        provision(out[name], name)
    yield out
    for name in ("B", "C"):
        out[name].dispose()


def settings_for(database_url: str, tmp_path: Path) -> Settings:
    return Settings(database_url=database_url, data_dir=tmp_path / "data")


def make_client(
    database_url: str, tmp_path: Path, clock: Clock | None = None, *, password: bool = True
) -> TestClient:
    settings = settings_for(database_url, tmp_path)
    if password:
        auth.set_password(auth.auth_path(settings.data_dir), PASSWORD, 16, NOW)
    app = create_app(settings, CFG, folder=FOLDER, now=clock or Clock())
    return TestClient(app, base_url="https://localhost")


def log_in(client: TestClient) -> None:
    response = client.post(
        "/login", data={"password": PASSWORD, "next": "/"}, follow_redirects=False
    )
    assert response.status_code == 303, response.text


def csrf(client: TestClient, path: str = "/settings") -> str:
    found = re.search(r'name="csrf" value="([0-9a-f]+)"', client.get(path).text)
    assert found, "no CSRF token on the page"
    return found.group(1)


# --------------------------------------------------------------------------- auth, unit by unit


def test_passwords_sessions_and_csrf(tmp_path: Path) -> None:
    path = tmp_path / "web_auth.json"
    with pytest.raises(auth.PasswordError, match="at least 16"):
        auth.set_password(path, "short", 16, NOW)
    with pytest.raises(auth.PasswordError, match="too few different"):
        auth.set_password(path, "a" * 20, 16, NOW)
    record = auth.set_password(path, PASSWORD, 16, NOW)
    assert PASSWORD not in path.read_text() and (path.stat().st_mode & 0o777) == 0o600
    assert auth.check_password(record, PASSWORD) and not auth.check_password(record, PASSWORD + "!")

    token = auth.make_session(record, NOW, days=30)
    assert auth.valid_session(record, token, NOW + timedelta(days=29))
    assert not auth.valid_session(record, token, NOW + timedelta(days=31))  # expired
    issued, expires, sig = token.split(".")
    assert not auth.valid_session(
        record, f"{issued}.{int(expires) + 999999}.{sig}", NOW
    )  # tampered
    assert not auth.valid_session(record, "garbage", NOW) and not auth.valid_session(
        None, token, NOW
    )
    assert auth.valid_csrf(record, token, auth.csrf_token(record, token))
    assert not auth.valid_csrf(record, token, "0" * 40) and not auth.valid_csrf(record, None, "x")

    fresh = auth.logout_everywhere(path)  # a new secret: old sessions stop working
    assert fresh is not None and not auth.valid_session(fresh, token, NOW)
    assert auth.check_password(fresh, PASSWORD)  # the password is unchanged


def test_the_lockout_grows_and_resets() -> None:
    lock = auth.Lockout(after=5, max_minutes=60)
    assert [lock.failed(NOW) for _ in range(4)] == [0, 0, 0, 0]
    assert lock.failed(NOW) == 60  # 5th wrong password: 1 minute
    assert lock.seconds_left(NOW) > 0 and lock.seconds_left(NOW + timedelta(minutes=2)) == 0
    assert lock.failed(NOW) == 120 and lock.failed(NOW) == 240  # then 2, 4 ... minutes
    for _ in range(10):
        lock.failed(NOW)
    assert lock.failed(NOW) == 3600  # never more than the maximum
    lock.succeeded()
    assert lock.failures == 0 and lock.seconds_left(NOW) == 0


def test_after_login_only_this_site() -> None:
    assert _safe_next("/trades") == "/trades"
    for bad in ("//evil.example", "https://evil.example", "/\\evil", "evil", "/\nx"):
        assert _safe_next(bad) == "/"


# --------------------------------------------------------------------------- login


def test_nothing_is_visible_without_logging_in(
    engine: Engine, database_url: str, tmp_path: Path
) -> None:
    client = make_client(database_url, tmp_path)
    for path in ("/", "/compare", "/trades", "/planned", "/c", "/decisions", "/news", "/postmortems",
                 "/agents", "/model", "/costs", "/jobs", "/settings", "/more", "/day", "/d", "/confirm?a=pause&s=A"):  # fmt: skip
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"].startswith("/login"), (
            path
        )
    assert (
        client.post(
            "/action", data={"a": "pause", "s": "A", "confirm": "yes"}, follow_redirects=False
        ).status_code
        == 303
    )
    for public in ("/login", "/healthz", "/manifest.webmanifest", "/sw.js", "/offline", "/static/app.css",
                   "/static/icons/apple-touch-icon.png"):  # fmt: skip
        assert client.get(public).status_code == 200, public


def test_without_a_password_the_login_explains_how_to_set_one(
    engine: Engine, database_url: str, tmp_path: Path
) -> None:
    client = make_client(database_url, tmp_path, password=False)
    page = client.get("/login").text
    assert "papertrader web set-password" in page and 'type="password"' not in page
    assert client.post("/login", data={"password": PASSWORD}).status_code == 200
    assert auth.COOKIE not in client.cookies


def test_wrong_passwords_lock_the_login_and_alert(engine: Engine, database_url: str, tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr("papertrader.web.app.asyncio.sleep", _no_sleep)
    clock = Clock()
    client = make_client(database_url, tmp_path, clock)
    for _ in range(4):
        assert client.post("/login", data={"password": "wrong wrong wrong!"}).status_code == 401
    locked = client.post("/login", data={"password": "wrong wrong wrong!"})
    assert locked.status_code == 401 and "locked for 1 minute" in locked.text
    assert (
        client.post("/login", data={"password": PASSWORD}).status_code == 429
    )  # even the right one
    clock.at = NOW + timedelta(minutes=2)
    log_in(client)
    with make_session_factory(engine)() as session:
        alert = session.scalars(select(m.Notification).where(m.Notification.kind == "alert")).all()
    assert any("5 wrong passwords" in n.text for n in alert)
    events = [e["event"] for e in actions.recent(tmp_path / "data")]
    assert events[0] == "login" and events.count("login_failed") == 5 and "login_locked" in events


async def _no_sleep(_seconds: float) -> None:
    return None


def test_login_sets_a_safe_cookie_and_logout_clears_it(
    engine: Engine, database_url: str, tmp_path: Path
) -> None:
    client = make_client(database_url, tmp_path)
    response = client.post(
        "/login", data={"password": PASSWORD, "next": "/trades"}, follow_redirects=False
    )
    assert response.headers["location"] == "/trades"
    cookie = response.headers["set-cookie"].lower()
    assert all(flag in cookie for flag in ("httponly", "secure", "samesite=lax", "max-age=2592000"))
    assert client.get("/", follow_redirects=False).status_code == 200
    client.post("/logout", data={"csrf": csrf(client)}, follow_redirects=False)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_forms_from_another_site_are_refused(
    engine: Engine, database_url: str, tmp_path: Path
) -> None:
    client = make_client(database_url, tmp_path)
    response = client.post(
        "/login", data={"password": PASSWORD}, headers={"origin": "https://evil.example"}
    )
    assert response.status_code == 403


# --------------------------------------------------------------------------- the pages, with data


def seed_all(systems: dict[str, Engine]) -> None:
    a, b, c = systems["A"], systems["B"], systems["C"]
    seed(
        a
    )  # a week of A: snapshots, trades (AAPL open), a decision with reports, scores, spend, jobs
    seed(b)
    at = NOW - timedelta(minutes=1)
    with make_session_factory(a)() as session:
        report = session.scalars(
            select(m.AgentReport).where(m.AgentReport.ticker == "AAPL")
        ).first()
        assert report is not None
        report.evidence = [{"claim": "Revenue beat", "source_id": "news:1", "url": "https://example.com/n1"},
                           {"claim": "Odd link", "source_id": "x:2", "url": "javascript:alert(1)"}]  # fmt: skip
        for i, url in enumerate(("https://example.com/aapl", "javascript:alert(2)")):
            news = m.NewsItem(source="alpaca", source_item_id=f"n{i}", headline=f"Apple headline {i}", summary="sum",
                              url=url, published_at=NOW - timedelta(hours=2 + i), available_at=NOW - timedelta(hours=2 + i),
                              content_hash=f"h{i}")  # fmt: skip
            news.tickers.append(m.NewsTicker(ticker="AAPL"))
            session.add(news)
        for i in range(6):
            day = MONDAY - timedelta(days=7 - i)
            session.add(m.PriceBar(ticker="SPY", timeframe="1Day", ts=at_new_york(day, time(9, 30)), open=600, high=601,
                                   low=599, close=600 + i, volume=1, available_at=at_new_york(day, time(16, 0))))  # fmt: skip
        set_state(
            session,
            live.LIVE_KEY,
            _snapshot(at, 101_900, 101_000, {"AAPL": (10, 200, 205)}, spy=606.0),
        )
        session.commit()
    set_start(a, MONDAY - timedelta(days=3), NOW)
    with make_session_factory(b)() as session:
        for status, ticker in (("planned", "NVDA"), ("shadow", "AMD")):
            session.add(IntradayPlan(day=MONDAY, created_at=at, mode="live" if status == "planned" else "shadow",
                                     status=status, ticker=ticker, rule="breakout", facts={}, price_at_decision=100,
                                     entry_low=99.5, entry_high=100.5, target_price=104, stop_price=98, size_pct=0.02,
                                     confidence=0.7, expected_hold_minutes=90, time_stop_at=NOW + timedelta(hours=3),
                                     place_after=NOW + timedelta(minutes=3), why="clean breakout on volume",
                                     invalidation="falls back under 99"))  # fmt: skip
        session.add(PostMortem(day=MONDAY - timedelta(days=3), created_at=at, kind="closed_trade", ticker="XOM",
                               period_start=MONDAY - timedelta(days=5), period_end=MONDAY - timedelta(days=3),
                               move_pct=0.06, move_vs_spy=0.05, what_b_did="bought", decision_quality="good",
                               outcome="good", causes=[{"cause": "oil rose", "likelihood": 0.6, "sources": ["news:7"]}],
                               lesson="energy follows oil", why_b_acted="strong report"))  # fmt: skip
        set_state(session, live.LIVE_KEY, _snapshot(at, 100_500, 100_000, {"AAPL": (10, 200, 205)}))
        session.commit()
    with make_session_factory(c)() as session:
        session.add(Plan(signal_day=MONDAY - timedelta(days=3), trade_day=MONDAY, status="planned", state="normal",
                         equity=25_000, drawdown=0.0, targets={"GLD": 0.2, "SPY": 0.15, "SGOV": 0.4},
                         shadow_targets={"GLD": 0.2, "SPY": 0.2, "SGOV": 0.35},
                         reasons={"GLD": "in: momentum +18.0%", "SPY": "in: momentum +12.0%"},
                         review={"SPY": {"verdict": "reduce", "reason": "Fed decision on Wednesday"}}))  # fmt: skip
        session.add(Order(kind="stop", ticker="GLD", side="sell", qty=10, stop_price=300.0, client_order_id="c-stop-1",
                          status="new"))  # fmt: skip
        session.add(Order(kind="rebalance", ticker="GLD", side="buy", qty=10, limit_price=376, client_order_id="c-1",
                          status="filled", filled_qty=10, filled_avg_price=375.0))  # fmt: skip
        session.add(BacktestRun(ran_at=NOW - timedelta(days=2), chosen={"top_n": 6}, verdict="C does NOT meet its target",
                                result={"c": {"in_sample": {"cagr": 0.035, "sharpe": 0.36, "max_drawdown": -0.123},
                                              "out_of_sample": {"cagr": 0.049, "sharpe": 0.39, "max_drawdown": -0.119}}}))  # fmt: skip
        set_state(session, live.LIVE_KEY, _snapshot(at, 25_100, 25_000, {"GLD": (10, 375, 380)}))
        session.commit()


def _snapshot(at: datetime, equity: float, last: float, positions: dict[str, tuple[float, float, float]],
              spy: float | None = None) -> dict[str, Any]:  # fmt: skip
    return {"at": at.isoformat(), "equity": equity, "last_equity": last, "cash": 1000.0, "spy": spy,
            "positions": [{"symbol": s, "qty": q, "avg_entry": e, "price": p} for s, (q, e, p) in positions.items()]}  # fmt: skip


def test_every_page_shows_the_three_systems(
    systems: dict[str, Engine], database_url: str, tmp_path: Path
) -> None:
    seed_all(systems)
    client = make_client(database_url, tmp_path)
    log_in(client)
    pages = {}
    for path in ("/", "/compare", "/trades", "/planned", "/c", "/decisions", "/decisions?s=B", "/news",
                 "/postmortems", "/agents", "/agents?s=B&w=30", "/model", "/costs", "/jobs?s=C&monitor=1",
                 "/settings", "/more", "/day", "/d"):  # fmt: skip
        response = client.get(path)
        assert response.status_code == 200, path
        assert "could not be built" not in response.text, (path, response.text[:2000])
        pages[path] = response.text
    today = pages["/"]
    assert "$101,900" in today and "live, 08:59" in today and "paused · testing" in today  # A, live
    assert "C · ETF trend portfolio" in today and "+0.17%" in today  # SPY today: 606 vs 605
    assert "+0.89%" in today and "+0.73%" in today  # A today: 101,900 / 101,000, and that minus SPY
    trades = pages["/trades"]
    assert (
        "AAPL" in trades and "+$50.00" in trades and "time left" in trades
    )  # live P&L on A's open trade
    assert "40% of the account" not in trades and "stop $300.00" in trades  # C's resting stop
    planned = pages["/planned"]
    assert (
        "today 09:35" in planned and "information only (A is frozen)" in planned
    )  # A's idea, no button
    assert (
        "/confirm?a=skip&amp;s=B&amp;t=NVDA" in planned and "t=AMD" not in planned
    )  # only live plans
    assert "Fed decision on Wednesday" in planned
    c_page = pages["/c"]
    assert "iShares Physical Gold ETC (SGLN)" in c_page and "C does NOT meet its target" in c_page
    news = pages["/news"]
    assert 'href="https://example.com/aapl"' in news and "javascript:" not in news
    decisions = pages["/decisions"]
    assert 'href="https://example.com/n1"' in decisions and "javascript:" not in decisions
    assert 'rel="noopener noreferrer"' in decisions
    assert "energy follows oil" in pages["/postmortems"]
    assert (
        "Pause C" in pages["/settings"] and "Resume A" in pages["/settings"]
    )  # A and B are paused in the seed
    assert "Return since the start, after costs" in pages["/compare"]
    chart = re.search(r'data-chart="([^"]+)"', pages["/compare"])
    assert chart is not None and json.loads(chart.group(1).replace("&#34;", '"'))["series"]
    for page in pages.values():
        assert database_url not in page and "secret" not in page.lower()


def test_pages_read_through_connections_that_refuse_writes(systems: dict[str, Engine], database_url: str,
                                                           tmp_path: Path) -> None:  # fmt: skip
    client = make_client(database_url, tmp_path)
    log_in(client)
    client.get("/")
    views = client.app.state.web.get_views()  # type: ignore[attr-defined]
    assert sorted(views) == ["A", "B", "C"]
    for view in views.values():
        with pytest.raises(Exception), view.engine.begin() as conn:  # noqa: B017 - SQLite and PostgreSQL differ
            conn.execute(text("UPDATE system_state SET key = key"))


# --------------------------------------------------------------------------- actions


def test_pause_needs_a_confirmation_a_token_and_is_logged(systems: dict[str, Engine], database_url: str,
                                                          tmp_path: Path) -> None:  # fmt: skip
    client = make_client(database_url, tmp_path)
    log_in(client)
    confirm = client.get("/confirm?a=pause&s=B")
    assert "Pause system B" in confirm.text and 'value="yes"' in confirm.text
    assert "frozen comparison" in client.get("/confirm?a=pause&s=A").text  # a warning for A
    assert client.get("/confirm?a=skip&s=A&t=AAPL").status_code == 400
    token = csrf(client, "/confirm?a=pause&s=B")
    refused = client.post(
        "/action", data={"a": "pause", "s": "B", "confirm": "yes", "csrf": "0" * 40}
    )
    assert refused.status_code == 403 and control.paused(make_session_factory(systems["B"])) is None
    cross = client.post("/action", data={"a": "pause", "s": "B", "confirm": "yes", "csrf": token},
                        headers={"origin": "https://evil.example"})  # fmt: skip
    assert cross.status_code == 403
    done = client.post(
        "/action",
        data={"a": "pause", "s": "B", "confirm": "yes", "csrf": token},
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == "/settings"
    with make_session_factory(systems["B"])() as session:
        assert (get_state(session, TRADING_PAUSED_KEY) or {})["reason"] == "paused from the web app"
        sent = session.scalars(select(m.Notification.text)).all()
    assert any("WEB APP · System B paused" in t for t in sent)
    assert "System B paused from the web app" in client.get("/settings").text  # the message, once
    log = actions.recent(tmp_path / "data")
    assert log[0]["event"] == "action" and log[0]["system"] == "B" and log[0]["action"] == "pause"
    resume = client.post("/action", data={"a": "resume", "s": "B", "confirm": "yes", "csrf": token})
    assert resume.status_code == 200 and control.paused(make_session_factory(systems["B"])) is None


def test_skip_cancels_bs_planned_trade(
    systems: dict[str, Engine], database_url: str, tmp_path: Path
) -> None:
    seed_all(systems)
    client = make_client(database_url, tmp_path)
    log_in(client)
    token = csrf(client, "/confirm?a=skip&s=B&t=NVDA")
    client.post(
        "/action", data={"a": "skip", "s": "B", "t": "NVDA", "confirm": "yes", "csrf": token}
    )
    with make_session_factory(systems["B"])() as session:
        plan = session.scalars(select(IntradayPlan).where(IntradayPlan.ticker == "NVDA")).one()
    assert plan.status == "skipped" and "skipped by you" in plan.note
    bad = client.post(
        "/action", data={"a": "skip", "s": "B", "t": "<script>", "confirm": "yes", "csrf": token}
    )
    assert bad.status_code == 400


# --------------------------------------------------------------------------- headers and hosts


def test_security_headers_and_unknown_hosts(
    engine: Engine, database_url: str, tmp_path: Path
) -> None:
    client = make_client(database_url, tmp_path)
    log_in(client)
    page = client.get("/")
    headers = page.headers
    assert "default-src 'self'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["x-frame-options"] == "DENY" and headers["cache-control"] == "no-store"
    assert (
        headers["referrer-policy"] == "same-origin"
        and "max-age" in headers["strict-transport-security"]
    )
    assert "public" in client.get("/static/app.js").headers["cache-control"]
    assert " style=" not in page.text and "<script>" not in page.text  # nothing inline (CSP)
    ts = TestClient(client.app, base_url="https://my-pc.tail1234.ts.net")
    assert ts.get("/healthz").status_code == 200
    evil = TestClient(client.app, base_url="https://evil.example")
    assert evil.get("/healthz").status_code == 400
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["display"] == "standalone" and any(
        i.get("purpose") == "maskable" for i in manifest["icons"]
    )


# --------------------------------------------------------------------------- the hub's live snapshot


class FakeAccountBroker:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def account(self) -> Account:
        if self.fail:
            raise ConnectionError("down")
        return Account(
            equity=25_500, last_equity=25_000, cash=500, status="ACTIVE", trading_blocked=False
        )

    def positions(self) -> list[Position]:
        return [Position("GLD", 10, 375, 3800, 380), Position("TLT", 0, 90, 0, 91)]

    def latest_prices(self, symbols: list[str]) -> dict[str, float]:
        return {"SPY": 610.0}


def test_the_hub_stores_live_numbers_for_the_web_app(systems: dict[str, Engine]) -> None:
    from papertrader.hub import SystemView

    views = {n: SystemView(n, CFG, e, make_session_factory(e)) for n, e in systems.items()}  # type: ignore[arg-type]
    brokers = {
        "A": lambda: FakeAccountBroker(fail=True),
        "B": lambda: None,
        "C": lambda: FakeAccountBroker(),
    }
    problems = live.write_all(views, brokers, NOW)
    assert problems == {"A": "ConnectionError"}  # one account failing does not stop the others
    snap = live.read(views["C"].sessions)
    assert (
        snap.equity == 25_500 and snap.spy == 610.0 and list(snap.positions) == ["GLD"]
    )  # empty ones dropped
    gld = snap.positions["GLD"]
    assert gld.pnl_usd == pytest.approx(50.0) and gld.pnl_pct == pytest.approx(380 / 375 - 1)
    assert snap.day_change_pct == pytest.approx(0.02) and snap.fresh(NOW + timedelta(minutes=10))
    assert not snap.fresh(NOW + timedelta(minutes=20))
    assert live.read(views["B"].sessions).at is None  # no broker, nothing stored


def test_the_web_app_holds_no_keys() -> None:
    """The web service in docker-compose.yml gets the database address only, never .env."""
    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    web = compose["services"]["web"]
    assert "env_file" not in web
    env = web.get("environment", {})
    assert not any(
        word in key for key in env for word in ("ALPACA", "ANTHROPIC", "TELEGRAM", "KEY", "TOKEN")
    )
    assert web["ports"] == ["127.0.0.1:8501:8501"]
    assert "dashboard" not in compose["services"]  # the web app replaced the Streamlit dashboard


def test_announced_orders_can_be_skipped_from_the_web_app(systems: dict[str, Engine], database_url: str,
                                                          tmp_path: Path) -> None:  # fmt: skip
    """X6: an order announced on Telegram shows on Planned with a Skip button."""
    from papertrader.config import WarningsConfig
    from papertrader.notify.warnings import SKIPPED, Gate, OrderWarning, Pending

    gate = Gate(make_session_factory(systems["C"]), WarningsConfig(), now=lambda: NOW)
    gate.warn(
        [Pending(ref="c:1:GLD:buy", side="BUY", ticker="GLD", source="rebalance")], early=False
    )
    client = make_client(database_url, tmp_path)
    log_in(client)
    with make_session_factory(systems["C"])() as session:
        warning_id = session.scalars(select(OrderWarning)).one().id
    assert f"/confirm?a=skiporder&amp;s=C&amp;t={warning_id}" in client.get("/planned").text
    assert client.get("/confirm?a=skiporder&s=A&t=1").status_code == 400  # A's are information only
    token = csrf(client, f"/confirm?a=skiporder&s=C&t={warning_id}")
    client.post(
        "/action",
        data={"a": "skiporder", "s": "C", "t": str(warning_id), "confirm": "yes", "csrf": token},
    )
    with make_session_factory(systems["C"])() as session:
        assert session.scalars(select(OrderWarning)).one().status == SKIPPED


def test_match_on_avanza_shows_only_cs_trades_in_sek(systems: dict[str, Engine], database_url: str,
                                                     tmp_path: Path) -> None:  # fmt: skip
    seed_all(systems)
    client = make_client(database_url, tmp_path)
    log_in(client)
    page = client.get("/avanza").text
    assert "Match on Avanza" in page and 'value="10500"' in page  # $1,000 x 10.5 SEK by default
    assert "iShares Physical Gold ETC (SGLN)" in page and "BUY" in page and "SEK" in page
    assert 'data-done="avanza:' in page  # the "I did this" ticks
    # GLD: 15% now, 20% target: C buys about 5% of its account -> about 5% of yours
    doubled = client.get("/avanza?sek=21000")
    assert 'value="21000"' in doubled.text and "pt_sek=21000" in doubled.headers.get(
        "set-cookie", ""
    )
    assert 'value="21000"' in client.get("/avanza").text  # remembered on this device
    assert 'value="10500"' in client.get("/avanza?sek=5").text  # nonsense amounts fall back


def test_avanza_copies_cs_real_orders_once_it_traded(systems: dict[str, Engine]) -> None:
    from papertrader.hub import SystemView
    from papertrader.web.avanza import match

    seed_all(systems)
    with make_session_factory(systems["C"])() as session:
        plan = session.scalars(select(Plan)).one()
        session.add(Order(plan_id=plan.id, kind="rebalance", ticker="SPY", side="buy", qty=6, limit_price=625.0,
                          client_order_id="c-p1-1-SPY", status="filled", filled_qty=6, filled_avg_price=625.0,
                          updated_at=NOW))  # fmt: skip
        plan.status = "trading"
        session.commit()
    view = SystemView("C", load_c_config(), systems["C"], make_session_factory(systems["C"]))
    out = match(view, 10_000, NOW)
    spy = next(t for t in out.trades if t.fund == "SPY")
    assert (
        spy.action == "BUY" and spy.status.startswith("C bought") and spy.sek == 1500
    )  # 3,750 / 25,000 x 10,000
    assert [h.fund for h in out.holdings] == ["SGOV", "GLD", "SPY"] and round(
        out.cash_weight, 2
    ) == 0.25


def load_c_config() -> Any:
    from papertrader.config import load_config

    return load_config(PROJECT_ROOT / "config" / "c.yaml")


def test_avanza_mode_opens_the_app_on_the_avanza_trades(systems: dict[str, Engine], database_url: str,
                                                        tmp_path: Path) -> None:  # fmt: skip
    client = make_client(database_url, tmp_path)
    log_in(client)
    assert 'href="/compare"' in client.get("/").text  # normal tab bar
    on = client.get("/mode?avanza=on", follow_redirects=False)
    assert on.headers["location"] == "/avanza" and "pt_mode=avanza" in on.headers["set-cookie"]
    opened = client.get("/", follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"] == "/avanza"
    tabs = client.get("/today").text
    assert 'href="/avanza"' in tabs and "Turn Avanza mode off" in client.get("/settings").text
    client.get("/mode?avanza=off")
    assert client.get("/", follow_redirects=False).status_code == 200


def test_iphone_details(engine: Engine, database_url: str, tmp_path: Path) -> None:
    """Versioned assets cached for good, a service worker that knows the version, a dark
    launch screen, and a session renewed while you use the app."""
    from papertrader.web.app import ASSET_V

    clock = Clock()
    client = make_client(database_url, tmp_path, clock)
    log_in(client)
    page = client.get("/").text
    assert f"/static/app.css?v={ASSET_V}" in page and 'rel="apple-touch-startup-image"' in page
    assert 'content="dark"' in page and "telephone=no" in page
    assert "immutable" in client.get(f"/static/app.css?v={ASSET_V}").headers["cache-control"]
    worker = client.get("/sw.js").text
    assert f'const V = "{ASSET_V}"' in worker and "__ASSET_V__" not in worker
    assert client.get("/static/icons/splash-1170x2532.png").status_code == 200
    assert "auth" not in client.get("/").headers.get("set-cookie", "")  # fresh: not renewed
    clock.at = NOW + timedelta(days=2)
    renewed = client.get("/")
    assert renewed.status_code == 200 and "pt_session=" in renewed.headers.get("set-cookie", "")
    assert '<a class="back" href="/more">' in client.get("/news").text


def test_top_ideas_message_lists_each_systems_ideas_with_avanza(systems: dict[str, Engine]) -> None:
    from papertrader.hub import SystemView
    from papertrader.notify.topideas import top_ideas_text

    seed_all(systems)
    views = {n: SystemView(n, load_c_config() if n == "C" else shipped_config(), e, make_session_factory(e))
             for n, e in systems.items()}  # fmt: skip
    text = top_ideas_text(views, NOW)
    assert text is not None and "information only" in text
    assert "\nA\n1. BUY AAPL at" in text and "% confident" in text
    assert "Avanza: buy AAPL (US share) for about" in text
    assert "(below the bar)" in text  # MSFT is shown, marked
    assert (
        "C (weekly rules, no confidence %)" in text and "iShares Physical Gold ETC (SGLN)" in text
    )
    assert top_ideas_text({}, NOW) is None


def test_the_day_trade_helper_page(engine: Engine, database_url: str, tmp_path: Path) -> None:
    from papertrader.d.models import CallHold, CallReview, DayCall, HelperDay

    client = make_client(database_url, tmp_path)
    log_in(client)
    assert "not set up" in client.get("/day").text  # D is not provisioned yet
    d_engine = make_system_engine(database_url, "D")
    provision(d_engine, "D")
    try:
        day = NOW.astimezone(at_new_york(MONDAY, time(9, 0)).tzinfo).date()
        signal = {"symbol": "NVDA", "setup": "gap_go", "m": 40, "side": 1, "entry": "next", "level": None,
                  "stop": 118.0, "target": None, "target_r": 2.0, "profile": "PRO", "end_m": 388, "ref": 120.0,
                  "stop_atr": None}  # fmt: skip
        odds = {"grade": "LOW", "win": 0.48, "win_lo": 0.45, "win_hi": 0.51, "n": 1355, "avg_r": 0.02,
                "late_r": -0.05, "avanza_r": -0.3, "verdict": "no proven edge: paper only",
                "size": {"shares": 2, "position_sek": 2520.0}}  # fmt: skip
        with make_session_factory(d_engine)() as db:
            db.add(HelperDay(day=day, in_play=[{"symbol": "NVDA", "rvol": 4.2, "open": 119.5}],
                             odds=[{"setup": "gap_go", "side": 1, "n": 1355, "win": 0.48, "avg_r": 0.02,
                                    "late_r": -0.05, "check_r": 0.01, "grade": "LOW"}]))  # fmt: skip
            sent = DayCall(day=day, symbol="NVDA", setup="gap_go", signal=signal, atr=3.0, adv=5e9, odds=odds,
                           alerted=True, status="scored", outcome={"r": -1.04, "avanza_r": -1.3, "reason": "stop"})  # fmt: skip
            held = DayCall(day=day, symbol="AMD", setup="gap_go", signal={**signal, "symbol": "AMD"}, atr=2.0,
                           adv=3e9, odds=odds, alerted=False, status="scored", outcome={"r": 0.5, "reason": "time"})  # fmt: skip
            db.add_all([sent, held])
            db.flush()
            db.add(CallReview(call_id=sent.id, model="claude-opus-5-5", verdict="skip", confidence="medium",
                              news="against", why="Fading under VWAP after an offering.", risk="A squeeze.",
                              cost_usd=0.01, seconds=4.0))  # fmt: skip
            db.add(
                CallHold(
                    call_id=held.id, rule="spread", why="spread $0.20 is 0.40R of the $0.50 risk"
                )
            )
            db.commit()
        client = make_client(database_url, tmp_path)  # a fresh app opens D
        log_in(client)
        page = client.get("/day").text
        assert "NVDA" in page and "gap-and-go" in page and "LOW" in page and "1,355" in page
        assert "no proven edge" in page.lower() and "Stocks in play" in page and "4.2x" in page
        assert "2 calls, won 50%" in page  # the live record
        assert "held back: wide spread" in page and "0.40R of the $0.50 risk" in page
        assert (
            page.count("On Avanza (your time)") == 1
        )  # the sent call's orders, not the held one's
        assert "Buy (Köp) 2 NVDA, limit $120.20" in page and "limit $117.60" in page
        assert (
            "Claude:" in page
            and "SKIP" in page
            and "Fading under VWAP" in page
            and "news against" in page
        )
        assert "Do the rules and Claude help?" in page and "Held back by a rule" in page
        assert (
            "held: wide spread" in page and "$0.00 of its $20 cap" in page
        )  # no API rows in this test
    finally:
        d_engine.dispose()


D_START = MONDAY - timedelta(days=91)  # the machine's first trade in the seeded history


def seed_d_record(db: Any) -> None:
    """Three months of D's closing values, 60 machine orders and the helper's scored calls."""
    import math

    from papertrader.d.models import DayCall, MachineOrder, MachinePlan, MachineValue

    db.add(MachinePlan(trade_day=D_START, made_at=at_new_york(D_START, time(0)), targets={"SGOV": 0.98},
                       details={}, status="done", orders=[]))  # fmt: skip
    day, k = D_START - timedelta(days=3), 0
    while day <= MONDAY - timedelta(days=3):
        if day.weekday() < 5:
            equity = 100_000 * (1 + 0.0004 * k + 0.012 * math.sin(k / 6))
            db.add(MachineValue(day=day, equity=round(equity, 2), cash=500.0, spy=600 * (1 + 0.0007 * k),
                                tbills=100 * (1 + 0.00017 * k), source="history" if k < 5 else "account"))  # fmt: skip
            k += 1
        day += timedelta(days=1)
    statuses = ["filled", "filled", "expired", "filled", "canceled", "refused"]
    for n in range(60):
        status = statuses[n % len(statuses)]
        symbol = ["SGOV", "BTC/USD", "SVXY", "ETH/USD"][n % 4]
        filled = status == "filled"
        db.add(MachineOrder(key=f"order-{n}" if status != "refused" else f"refused:1:{symbol}:buy:{n}", plan_id=1,
                            trade_day=D_START + timedelta(days=n), symbol=symbol, side="buy" if n % 2 else "sell",
                            qty=12.0 if "/" not in symbol else 0.125, filled_qty=(12.0 if "/" not in symbol else 0.125) if filled else 0.0,
                            fill_price=(100.5 if "/" not in symbol else 96_000.0) if filled else None, status=status,
                            note="Alpaca refused to place an order: insufficient buying power" if status == "refused" else None))  # fmt: skip
    for n in range(8):
        db.add(DayCall(day=MONDAY - timedelta(days=30 - 3 * n), symbol="NVDA", setup="orb15", signal={}, atr=2.0,
                       odds={"avg_r": 0.05}, alerted=True, status="scored", outcome={"r": [1.2, -1.0, 0.4, -1.0, 2.0, -0.6, 0.8, -1.0][n]}))  # fmt: skip


def seed_d(database_url: str) -> Engine:
    """System D with a machine plan, orders, a data plant, jobs and live account numbers."""
    from papertrader.d.models import DataPart, MachinePlan

    d_engine = make_system_engine(database_url, "D")
    provision(d_engine, "D")
    friday = MONDAY - timedelta(days=3)
    with make_session_factory(d_engine)() as db:
        seed_d_record(db)
        db.add(MachinePlan(trade_day=friday, made_at=NOW - timedelta(days=4), targets={"SGOV": 0.98},
                           details={"level": 1.0}, status="done", orders=[]))  # fmt: skip
        db.add(MachinePlan(
            trade_day=MONDAY, made_at=NOW - timedelta(hours=12), status="done",
            targets={"SGOV": 0.6, "BTC/USD": 0.2, "SVXY": 0.18},
            details={"sleeves": {"crypto_trend": 0.45, "vol_gated": 0.55}, "level": 0.8,
                     "alarms": {"crypto_trend": 1, "vol_gated": 0}, "data": {"daily": str(friday)},
                     "vol": {"state": -1, "vix": 14.2, "vix3m": 16.8, "vix_day": str(friday), "realized": 9.5},
                     "crypto": {"BTC": {"held": 1.0, "close_day": str(friday)}, "ETH": {"held": 0.0, "close_day": str(friday)}}},
            orders=[{"symbol": "SVXY", "side": "buy", "qty": 31, "id": "o-1", "status": "accepted"},
                    {"symbol": "SGOV", "side": "sell", "qty": 120, "id": "o-2", "status": "filled"}],
        ))  # fmt: skip
        night = NOW - timedelta(hours=13)
        db.add_all([
            DataPart(dataset="daily", part="2026", status="done", rows=5000, last_day=friday, fetched_at=night),
            DataPart(dataset="minute", part=str(friday), status="failed", note="recent SIP data", fetched_at=night),
            m.JobRun(job_name="d_data", scheduled_for=night, status=m.RunStatus.FAILED,
                     error="subscription does not permit querying recent SIP data"),
            m.JobRun(job_name="d_plan", scheduled_for=NOW - timedelta(hours=12), status=m.RunStatus.SUCCEEDED),
        ])  # fmt: skip
        set_state(db, live.LIVE_KEY, _snapshot(NOW - timedelta(minutes=1), 100_250, 100_000,
                                               {"SGOV": (600, 100.4, 100.5), "BTC/USD": (0.2, 95_000, 97_000)}))  # fmt: skip
        db.commit()
    return d_engine


def test_system_d_has_a_section_of_its_own(engine: Engine, database_url: str, tmp_path: Path) -> None:  # fmt: skip
    client = make_client(database_url, tmp_path)
    log_in(client)
    first = client.get("/d").text
    assert "not set up" in first and 'href="/d"' in first  # its own tab, before D exists
    assert 'href="/day"' not in client.get("/more").text  # the helper moved under D
    d_engine = seed_d(database_url)
    try:
        client = make_client(database_url, tmp_path)  # a fresh app opens D
        log_in(client)
        page = client.get("/d").text
        assert "could not be built" not in page, page[:3000]
        assert '<a href="/d" class="t-d on" aria-current="page">' in page  # the D tab is lit
        assert "$100,250" in page and "+0.25%" in page  # the live account
        assert "T-bills" in page and "60.0%" in page and "Bitcoin" in page
        assert "short volatility" in page
        assert "Risk level" in page and "80%" in page and "crypto_trend" in page  # level, alarm
        assert "VIX / VIX3M" in page and "14.2 / 16.8" in page
        assert "SVXY" in page and 'class="act buy"' in page and 'class="act sell"' in page
        assert "subscription does not permit" in page and "1 job(s) failed" in page  # D's jobs
        assert "Plan log" in page and "Research record" in page and "failed its sealed 2025" in page
        helper = client.get("/day").text
        assert "Day trade helper" in helper and 'class="t-d on"' in helper and 'href="/d"' in helper
        assert database_url not in page
    finally:
        d_engine.dispose()


def test_d_summary_prints_the_live_record_as_text(engine: Engine, database_url: str, tmp_path: Path) -> None:  # fmt: skip
    """`papertrader d summary`: the /d page's numbers as plain text, for a weekly look."""
    from papertrader.d.models import CallReview, DayCall, MachinePayout
    from papertrader.d.summary import summary_text
    from papertrader.hub import SystemView

    d_engine = seed_d(database_url)
    try:
        sessions = make_session_factory(d_engine)
        with sessions() as db:
            ids = list(db.scalars(select(DayCall.id).order_by(DayCall.day)))
            db.add_all([CallReview(call_id=i, model="m", verdict="take" if k < 4 else "skip")
                        for k, i in enumerate(ids)])  # fmt: skip
            db.commit()
        view = SystemView("D", shipped_config(), d_engine, sessions)
        assert "T-bill fund payouts added back: none yet" in summary_text(view, NOW)
        with sessions() as db:  # a payout the paper account never received, mid-way
            db.add(MachinePayout(day=D_START + timedelta(days=30), symbol="SGOV", per_share=0.35,
                                 shares=600.0, amount=210.0))  # fmt: skip
            db.commit()
        text = summary_text(view, NOW)
        assert "System D on 2026-11-16" in text
        assert (
            "with the T-bill fund's 1 payouts added back ($210 the paper account never received)"
            in text
        )
        assert "green circles: Not proven yet: 0 of 60 green-circle calls scored." in text
        client = make_client(database_url, tmp_path)
        log_in(client)
        page = client.get("/d").text
        assert "1 payouts added back ($210 that Alpaca" in page and "fair comparison" in page
        assert "Not proven yet: 0 of 60" in client.get("/day").text
        assert "vs SPY" in text and "deepest fall" in text and "live: $100,250" in text
        assert "latest plan 2026-11-16 (done)" in text and "crypto_trend" in text
        assert "orders: 60 in all" in text and "insufficient buying power" in text
        assert "every scored call: 8 calls, won 50%, average +0.10R, total +0.8R" in text
        assert "Claude said take: 4 calls, won 50%, average -0.10R" in text
        assert "Claude said skip: 4 calls, won 50%, average +0.30R" in text
        assert "minute: 1 parts, 1 failed" in text
        assert "Nightly data: failed" in text and "subscription does not permit" in text
        assert database_url not in text
    finally:
        d_engine.dispose()


def test_system_d_shows_its_value_over_time_and_every_order(engine: Engine, database_url: str, tmp_path: Path) -> None:  # fmt: skip
    d_engine = seed_d(database_url)
    try:
        client = make_client(database_url, tmp_path)
        log_in(client)
        page = client.get("/d").text
        assert "could not be built" not in page, page[:3000]
        assert " style=" not in page and "<script>" not in page  # nothing inline (CSP)
        assert "Value since the start" in page and "Total return" in page and "Biggest drop" in page
        assert (
            f'<div class="value">{(NOW.date() - D_START).days}</div>' in page
        )  # days since the start
        chart = json.loads(re.search(r'data-chart="([^"]*)"', page).group(1).replace("&#34;", '"'))  # type: ignore[union-attr]
        names = [s["name"] for s in chart["series"]]
        assert names == ["D", "SPY", "T-bills"] and chart["unit"] == "$" and chart["zero"] is False
        d_line, spy, tbills = (s["points"] for s in chart["series"])
        assert d_line[0][1] == spy[0][1] == tbills[0][1]  # all three start at D's value
        assert chart["series"][0]["slot"] in ("up", "down") and chart["series"][2]["dash"] is True
        assert (
            d_line[0][0] < D_START.isoformat() <= d_line[1][0]
        )  # from the close before the first trade
        month = client.get("/d?range=1m").text
        short = json.loads(re.search(r'data-chart="([^"]*)"', month).group(1).replace("&#34;", '"'))  # type: ignore[union-attr]
        assert 20 <= len(short["series"][0]["points"]) <= 25 < len(d_line)
        assert 'href="/d?range=1m" data-stay class="on" aria-current="true"' in month
        span, older_link, newer_link = (
            "1\u201350 of 60",
            "Older \u203a",
            "\u2039 Newer",
        )  # as the page writes them
        assert (
            "Trade history" in page and "60 orders" in page and span in page and older_link in page
        )
        assert "40 more on this page" in page  # the first 10 shown, the rest one tap away
        assert "Bitcoin" in page and "T-bills" in page and "insufficient buying power" in page
        assert (
            'class="badge bad">refused' in page
            and 'class="badge ok">filled' in page
            and "expired" in page
        )
        assert "$12,000" in page  # 0.125 BTC at $96,000
        older = client.get("/d?page=2").text
        last = "51\u201360 of 60"
        assert last in older and newer_link in older and older_link not in older
        assert (
            last in client.get("/d?page=99").text and span in client.get("/d?page=x&range=zz").text
        )
        assert (
            "calls, not trades" in page and "&#34;unit&#34;: &#34;R&#34;" in page
        )  # the helper's own chart
    finally:
        d_engine.dispose()
