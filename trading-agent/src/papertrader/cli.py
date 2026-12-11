"""Command line entry point: `papertrader <command>`."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import typer

from papertrader import __version__
from papertrader.config import ConfigError
from papertrader.safety import ALPACA_PAPER_BASE_URL, LiveTradingForbiddenError

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Multi-agent research and PAPER trading experiment. Never trades real money.",
)
db_app = typer.Typer(no_args_is_help=True, help="Database commands.")
app.add_typer(db_app, name="db")
ingest_app = typer.Typer(no_args_is_help=True, help="Fetch market data, news, filings and macro.")
app.add_typer(ingest_app, name="ingest")
model_app = typer.Typer(no_args_is_help=True, help="The pattern model: train, report, status.")
app.add_typer(model_app, name="model")
trade_app = typer.Typer(
    no_args_is_help=True, help="Paper trading on Alpaca: orders, monitoring, exits."
)
app.add_typer(trade_app, name="trade")
telegram_app = typer.Typer(no_args_is_help=True, help="Telegram messages and the bot.")
app.add_typer(telegram_app, name="telegram")
jobs_app = typer.Typer(no_args_is_help=True, help="The daily schedule: see it, run a job by hand.")
app.add_typer(jobs_app, name="jobs")
backtest_app = typer.Typer(no_args_is_help=True, help="System B: historical tests of its rules.")
app.add_typer(backtest_app, name="backtest")
experiment_app = typer.Typer(
    no_args_is_help=True, help="The three-way experiment: start it, compare A, B and C."
)
app.add_typer(experiment_app, name="experiment")
web_app = typer.Typer(no_args_is_help=True, help="The iPhone web app: run it, set its password.")
app.add_typer(web_app, name="web")
d_app = typer.Typer(no_args_is_help=True, help="System D, the day-trading desk (paper trading).")
app.add_typer(d_app, name="d")
d_data_app = typer.Typer(no_args_is_help=True, help="System D's market history (Parquet files).")
d_app.add_typer(d_data_app, name="data")


@app.callback()
def _choose_system(
    system: Annotated[
        str | None,
        typer.Option(
            "--system",
            help="Which system of the experiment: A, B or C (default: SYSTEM in .env, else A).",
        ),
    ] = None,
) -> None:
    """Multi-agent research and PAPER trading experiment. Never trades real money."""
    if system is not None:
        import os

        from papertrader import config as config_module
        from papertrader.systems import UnknownSystemError, check_system

        try:
            os.environ["SYSTEM"] = check_system(system)
        except UnknownSystemError as exc:
            raise _fail(str(exc)) from exc
        config_module.get_settings.cache_clear()


def _fail(message: str) -> typer.Exit:
    typer.secho(message, fg=typer.colors.RED, err=True)
    return typer.Exit(code=1)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@app.command()
def check() -> None:
    """Validate config.yaml and .env, the paper-only guard and the database connection."""
    from papertrader.runtime import bootstrap, migration_status

    try:
        runtime = bootstrap()
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc

    from papertrader.systems import schema_name

    own = (
        f"own tables in {schema_name(runtime.system)}" if runtime.system != "A" else "the original"
    )
    typer.echo(f"System           : {runtime.system} ({own})")
    typer.echo(f"Trading endpoint : {ALPACA_PAPER_BASE_URL}  (PAPER only)")
    typer.echo(f"Universe         : {runtime.config.universe.index}")
    typer.echo(f"Monthly budget   : ${runtime.config.budget.monthly_usd:.2f}")
    typer.echo(
        f"Judge model      : {runtime.config.judge.model} (effort {runtime.config.judge.effort})"
    )
    defaults = runtime.config.agents.defaults
    typer.echo(f"Research agents  : {defaults.model} (effort {defaults.effort})")
    typer.echo(f"Database         : {runtime.engine.url.render_as_string(hide_password=True)}")

    current, head = migration_status(runtime)
    if current == head:
        typer.echo(f"Schema           : up to date ({head})")
    else:
        where = "not created yet" if current is None else f"at {current}"
        typer.echo(f"Schema           : {where} (code expects {head}); run: papertrader db upgrade")

    typer.echo("Keys in .env     :")
    for name, present in runtime.settings.secret_status().items():
        typer.echo(f"  {'set    ' if present else 'MISSING'}  {name}")

    if all(runtime.settings.alpaca_keys(runtime.system)):
        from papertrader.scheduler.jobs import Jobs

        offset = Jobs(runtime).clock_offset()
        if offset is None:
            typer.echo("Clock            : could not compare with Alpaca (offline?)")
        elif abs(offset) <= Jobs.CLOCK_TOLERANCE_SECONDS:
            typer.echo(f"Clock            : OK ({offset:+.1f} s from Alpaca's)")
        else:
            typer.secho(f"Clock            : {offset:+.0f} s off Alpaca's clock. Restart Docker Desktop and "
                        "sync the Windows clock (Settings > Time > Sync now).", fg=typer.colors.YELLOW)  # fmt: skip
    typer.secho("OK", fg=typer.colors.GREEN)


@db_app.command("provision")
def db_provision() -> None:
    """Create the own tables of system B or C (use with --system B or --system C)."""
    from papertrader.db.provision import provision
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    if runtime.system == "A":
        typer.echo("System A's tables are created by `papertrader db upgrade` (done).")
        return
    created = provision(runtime.engine, runtime.system)
    typer.echo(f"System {runtime.system}: {len(created)} table(s) created" if created
               else f"System {runtime.system}: all tables are ready.")  # fmt: skip


@db_app.command("upgrade")
def db_upgrade() -> None:
    """Create or update the database tables to the latest schema."""
    from papertrader.config import get_settings
    from papertrader.db.migrate import head_revision, upgrade_to_head

    url = get_settings().database_url
    upgrade_to_head(url)
    typer.echo(f"Database schema is at revision {head_revision(url)}.")


@app.command()
def run() -> None:
    """Start the long-running service (scheduler). This is what the Docker app container runs."""
    from papertrader.runtime import bootstrap
    from papertrader.scheduler.service import run_forever

    try:
        runtime = bootstrap(migrate=True)
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    run_forever(runtime)


@app.command()
def hub() -> None:
    """Run the hub: Telegram messages and bot commands for all three systems."""
    from papertrader.runtime import bootstrap
    from papertrader.scheduler.service import run_hub

    try:
        runtime = bootstrap(migrate=True, system="A", owns_shared=False)
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    run_hub(runtime)


@app.command("dry-run")
def dry_run(
    date: Annotated[
        str | None,
        typer.Option(help="Decide as of this date (YYYY-MM-DD), at the judge's scheduled time."),
    ] = None,
    at: Annotated[
        str | None, typer.Option(help="New York time of day (HH:MM) to decide at, with --date.")
    ] = None,
    max_cost: Annotated[
        float, typer.Option(help="Stop making API calls once this run has spent this many dollars.")
    ] = 5.0,
    agents: Annotated[
        str | None, typer.Option(help="Only these agents, comma-separated, e.g. macro,technicals.")
    ] = None,
    estimate_only: Annotated[
        bool, typer.Option("--estimate-only", help="Show what a run would cost; make no API calls.")
    ] = False,
) -> None:
    """Run the research agents and the judge once and print the full decision.

    Nothing is traded. Only data that was available at the chosen moment is used.
    """
    from datetime import date as date_type
    from datetime import time as time_type

    from anthropic import AsyncAnthropic

    from papertrader.config import KNOWN_AGENTS
    from papertrader.db.models import CycleKind
    from papertrader.db.types import utcnow
    from papertrader.ingest.context import open_context
    from papertrader.ingest.timeutil import at_new_york
    from papertrader.llm.client import ClaudeClient, make_anthropic
    from papertrader.llm.governor import CostGovernor
    from papertrader.research.cycle import CycleResult, run_cycle
    from papertrader.research.report import render
    from papertrader.runtime import bootstrap

    only = _split(agents)
    if only and (unknown := sorted(set(only) - KNOWN_AGENTS)):
        raise _fail(
            f"unknown agent(s) {', '.join(unknown)}. Agents: {', '.join(sorted(KNOWN_AGENTS))}"
        )
    try:
        runtime = bootstrap(migrate=True, log_format="console")
        if date is None:
            as_of = utcnow()
        else:
            clock = time_type.fromisoformat(at) if at else runtime.config.schedule.score_and_judge
            as_of = at_new_york(date_type.fromisoformat(date), clock)
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    except ValueError as exc:
        raise _fail(f"could not read the date or time: {exc}") from exc
    if as_of > utcnow():
        raise _fail("that moment is in the future")

    key = runtime.settings.anthropic_api_key
    if key is None and not estimate_only:
        raise _fail(
            "ANTHROPIC_API_KEY is not set in .env. Add it, or use --estimate-only to see "
            "what a run would cost without calling Claude."
        )

    async def go() -> CycleResult:
        # With --estimate-only no request is ever sent, so a placeholder key is fine.
        api = make_anthropic(key.get_secret_value()) if key else AsyncAnthropic(api_key="unused")
        governor = CostGovernor(
            runtime.session_factory, runtime.config.budget, cycle_cap_usd=max_cost
        )
        claude = ClaudeClient(api, runtime.session_factory, runtime.config.budget, governor)
        async with open_context(runtime.config, runtime.settings, runtime.session_factory) as ctx:
            return await run_cycle(
                config=runtime.config, sessions=runtime.session_factory, claude=claude,
                as_of=as_of, kind=CycleKind.DRY_RUN, only=only, sec=ctx.sec,
                estimate_only=estimate_only,
            )  # fmt: skip

    result = asyncio.run(go())
    typer.echo("")
    typer.echo(render(result))
    if result.status == "failed":
        raise typer.Exit(code=1)


@model_app.command("train")
def model_train() -> None:
    """Build the dataset, validate walk-forward, backtest, and write the report.

    The new model only becomes active if it beats the current one on the latest unseen
    window. Makes no API calls and places no trades.
    """
    import shutil

    from papertrader.db.types import utcnow
    from papertrader.model.pipeline import NotEnoughDataError, run_training
    from papertrader.model.report import sanity_warnings
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    try:
        result = run_training(runtime.session_factory, runtime.config, as_of=utcnow(),
                              data_dir=runtime.settings.data_dir)  # fmt: skip
    except NotEnoughDataError as exc:
        raise _fail(str(exc)) from exc

    oos, bt = result.report["oos"], result.report["backtest"]
    typer.echo(f"\nModel {result.version}: {result.report['promotion']}")
    typer.echo(
        f"Rows: {result.report['data']['rows']:,} | out-of-sample rows: {oos.get('rows', 0):,}"
    )
    typer.echo(f"Hit rate {oos.get('hit_rate', 0):.1%} (base rate {oos.get('base_rate', 0):.1%}) | "
               f"daily IC {oos.get('ic_daily')} | Brier {oos.get('brier', 0):.4f} "
               f"(naive {oos.get('brier_naive', 0):.4f})")  # fmt: skip
    if bt:
        typer.echo(f"Backtest: strategy {bt['strategy'].get('total_return', 0):+.1%} vs SPY "
                   f"{bt['benchmark'].get('total_return', 0):+.1%} vs random picks "
                   f"{bt['random']['total_return_mean']:+.1%}; beat "
                   f"{bt['random']['strategy_percentile']:.0%} of random selections")  # fmt: skip
    for warning in sanity_warnings(result.report):
        typer.secho("! " + warning.replace("**", ""), fg=typer.colors.YELLOW)

    target = runtime.settings.reports_dir
    try:  # a copy where it is easy to open; the originals stay with the model files
        target.mkdir(parents=True, exist_ok=True)
        for path in (result.markdown_path, result.html_path):
            shutil.copy(path, target / f"{result.version}_{path.name}")
        typer.echo(f"\nReport: {target / (result.version + '_backtest_report.html')}")
    except OSError:
        typer.echo(f"\nReport: {result.html_path}")
    typer.echo("Print it here with: papertrader model report")


def _text_client() -> tuple[Any, Any, Any]:
    """Runtime, Claude client and governor for the text-feature commands."""
    from papertrader.llm import client as llm_client
    from papertrader.llm.governor import CostGovernor
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    key = runtime.settings.anthropic_api_key
    if key is None:
        raise _fail("ANTHROPIC_API_KEY is not set in .env.")
    governor = CostGovernor(runtime.session_factory, runtime.config.budget)
    return runtime, llm_client.make_anthropic(key.get_secret_value()), governor


@model_app.command("text-submit")
def model_text_submit(
    limit: Annotated[int, typer.Option(help="At most this many headlines in this batch.")] = 20000,
) -> None:
    """Send masked historical headlines to Claude for labelling (Batches API, half price).

    Results are not immediate: run `papertrader model text-collect` later (usually
    within an hour) to store them. Optional: the model trains without these features.
    """
    from papertrader.llm.client import BudgetExceededError
    from papertrader.model.llm_text import submit

    runtime, api, governor = _text_client()
    try:
        batch_id, items, estimate = asyncio.run(
            submit(api, runtime.session_factory, runtime.config, governor, limit=limit)
        )
    except BudgetExceededError as exc:
        raise _fail(f"Not sent: {exc}") from exc
    if batch_id is None:
        typer.echo("Nothing to send: every eligible headline already has features or is waiting.")
        return
    typer.echo(f"Sent {items:,} masked headlines as batch {batch_id}.")
    typer.echo(f"Estimated cost: at most about ${estimate:.2f} (billed at half price).")
    typer.echo("Collect the results later with: papertrader model text-collect")


@model_app.command("text-collect")
def model_text_collect() -> None:
    """Store the results of finished text batches and record their cost."""
    from papertrader.model.llm_text import collect

    runtime, api, _governor = _text_client()
    summary = asyncio.run(collect(api, runtime.session_factory, runtime.config))
    typer.echo(
        f"Stored features for {summary['stored']:,} headlines; cost ${summary['cost_usd']:.3f}."
    )
    if summary["failed_requests"]:
        typer.echo(f"{summary['failed_requests']} request(s) gave no usable answer; "
                   "those headlines will be sent again next time.")  # fmt: skip
    if summary["still_running"]:
        typer.echo(
            f"Still being processed: {', '.join(summary['still_running'])}. Try again later."
        )


@model_app.command("report")
def model_report() -> None:
    """Print the latest backtest report (Markdown)."""
    from papertrader.config import get_settings

    reports = sorted((get_settings().data_dir / "model").glob("pm-*/backtest_report.md"))
    if not reports:
        raise _fail("No report yet. Run `papertrader model train` first.")
    typer.echo(reports[-1].read_text(encoding="utf-8"))


@model_app.command("status")
def model_status() -> None:
    """List trained models and show which one is active."""
    from sqlalchemy import select

    from papertrader.db.models import ModelVersion
    from papertrader.runtime import bootstrap

    runtime = bootstrap(migrate=True, log_format="console")
    with runtime.session_factory() as session:
        versions = session.scalars(select(ModelVersion).order_by(ModelVersion.id)).all()
        if not versions:
            typer.echo("No model has been trained yet.")
        for row in versions:
            ic = (row.metrics or {}).get("ic_daily")
            typer.echo(f"{row.version}  {'ACTIVE' if row.is_active else 'inactive':<8}  trained to "
                       f"{row.trained_to}  daily IC {ic}  {row.notes or ''}")  # fmt: skip


# ----------------------------------------------------------------------------- trading


def _trading() -> tuple[Any, Any]:
    """Runtime and trading engine, connected to the Alpaca PAPER account."""
    from papertrader.runtime import bootstrap
    from papertrader.trading.broker import AlpacaPaperBroker, BrokerError
    from papertrader.trading.engine import TradingEngine

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    settings = runtime.settings
    key, secret = settings.alpaca_keys(runtime.system)
    if not (key and secret):
        names = {"A": "ALPACA_API_KEY and ALPACA_SECRET_KEY", "B": "ALPACA_B_API_KEY and ALPACA_B_SECRET_KEY",
                 "C": "ALPACA_C_API_KEY and ALPACA_C_SECRET_KEY"}[runtime.system]  # fmt: skip
        raise _fail(f"{names} (paper account) are not set in .env.")
    try:
        broker = AlpacaPaperBroker(
            key.get_secret_value(), secret.get_secret_value(),
            live_feed=runtime.config.trading.live_feed,
        )  # fmt: skip
    except (LiveTradingForbiddenError, BrokerError) as exc:
        raise _fail(str(exc)) from exc
    return runtime, TradingEngine(runtime.session_factory, broker, runtime.config)


def _latest_notification_id(runtime: Any) -> int:
    from sqlalchemy import func, select

    from papertrader.db.models import Notification

    with runtime.session_factory() as session:
        return int(session.scalar(select(func.max(Notification.id))) or 0)


def _show_notifications(runtime: Any, after: int) -> None:
    """Messages written to the outbox by this command (sent by Telegram from Phase 6)."""
    from sqlalchemy import select

    from papertrader.db.models import Notification

    with runtime.session_factory() as session:
        rows = session.scalars(
            select(Notification).where(Notification.id > after).order_by(Notification.id)
        ).all()
    if rows:
        typer.echo("\nMessages queued for Telegram:")
        for row in rows:
            typer.echo("  " + row.text.replace("\n", "\n  "))


def _placements(results: list[Any]) -> None:
    if not results:
        typer.echo("No approved trade ideas to place.")
    for r in results:
        limit = f" limit {r.limit_price:.2f}" if r.limit_price else ""
        typer.echo(
            f"  {r.ticker:<6} {r.status:<10} {f'{r.qty} shares{limit}' if r.qty else ''}  {r.detail}"
        )


@trade_app.command("status")
def trade_status() -> None:
    """Account, positions, open orders and whether trading is paused."""
    from sqlalchemy import select

    from papertrader.db.models import Trade, TradeStatus

    runtime, engine = _trading()
    account = engine.broker.account()
    clock = engine.broker.clock()
    typer.echo(f"Paper account: equity ${account.equity:,.2f}, cash ${account.cash:,.2f}, "
               f"today {account.day_change_pct:+.2%} ({account.status})")  # fmt: skip
    typer.echo(f"Market: {'OPEN' if clock.is_open else 'closed'}")
    paused = engine.paused()
    typer.echo(f"Trading: {'PAUSED - ' + str(paused.get('reason')) if paused else 'active'}")
    positions = engine.broker.positions()
    typer.echo(f"\nPositions ({len(positions)}):")
    for p in positions:
        typer.echo(f"  {p.symbol:<6} {p.qty:g} @ {p.avg_entry_price:.2f}, now {p.current_price:.2f} "
                   f"({p.current_price / p.avg_entry_price - 1:+.2%}), value ${p.market_value:,.2f}")  # fmt: skip
    orders = engine.broker.open_orders()
    typer.echo(f"\nOpen orders ({len(orders)}):")
    for o in orders:
        price = o.limit_price or o.stop_price
        typer.echo(f"  {o.symbol:<6} {o.side} {o.qty:g} {o.order_type}{f' {price:.2f}' if price else ''} "
                   f"({o.status}, {len(o.legs)} legs)")  # fmt: skip
    with runtime.session_factory() as session:
        trades = session.scalars(select(Trade).where(Trade.status == TradeStatus.OPEN)).all()
        typer.echo(f"\nOpen trades in the database ({len(trades)}):")
        for t in trades:
            ends = (
                f", time stop {t.horizon_ends_at:%Y-%m-%d %H:%M} UTC" if t.horizon_ends_at else ""
            )
            typer.echo(
                f"  {t.ticker:<6} {t.qty:g} @ {t.entry_price:.2f}{' [TEST]' if t.is_test else ''}{ends}"
            )


@trade_app.command("place")
def trade_place(
    decision: Annotated[
        int | None, typer.Option(help="Place this decision's ideas (default: today's).")
    ] = None,
) -> None:
    """Place bracket orders for today's approved trade ideas, within the risk limits."""
    from papertrader.trading.engine import TradingRefused

    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    try:
        _placements(engine.place_orders(decision))
    except TradingRefused as exc:
        raise _fail(f"No orders placed: {exc}.") from exc
    _show_notifications(runtime, start)


@trade_app.command("test-order")
def trade_test_order(
    ticker: Annotated[str, typer.Argument(help="Stock to buy, e.g. AAPL.")],
    qty: Annotated[int, typer.Option(help="Number of shares.")] = 1,
) -> None:
    """Buy a few shares with a bracket order (+2% target, -2% stop, sold at today's close).

    For checking the order flow. Marked as a test: it never counts in the statistics.
    """
    from papertrader.trading.engine import TradingRefused

    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    try:
        decision_id, idea_id = engine.create_test_idea(ticker)
        _placements(engine.place_orders(decision_id, qty_overrides={idea_id: qty}))
    except TradingRefused as exc:
        raise _fail(f"No order placed: {exc}.") from exc
    typer.echo("Check on it with: papertrader trade monitor")
    _show_notifications(runtime, start)


def _thesis_checks(runtime: Any, engine: Any) -> list[str]:
    """Fetch fresh news for held stocks, then review any with bad news (needs Claude)."""
    from papertrader.db.types import utcnow
    from papertrader.llm.client import ClaudeClient, make_anthropic
    from papertrader.llm.governor import CostGovernor
    from papertrader.trading.thesis import check_held_positions

    def claude() -> ClaudeClient | None:
        key = runtime.settings.anthropic_api_key
        if key is None:
            return None
        governor = CostGovernor(runtime.session_factory, runtime.config.budget)
        return ClaudeClient(make_anthropic(key.get_secret_value()), runtime.session_factory,
                            runtime.config.budget, governor)  # fmt: skip

    return asyncio.run(check_held_positions(
        config=runtime.config, settings=runtime.settings, sessions=runtime.session_factory,
        engine=engine, claude=claude, now=utcnow(),
    ))  # fmt: skip


def _monitor_once(runtime: Any, engine: Any, *, thesis: bool) -> None:
    report = engine.monitor()
    line = (f"equity ${report.equity:,.2f} ({report.day_change_pct:+.2%} today) | "
            f"opened {report.sync.opened or '-'} | closed {report.sync.closed or '-'}")  # fmt: skip
    if report.time_stops:
        line += f" | time stops {report.time_stops}"
    if report.kill_switch:
        line += " | KILL SWITCH ACTIVE"
    typer.echo(line)
    for warning in report.warnings:
        typer.secho(f"  ! {warning}", fg=typer.colors.YELLOW)
    if thesis:
        for note in _thesis_checks(runtime, engine):
            typer.echo(f"  {note}")


@trade_app.command("monitor")
def trade_monitor(
    loop: Annotated[bool, typer.Option(help="Keep checking until the market closes.")] = False,
    interval: Annotated[
        int | None, typer.Option(help="Minutes between checks (default from config).")
    ] = None,
    thesis: Annotated[
        bool, typer.Option(help="Review held stocks that get bad news (uses Claude).")
    ] = True,
) -> None:
    """Check fills, time stops, the kill switch and bad news on held stocks."""
    import time

    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    minutes = interval or runtime.config.schedule.monitor_interval_minutes
    while True:
        _monitor_once(runtime, engine, thesis=thesis)
        if not loop or not engine.broker.clock().is_open:
            break
        time.sleep(minutes * 60)
    _show_notifications(runtime, start)


@trade_app.command("close")
def trade_close(
    ticker: Annotated[str, typer.Argument(help="Stock to sell, e.g. AAPL.")],
    reason: Annotated[str, typer.Option(help="Why (recorded with the trade).")] = "closed by hand",
) -> None:
    """Sell an open position now with a market order (its stop and target are cancelled)."""
    import time

    from papertrader.db.models import ExitTrigger

    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    typer.echo(engine.exit_ticker(ticker, ExitTrigger.MANUAL, reason))
    time.sleep(3)
    report = engine.sync()
    if report.closed:
        typer.echo(f"Closed: {', '.join(report.closed)}")
    elif not engine.broker.clock().is_open:
        typer.echo("The market is closed: the sale will happen at the next open.")
    _show_notifications(runtime, start)


@trade_app.command("reconcile")
def trade_reconcile() -> None:
    """End of day: cancel entries that did not fill, record equity, write the summary."""
    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    summary = engine.end_of_day()
    if summary["expired"]:
        typer.echo(f"Unfilled entries cancelled: {', '.join(summary['expired'])}")
    _show_notifications(runtime, start)


@trade_app.command("pause")
def trade_pause(reason: Annotated[str, typer.Option(help="Why.")] = "paused by hand") -> None:
    """Stop placing new orders. Open positions keep their stops and targets."""
    _runtime, engine = _trading()
    engine.pause(reason)
    typer.echo("Trading paused. Resume with: papertrader trade resume")


@trade_app.command("resume")
def trade_resume() -> None:
    """Allow new orders again (also clears the kill switch)."""
    _runtime, engine = _trading()
    engine.resume()
    typer.echo("Trading resumed.")


@trade_app.command("day")
def trade_day(
    test_ticker: Annotated[
        str | None, typer.Option(help="Also buy one test share of this stock.")
    ] = "SPY",
    research: Annotated[
        bool, typer.Option(help="Run the agents and judge first (costs about $1-2).")
    ] = False,
    minutes: Annotated[int, typer.Option(help="How long to keep monitoring.")] = 20,
    interval: Annotated[int, typer.Option(help="Minutes between checks.")] = 2,
) -> None:
    """A full trading day, compressed: (research), orders, monitoring, exits, end of day.

    Run it while the US market is open (15:35-22:00 Polish time on most days). The test
    share is sold again at the end, so the account is left as it was apart from costs.
    """
    import time

    from papertrader.db.models import CycleKind, ExitTrigger
    from papertrader.db.types import utcnow
    from papertrader.trading.engine import TradingRefused

    runtime, engine = _trading()
    start = _latest_notification_id(runtime)
    if not engine.broker.clock().is_open:
        raise _fail("The market is closed. Run this between 09:35 and 16:00 New York time.")

    if research:
        from papertrader.ingest.context import open_context
        from papertrader.llm.client import ClaudeClient, make_anthropic
        from papertrader.llm.governor import CostGovernor
        from papertrader.research.cycle import run_cycle
        from papertrader.research.report import render

        key = runtime.settings.anthropic_api_key
        if key is None:
            raise _fail("--research needs ANTHROPIC_API_KEY in .env.")

        async def research_now() -> Any:
            governor = CostGovernor(
                runtime.session_factory, runtime.config.budget, cycle_cap_usd=3.0
            )
            claude = ClaudeClient(make_anthropic(key.get_secret_value()), runtime.session_factory,
                                  runtime.config.budget, governor)  # fmt: skip
            async with open_context(
                runtime.config, runtime.settings, runtime.session_factory
            ) as ctx:
                return await run_cycle(config=runtime.config, sessions=runtime.session_factory, claude=claude,
                                       as_of=utcnow(), kind=CycleKind.DAILY, sec=ctx.sec)  # fmt: skip

        typer.echo("1. Research (agents and judge)...")
        typer.echo(render(asyncio.run(research_now())))
    else:
        typer.echo("1. Research skipped (add --research to run the agents and judge).")

    typer.echo("\n2. Orders")
    test_trade_ticker = None
    try:
        _placements(engine.place_orders())
        if test_ticker:
            decision_id, idea_id = engine.create_test_idea(test_ticker)
            results = engine.place_orders(decision_id, qty_overrides={idea_id: 1})
            _placements(results)
            if any(r.status == "submitted" for r in results):
                test_trade_ticker = test_ticker.upper()
    except TradingRefused as exc:
        raise _fail(f"No orders placed: {exc}.") from exc

    typer.echo(f"\n3. Monitoring every {interval} min for {minutes} min")
    deadline = time.monotonic() + minutes * 60
    while True:
        _monitor_once(runtime, engine, thesis=True)
        if time.monotonic() >= deadline or not engine.broker.clock().is_open:
            break
        time.sleep(interval * 60)

    if test_trade_ticker:
        typer.echo(f"\n4. Selling the test share of {test_trade_ticker}")
        typer.echo(
            "  "
            + engine.exit_ticker(test_trade_ticker, ExitTrigger.MANUAL, "end of the simulated day")
        )
        time.sleep(5)
        engine.sync()

    typer.echo("\n5. End of day")
    summary = engine.end_of_day()
    if summary["expired"]:
        typer.echo(f"  unfilled entries cancelled: {', '.join(summary['expired'])}")
    _show_notifications(runtime, start)


# ----------------------------------------------------------------------------- telegram


def _telegram(need_chat: bool = True) -> tuple[Any, Any]:
    from papertrader.notify.service import make_client
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    if runtime.settings.telegram_bot_token is None:
        raise _fail("TELEGRAM_BOT_TOKEN is not set in .env. See README, section Telegram.")
    if need_chat and not runtime.settings.telegram_chat_id:
        raise _fail(
            "TELEGRAM_CHAT_ID is not set in .env. Run `papertrader telegram setup` to find it."
        )
    return runtime, make_client(runtime.settings)


def _flush(runtime: Any, client: Any) -> None:
    from papertrader.notify.telegram import flush_outbox

    report = flush_outbox(runtime.session_factory, client, str(runtime.settings.telegram_chat_id),
                          runtime.config.telegram)  # fmt: skip
    typer.echo(f"Sent {report.sent}, failed {report.failed}, dropped as too old {report.dropped}"
               + (" (stopped early; the rest goes next time)" if report.waiting else "") + ".")  # fmt: skip
    if report.setup_problem:
        raise _fail(f"{report.setup_problem}. Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env "
                    "(run `papertrader telegram setup`).")  # fmt: skip


@telegram_app.command("setup")
def telegram_setup() -> None:
    """Check the bot token and show the chat id to put in TELEGRAM_CHAT_ID."""
    from papertrader.notify.telegram import TelegramError

    _runtime, client = _telegram(need_chat=False)
    try:
        me = client.me()
        updates = client.updates(None, 0)
    except TelegramError as exc:
        raise _fail(f"{exc}. Check TELEGRAM_BOT_TOKEN.") from exc
    typer.echo(f"Bot: @{me.get('username')} ({me.get('first_name')}) - the token works.")
    chats = {}
    for update in updates:
        chat = (update.get("message") or {}).get("chat") or {}
        if chat.get("id") is not None:
            chats[str(chat["id"])] = chat.get("first_name") or chat.get("title") or ""
    if not chats:
        typer.echo(f"No messages yet. In Telegram, open @{me.get('username')}, press Start or send 'hi', "
                   "then run this command again.")  # fmt: skip
        return
    for chat_id, name in chats.items():
        typer.echo(f"Chat {name}: TELEGRAM_CHAT_ID={chat_id}")
    typer.echo("Put that line in .env, then restart the app: docker compose up -d")


@telegram_app.command("test")
def telegram_test() -> None:
    """Send one sample message of every type, marked [TEST]."""
    from datetime import timedelta

    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import new_york_date
    from papertrader.notify import messages
    from papertrader.notify.reports import BriefTrade, format_brief, format_weekly
    from papertrader.notify.telegram import TelegramError

    runtime, client = _telegram()
    now = utcnow()
    samples = {
        "Morning brief": format_brief(new_york_date(now), "Sample: rates steady, tech leading, earnings season quiet.", [
            BriefTrade(1, "buy", "NVDA", 0.82, 141.0, 142.5, 150.6, 137.8, "Strong data-centre demand. More text.", "proposed"),
            BriefTrade(2, "buy", "JPM", 0.61, 149.0, 150.5, 159.0, 145.5, "Loan growth picking up.", "below_threshold"),
        ], ["AAPL +1.2%"]),
        "Trade executed": messages.trade_executed(side="buy", qty=20, ticker="NVDA", price=142.10, confidence=0.82,
                                                  reason="Strong data-centre demand"),
        "Sell signal": messages.sell_signal(ticker="NVDA", trigger="target", reason="take-profit at 150.60 filled"),
        "Trade closed": messages.trade_closed(ticker="NVDA", exit_price=150.60, pnl_usd=170.0, pnl_pct=0.0598,
                                              excess_pct=0.049, opened=now - timedelta(days=3), closed=now,
                                              trigger="target", right=["earnings", "technicals"], wrong=["contrarian"]),
        "End of day": messages.eod_summary(day=now, equity=100_420.0, day_pnl=320.0, day_pnl_pct=0.0032,
                                           total_pct=0.0042, spy_total_pct=0.0031, win_rate=0.6, closed_trades=5,
                                           positions=[("AAPL", 9_800.0, 0.012)]),
        "Weekly": format_weekly(end=new_york_date(now), closed=5, wins=3, pnl=640.0, excess=0.004,
                                leaderboard=[("earnings", 12, 0.58), ("technicals", 20, 0.51), ("contrarian", 9, 0.44)],
                                model_line="pm-20261116 not promoted, daily IC -0.013", spend_week=6.40,
                                spend_parts={"agents": 4.10, "judge": 2.30}, spend_month=21.70, budget=100.0),
        "Alert": messages.alert("KILL SWITCH: account down -3.1% today. Trading paused (sample)."),
    }  # fmt: skip
    failures = 0
    for name, text in samples.items():
        try:
            client.send(str(runtime.settings.telegram_chat_id), "[TEST] " + text)
            typer.echo(f"  sent: {name}")
        except TelegramError as exc:
            failures += 1
            typer.secho(f"  FAILED: {name}: {exc}", fg=typer.colors.RED)
    if failures:
        raise typer.Exit(code=1)
    typer.echo("All 7 message types sent. Now try /status and /help in the chat with your bot "
               "(the app container must be running: docker compose up -d).")  # fmt: skip


@telegram_app.command("send")
def telegram_send() -> None:
    """Send the messages waiting in the outbox now."""
    runtime, client = _telegram()
    _flush(runtime, client)


@telegram_app.command("brief")
def telegram_brief() -> None:
    """Send today's morning brief now (from today's daily research run)."""
    from papertrader.db.types import utcnow
    from papertrader.notify.outbox import queue
    from papertrader.notify.reports import build_brief

    runtime, client = _telegram()
    with runtime.session_factory() as session:
        text = build_brief(session, runtime.config, utcnow())
        if text is None:
            raise _fail("No daily research run today, so there is no brief to send.")
        queue(session, "morning_brief", text)
        session.commit()
    _flush(runtime, client)


@telegram_app.command("weekly")
def telegram_weekly() -> None:
    """Send the weekly summary now."""
    from papertrader.db.types import utcnow
    from papertrader.notify.outbox import queue
    from papertrader.notify.reports import build_weekly

    runtime, client = _telegram()
    with runtime.session_factory() as session:
        queue(session, "weekly", build_weekly(session, runtime.config, utcnow()))
        session.commit()
    _flush(runtime, client)


@telegram_app.command("listen")
def telegram_listen() -> None:
    """Answer bot commands and send messages in this window, until Ctrl+C.

    Not needed when the app container is running: it does this all the time.
    """
    from papertrader.notify.bot import CommandBot
    from papertrader.notify.service import make_broker_factory
    from papertrader.notify.telegram import TelegramError

    runtime, client = _telegram()
    bot = CommandBot(runtime.session_factory, runtime.config, client, str(runtime.settings.telegram_chat_id),
                     broker=make_broker_factory(runtime.settings, runtime.config, runtime.system))  # fmt: skip
    typer.echo("Listening. Send /help to your bot. Ctrl+C to stop.")
    try:
        while True:
            try:
                answered = bot.poll_once()
                if answered:
                    typer.echo(f"answered {answered} command(s)")
                _flush(runtime, client)
            except TelegramError as exc:
                typer.echo(f"Telegram problem: {exc}; retrying")
    except KeyboardInterrupt:
        typer.echo("Stopped.")


# ----------------------------------------------------------------------------- jobs


def _jobs() -> Any:
    from papertrader.runtime import bootstrap
    from papertrader.scheduler.jobs import Jobs

    try:
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    return Jobs(runtime)


@jobs_app.command("list")
def jobs_list() -> None:
    """The schedule (New York time) and how each job went today."""
    from sqlalchemy import select

    from papertrader.db.models import JobRun
    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import NEW_YORK, at_new_york, new_york_date

    jobs = _jobs()
    now = utcnow()
    day = new_york_date(now)
    cfg = jobs.config.schedule
    trading = jobs.trading_day(day)
    if trading is None:
        typer.echo(f"Today ({day:%a %d %b}) the market is closed.")
    else:
        typer.echo(f"Today ({day:%a %d %b}) the market is open "
                   f"{trading.open.astimezone(NEW_YORK):%H:%M}-{trading.close.astimezone(NEW_YORK):%H:%M} New York time.")  # fmt: skip
    from datetime import time as time_type
    from datetime import timedelta

    start, end = at_new_york(day, time_type(0)), at_new_york(day + timedelta(days=1), time_type(0))
    with jobs.sessions() as session:
        runs = session.scalars(select(JobRun).where(JobRun.scheduled_for >= start, JobRun.scheduled_for < end)
                               .order_by(JobRun.id)).all()  # fmt: skip
    latest = {run.job_name: run for run in runs}
    typer.echo(f"\nSystem {jobs.system}" + ("" if jobs.specs else ": no scheduled jobs yet"))
    typer.echo(f"\n{'job':<18}{'when':<16}{'today':<11}what it does")
    for spec in jobs.specs:
        if spec.at is None:
            when = f"every {cfg.monitor_interval_minutes} min"
        elif spec.weekly:
            when = f"{cfg.weekly_day} {spec.at(jobs.config):%H:%M}"
        else:
            when = f"{spec.at(jobs.config):%H:%M}"
        run = latest.get(spec.name)
        state = run.status.value if run else "-"
        typer.echo(f"{spec.name:<18}{when:<16}{state:<11}{spec.title}")
    typer.echo("\nRun one now with: papertrader jobs run NAME")


@jobs_app.command("run")
def jobs_run(
    name: Annotated[str, typer.Argument(help="Job name, from `papertrader jobs list`.")],
) -> None:
    """Run one job now (also on a weekend or holiday). Recorded like a scheduled run."""
    jobs = _jobs()
    names = [spec.name for spec in jobs.specs]
    if name not in names:
        raise _fail(
            f"unknown job {name} for system {jobs.system}. Jobs: {', '.join(names) or 'none'}"
        )
    start = _latest_notification_id(jobs.runtime)
    outcome = jobs.run(name, manual=True)
    colour = {"succeeded": typer.colors.GREEN, "failed": typer.colors.RED}.get(outcome.status)
    typer.secho(
        f"{name}: {outcome.status}" + (f" - {outcome.detail}" if outcome.detail else ""), fg=colour
    )
    for key in ("placements", "exits", "warnings", "notes", "weights"):
        for line in outcome.details.get(key) or []:
            typer.echo(f"  {line}")
    _show_notifications(jobs.runtime, start)
    if outcome.status == "failed":
        raise typer.Exit(code=1)


@jobs_app.command("history")
def jobs_history(
    days: Annotated[int, typer.Option(help="How many days back.")] = 3,
    monitor: Annotated[bool, typer.Option(help="Include the 10-minute monitor runs.")] = False,
) -> None:
    """Recent job runs: when, how long, result."""
    from datetime import timedelta

    from sqlalchemy import select

    from papertrader.db.models import JobRun
    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import NEW_YORK

    jobs = _jobs()
    query = select(JobRun).where(JobRun.scheduled_for >= utcnow() - timedelta(days=days))
    if not monitor:
        query = query.where(JobRun.job_name != "monitor")
    with jobs.sessions() as session:
        runs = session.scalars(query.order_by(JobRun.scheduled_for)).all()
        for run in runs:
            took = (f"{(run.finished_at - run.started_at).total_seconds():.0f}s"
                    if run.finished_at and run.started_at else "")  # fmt: skip
            summary = run.error or (run.details or {}).get("summary", "")
            typer.echo(f"{run.scheduled_for.astimezone(NEW_YORK):%a %d %b %H:%M}  {run.job_name:<18}"
                       f"{run.status.value:<10}{took:>6}  {str(summary)[:110]}")  # fmt: skip
    if not runs:
        typer.echo("No job runs yet. They start once the app is running: docker compose up -d")


def _split(value: str | None) -> list[str] | None:
    return [part.strip() for part in value.split(",") if part.strip()] if value else None


def _ingest(mode: str, **options: object) -> None:
    """Shared body of the ingest commands: run the steps, print a summary table."""
    from papertrader.ingest.context import open_context
    from papertrader.ingest.pipeline import (
        STEPS,
        SelectionError,
        StepResult,
        coverage,
        run_backfill,
        run_daily,
    )
    from papertrader.runtime import bootstrap

    only = options.get("only")
    if isinstance(only, list):
        unknown = sorted(set(only) - set(STEPS))
        if unknown:
            raise _fail(f"unknown step(s) {', '.join(unknown)}. Steps: {', '.join(STEPS)}")
    try:
        # These commands are run by a person at a terminal: plain lines, not JSON.
        runtime = bootstrap(migrate=True, log_format="console")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc

    async def go() -> list[StepResult]:
        async with open_context(runtime.config, runtime.settings, runtime.session_factory) as ctx:
            if mode == "status":
                for name, rows, span in coverage(ctx):
                    typer.echo(f"{name:<24}{rows:>10,}  {span}")
                return []
            if mode == "daily":
                return await run_daily(ctx, only=only)  # type: ignore[arg-type]
            return await run_backfill(ctx, **options)  # type: ignore[arg-type]

    try:
        results = asyncio.run(go())
    except SelectionError as exc:
        raise _fail(str(exc)) from exc
    if not results:
        return

    typer.echo(f"\n{'step':<14}{'result':<9}{'new/changed':>12}{'requests':>10}{'time':>8}  notes")
    for result in results:
        colour = {"ok": typer.colors.GREEN, "failed": typer.colors.RED}.get(result.status)
        line = (
            f"{result.name:<14}{result.status:<9}{result.rows:>12,}{result.requests:>10,}"
            f"{result.seconds:>7.0f}s  {result.detail}"
        )
        typer.secho(line, fg=colour)
    if any(result.status == "failed" for result in results):
        raise _fail("\nSome steps failed. They can be re-run safely; finished work is kept.")
    typer.echo("\nDone. Running the same command again only fetches what is new.")


@ingest_app.command("backfill")
def ingest_backfill(
    years: Annotated[
        int | None, typer.Option(help="Years of history (default: backfill.years in config.yaml).")
    ] = None,
    tickers: Annotated[
        str | None, typer.Option(help="Only these tickers, comma-separated, e.g. AAPL,MSFT,JPM.")
    ] = None,
    limit: Annotated[
        int | None, typer.Option(help="Only this many tickers, spread across sectors.")
    ] = None,
    only: Annotated[
        str | None, typer.Option(help="Only these steps, comma-separated (see `ingest steps`).")
    ] = None,
) -> None:
    """Load historical data. Safe to interrupt and re-run: it continues where it stopped."""
    from papertrader.config import get_config

    try:
        default_years = get_config().backfill.years
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    _ingest(
        "backfill", years=years or default_years, tickers=_split(tickers), limit=limit,
        only=_split(only),
    )  # fmt: skip


@ingest_app.command("daily")
def ingest_daily(
    only: Annotated[str | None, typer.Option(help="Only these steps, comma-separated.")] = None,
) -> None:
    """Fetch everything new since the last run, for the whole universe."""
    _ingest("daily", only=_split(only))


@ingest_app.command("status")
def ingest_status() -> None:
    """Show how much data is stored and which dates it covers."""
    _ingest("status")


@ingest_app.command("steps")
def ingest_steps() -> None:
    """List the ingestion steps and the key each one needs."""
    needs = {
        "universe": "none (SEC_USER_AGENT adds SEC identifiers)",
        "cusip_map": "SEC_USER_AGENT", "bars": "ALPACA keys", "news": "ALPACA keys",
        "finnhub_news": "FINNHUB_API_KEY (optional)", "filings": "SEC_USER_AGENT",
        "insiders": "SEC_USER_AGENT", "holdings_13f": "SEC_USER_AGENT",
        "earnings": "FINNHUB_API_KEY (optional)", "macro": "FRED_API_KEY (optional)",
        "market_caps": "FINNHUB_API_KEY (optional)", "dedupe": "none",
    }  # fmt: skip
    for name, need in needs.items():
        typer.echo(f"{name:<14}{need}")


if __name__ == "__main__":
    app()


# --------------------------------------------------------------------------- system B


def _system_b() -> Any:
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console", system="B")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    return runtime


@app.command()
def switches() -> None:
    """System B: which switches are on, and the state of calibration and pruning."""
    from sqlalchemy import select

    from papertrader.b.models import Calibration
    from papertrader.b.pruning import records
    from papertrader.db.types import utcnow

    runtime = _system_b()
    decision = runtime.config.decision
    labels = {
        "1_confidence": "1  confidence: no pattern model, calibration, abstain",
        "2_risk": "2  risk: ATR stops/targets, risk sizing, SPY 200-day filter",
        "3_veto": "3  review that may only remove or shrink trades",
        "4_pruning": "4  leave out agents worse than a coin flip",
        "5_insiders": "5  insider cluster buying",
        "6_sector_relative": "6  against the sector fund",
        "7_cost_band": "7  skip trades whose edge does not beat costs",
        "8_options": "8  options data (MarketData.app, paid)",
        "9_analysts": "9  analyst data (FMP, paid)",
        "10_meta_label": "10 meta-labelling",
    }
    for key, on in decision.switches().items():
        typer.echo(f"  {'ON ' if on else 'off'}  {labels[key]}")
    typer.echo(
        f"  {'ON ' if decision.fable_shadow.enabled else 'off'}  the Fable test (never trades)"
    )
    with runtime.session_factory() as session:
        latest = session.scalars(
            select(Calibration).order_by(Calibration.id.desc()).limit(1)
        ).first()
    typer.echo(
        "Calibration      : "
        + (latest.note if latest else "not fitted yet (it is fitted at the judge's run)")
    )
    if decision.pruning.enabled:
        found = records(runtime.engine, decision.pruning, utcnow())
        dropped = sorted(a for a, r in found.items() if not r.keep)
        typer.echo("Left-out agents  : " + (", ".join(dropped) if dropped else "none"))


@backtest_app.command("insiders")
def backtest_insiders() -> None:
    """Replay the insider cluster rule (switch 5) over the stored Form 4 filings."""
    from papertrader.b.backtest import run
    from papertrader.db.types import utcnow

    runtime = _system_b()
    with runtime.session_factory() as session:
        row = run(session, runtime.config, utcnow())
        session.commit()
    result = row.result
    typer.echo(
        f"Clusters found: {result['events']}"
        + (f" ({result['first']} to {result['last']})" if result.get("first") else "")
    )
    typer.echo("Average return against the sector fund (and SPY), with the share that beat it:")
    for half in ("earlier", "later", "all"):
        for horizon in (5, 20, 60):
            sector = result.get(f"{half}_{horizon}d_sector", {})
            spy = result.get(f"{half}_{horizon}d_spy", {})
            if not sector.get("n"):
                continue
            ci = sector.get("ci90")
            band = f", 90% interval {ci[0]:+.2%} to {ci[1]:+.2%}" if ci else ""
            typer.echo(f"  {half:<8}{horizon:>3} days: {sector['mean_excess']:+.2%} vs sector{band}; "
                       f"{spy.get('mean_excess', 0):+.2%} vs SPY; beat the sector {sector['hit_rate']:.0%} "
                       f"(n={sector['n']})")  # fmt: skip
    typer.secho("Verdict: " + row.verdict, bold=True)


@app.command("paid-data-check")
def paid_data_check(ticker: str = "AAPL") -> None:
    """System B: one real call to each paid data service whose key is set, to verify it."""
    import httpx

    from papertrader.b import paid
    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import new_york_date

    runtime = _system_b()
    settings = runtime.settings
    if settings.marketdata_api_key is None and settings.fmp_api_key is None:
        typer.echo(
            "No MARKETDATA_API_KEY or FMP_API_KEY in .env: nothing to check (and nothing is paid for)."
        )
        return
    with httpx.Client() as client:
        if settings.marketdata_api_key is not None:
            try:
                view = paid.fetch_options(
                    client, settings.marketdata_api_key.get_secret_value(), ticker
                )
                typer.secho(f"MarketData.app OK: {ticker}: {view.summary()}", fg=typer.colors.GREEN)
            except paid.PaidDataError as exc:
                typer.secho(f"MarketData.app problem: {exc}", fg=typer.colors.RED)
        if settings.fmp_api_key is not None:
            try:
                grades = paid.fetch_analysts(client, settings.fmp_api_key.get_secret_value(), ticker,
                                             new_york_date(utcnow()), price=None, month_ago_eps=None)  # fmt: skip
                typer.secho(f"FMP OK: {ticker}: {grades.summary()}", fg=typer.colors.GREEN)
            except paid.PaidDataError as exc:
                typer.secho(f"FMP problem: {exc}", fg=typer.colors.RED)


@app.command()
def scanner(days: int = 30) -> None:
    """System B: today's intraday plans and the scanner's track record (shadow and live)."""
    from datetime import timedelta

    from sqlalchemy import select

    from papertrader.b.models import IntradayPlan
    from papertrader.b.scanner import results
    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import NEW_YORK, new_york_date

    runtime = _system_b()
    cfg = runtime.config.decision.intraday
    typer.echo(f"Scanner: {'ON' if cfg.enabled else 'off'}, mode {cfg.mode}, every {cfg.interval_minutes} minutes "
               f"{cfg.start:%H:%M}-{cfg.end:%H:%M} New York")  # fmt: skip
    today = new_york_date(utcnow())
    with runtime.session_factory() as session:
        plans = session.scalars(
            select(IntradayPlan).where(IntradayPlan.day == today).order_by(IntradayPlan.id)
        ).all()
        record = results(session, today - timedelta(days=days))
    typer.echo(f"Today: {len(plans)} plan(s)")
    for p in plans:
        result = (
            f", result {p.net_return_pct:+.2%} ({p.exit_reason})"
            if p.net_return_pct is not None
            else ""
        )
        typer.echo(f"  {p.created_at.astimezone(NEW_YORK):%H:%M} {p.ticker:<6} {p.rule:<9} {p.status:<8} "
                   f"conf {p.confidence:.0%}{result}{' - ' + p.note if p.note else ''}")  # fmt: skip
    typer.echo(f"Last {days} days:")
    for mode, r in record.items():
        if not r["plans"]:
            continue
        average = f"{r['average_net']:+.2%}" if r["average_net"] is not None else "n/a"
        gap = (
            f"{r['median_feed_gap_bps']:.1f} bps"
            if r["median_feed_gap_bps"] is not None
            else "not measured yet"
        )
        typer.echo(f"  {mode}: {r['plans']} plans, {r['traded']} would have filled/filled, {r['wins']} won, "
                   f"average {average} after costs, total {r['sum_net']:+.2%}; live-feed price gap {gap}")  # fmt: skip
    typer.echo(
        "Live feed: IEX (free). A median gap above 5 bps, or many plans that do not fill, "
        "would make the $99/month SIP feed worth considering."
    )


@app.command()
def postmortems(days: int = 7) -> None:
    """System B: the "why did it move?" cases of the last days, and the lessons check."""
    from datetime import timedelta

    from sqlalchemy import select

    from papertrader.b.models import Backtest, PostMortem
    from papertrader.db.types import utcnow
    from papertrader.ingest.timeutil import new_york_date

    runtime = _system_b()
    pm = runtime.config.decision.postmortems
    typer.echo(f"Post-mortems: {'ON' if pm.enabled else 'off'}; lessons shown to the judge: "
               f"{'ON' if pm.apply_to_judge else 'off'}")  # fmt: skip
    since = new_york_date(utcnow()) - timedelta(days=days)
    with runtime.session_factory() as session:
        cases = session.scalars(select(PostMortem).where(PostMortem.day >= since)
                                .order_by(PostMortem.day.desc(), PostMortem.id)).all()  # fmt: skip
        check = session.scalars(select(Backtest).where(Backtest.kind == "lessons_eval")
                                .order_by(Backtest.ran_at.desc()).limit(1)).first()  # fmt: skip
        total = len(
            session.scalars(select(PostMortem.id).where(PostMortem.retired.is_(False))).all()
        )
    typer.echo(f"{len(cases)} case(s) in the last {days} days; {total} kept in the library")
    for c in cases:
        top = c.causes[0]["cause"] if c.causes else "unclear"
        typer.echo(f"  {c.day:%d %b} {c.ticker:<6} {c.kind:<12} {c.move_pct:+.1%} · decision {c.decision_quality:<7} "
                   f"· {c.evidence:<9} · {top[:70]}")  # fmt: skip
    typer.echo("Lessons check: " + (check.verdict if check else "not run yet (monthly)"))


# --------------------------------------------------------------------------- the experiment


def _views() -> Any:
    from papertrader.hub import open_views
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(log_format="console", system="A")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    return runtime, open_views(runtime.settings)


@experiment_app.command("report")
def experiment_report() -> None:
    """A vs B vs C vs SPY since the start, as pre-registered (docs/PREREGISTRATION.md)."""
    from papertrader.db.types import utcnow
    from papertrader.experiment.measure import compare, get_start, report_text
    from papertrader.experiment.switches import review, review_text

    runtime, views = _views()
    engines = {name: view.engine for name, view in views.items()}
    start = get_start(engines["A"])
    now = utcnow()
    typer.echo(report_text(compare(engines, runtime.config, start, now), runtime.config))
    if start is not None and "B" in engines:
        typer.echo("")
        typer.echo(review_text(review(engines["B"], runtime.config, start, now)))


@experiment_app.command("start")
def experiment_start(
    day: Annotated[
        str | None, typer.Option("--date", help="YYYY-MM-DD (default: today, New York)")
    ] = None,
    clear_old_equity: Annotated[
        bool,
        typer.Option(
            "--clear-old-equity",
            help="Delete each system's equity history from before the start, so its own "
            "'since start' figures begin at the new $25,000 (after resetting the paper accounts).",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation.")] = False,
) -> None:
    """Record the experiment's official start date (the reports measure from it)."""
    from datetime import date as date_type

    from sqlalchemy import delete

    from papertrader.db import models as m
    from papertrader.db.types import utcnow
    from papertrader.experiment.measure import get_start, set_start
    from papertrader.ingest.timeutil import at_new_york, new_york_date

    now = utcnow()
    try:
        start = date_type.fromisoformat(day) if day else new_york_date(now)
    except ValueError as exc:
        raise _fail(f"--date must look like 2026-12-07 ({exc})") from exc
    _, views = _views()
    previous = get_start(views["A"].engine)
    what = f"Record {start:%a %d %b %Y} as the start of the experiment"
    if previous is not None:
        what += f" (replacing {previous:%d %b %Y})"
    if clear_old_equity:
        what += ", and delete every system's equity history from before that day"
    if not yes and not typer.confirm(what + "?"):
        raise typer.Exit(code=1)
    set_start(views["A"].engine, start, now)
    typer.echo(f"Experiment start recorded: {start:%a %d %b %Y}.")
    if clear_old_equity:
        from datetime import time as time_type

        cutoff = at_new_york(start, time_type(0))
        for name, view in views.items():
            with view.sessions() as session:
                gone = session.execute(
                    delete(m.EquitySnapshot).where(m.EquitySnapshot.ts < cutoff)
                ).rowcount
                session.commit()
            typer.echo(f"  {name}: {gone} older equity record(s) deleted")


# --------------------------------------------------------------------------- system C


@backtest_app.command("c")
def backtest_c(
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Download the price history again.")
    ] = False,
) -> None:
    """System C's 20-year backtest: settings chosen on 2004-2015, tested once on 2016 to today."""
    import json
    from datetime import date as date_type

    import httpx

    from papertrader.c import backtest as bt
    from papertrader.c.data import TBILL, DataError, fetch_tbill, fetch_tiingo, frames, store
    from papertrader.c.models import BacktestRun, Price
    from papertrader.db.types import utcnow
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(migrate=True, log_format="console", system="C")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    settings, cfg = runtime.settings, runtime.config.portfolio
    tickers = sorted(
        {f.ticker for f in cfg.funds}
        | {f.stand_in for f in cfg.funds if f.stand_in}
        | {"SPY", "IEF"}
    )
    from sqlalchemy import func, select

    with runtime.session_factory() as session:
        have = session.scalar(select(func.count(Price.id)).where(Price.source == "tiingo")) or 0
    if refresh or not have:
        if settings.tiingo_api_key is None:
            raise _fail(
                "TIINGO_API_KEY is not set in .env (free at tiingo.com): it is needed for the price history."
            )
        start = date_type(2003, 1, 1)
        with httpx.Client() as client, runtime.session_factory() as session:
            for ticker in tickers:
                try:
                    rows = fetch_tiingo(
                        client, settings.tiingo_api_key.get_secret_value(), ticker, start
                    )
                except DataError as exc:
                    raise _fail(str(exc)) from exc
                typer.echo(f"  {ticker}: {len(rows)} days")
                store(session, "tiingo", rows)
                session.commit()
            if settings.fred_api_key is not None:
                try:
                    store(
                        session,
                        "fred",
                        fetch_tbill(client, settings.fred_api_key.get_secret_value(), start),
                    )
                    session.commit()
                except DataError as exc:
                    typer.echo(f"  T-bill rate not loaded ({exc}); BIL is used where it exists")
    with runtime.session_factory() as session:
        prices = frames(session, "tiingo", tickers)
        rate = frames(session, "fred", [TBILL])["close"]
    if prices["close"].empty:
        raise _fail("no price history stored yet")
    tbill = rate.get(TBILL)
    typer.echo("Running (a few minutes)...")
    result = bt.walk_forward(prices, cfg, tbill)
    if "error" in result:
        raise _fail(result["error"])
    with runtime.session_factory() as session:
        session.add(BacktestRun(ran_at=utcnow(), data_from=prices["close"].index[0], data_to=prices["close"].index[-1],
                                chosen=result["chosen"], result=json.loads(json.dumps(result, default=str)),
                                verdict=result["verdict"]))  # fmt: skip
        session.commit()

    def row(name: str, s: dict[str, Any] | None) -> str:
        if not s:
            return f"  {name:<14} n/a"
        return (f"  {name:<14} {s['cagr']:+6.1%} a year  Sharpe {s['sharpe']:5.2f}  worst fall {s['max_drawdown']:6.1%}  "
                f"worst year {s['worst_year']:+6.1%}")  # fmt: skip

    for period, label in (
        ("in_sample", "2004-2015 (settings chosen here)"),
        ("out_of_sample", "2016 to today (unseen)"),
    ):
        typer.echo(f"\n{label}:")
        typer.echo(row("C", result["c"][period]))
        typer.echo(row("SPY", result["spy"][period]))
        typer.echo(row("60/40", result["sixty_forty"][period]))
    typer.echo(f"\nChosen settings: {result['chosen']}")
    typer.echo("Upgrades (on only if they helped in BOTH periods):")
    for name, u in result["upgrades"].items():
        typer.echo(f"  {name:<16} {'switch ON' if u['recommend'] else 'keep off'}")
    sleeve = result["sleeve"]
    typer.echo(f"Daily chart trades: {'switch ON (then shadow first)' if sleeve['recommend'] else 'keep off'}"
               f" ({sleeve['out_of_sample']['trades']} trades on the unseen years)")  # fmt: skip
    typer.secho("Verdict: " + result["verdict"], bold=True)
    typer.echo("Send me this output; I will set config/c.yaml from it.")


@app.command()
def portfolio() -> None:
    """System C: the latest weekly plan, what it holds, and its state."""
    from sqlalchemy import select

    from papertrader.c.live import STATE_KEY, sleeve_record
    from papertrader.c.models import Plan
    from papertrader.db.state import get_state
    from papertrader.runtime import bootstrap

    try:
        runtime = bootstrap(log_format="console", system="C")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc
    with runtime.session_factory() as session:
        plan = session.scalars(select(Plan).order_by(Plan.signal_day.desc()).limit(1)).first()
        state = get_state(session, STATE_KEY)
        record = sleeve_record(session)
    typer.echo(
        "State: "
        + (
            f"{state['state']} (peak equity ${float(state['peak']):,.0f})"
            if state
            else "no plan yet"
        )
    )
    if plan is None:
        typer.echo("No weekly plan yet: the first one is made after Friday's close.")
        return
    typer.echo(
        f"Latest plan: signals {plan.signal_day:%a %d %b}, orders {plan.trade_day:%a %d %b}, {plan.status}"
    )
    for ticker, weight in sorted(plan.targets.items(), key=lambda kv: -kv[1]):
        typer.echo(f"  {ticker:<5} {weight:6.1%}")
    if record["trades"]:
        typer.echo(f"Daily chart trades (shadow): {record['trades']} done, {record['wins']} won, "
                   f"average {record['average']:+.2%} after costs")  # fmt: skip


# --------------------------------------------------------------------------- system D


def _system_d() -> Any:
    from papertrader.runtime import bootstrap

    try:
        return bootstrap(migrate=True, log_format="console", system="D")
    except (ConfigError, LiveTradingForbiddenError) as exc:
        raise _fail(str(exc)) from exc


def _d_source(runtime: Any) -> Any:
    from papertrader.d.history import make_source

    source = make_source(runtime.settings, runtime.config.desk)
    if source is None:
        raise _fail("System D needs its own Alpaca paper keys first: add ALPACA_D_API_KEY and "
                    "ALPACA_D_SECRET_KEY to .env (docs/WINDOWS.md, section System D), then restart app-d.")  # fmt: skip
    return source


@d_data_app.command("estimate")
def d_data_estimate() -> None:
    """Measure a few sample days, then say how big the whole history gets and how long it takes."""
    from papertrader.d.estimate import estimate, save
    from papertrader.d.history import SourceError
    from papertrader.db.types import utcnow

    runtime = _system_d()
    source = _d_source(runtime)
    desk = runtime.config.desk
    folder = runtime.settings.d_store
    folder.mkdir(parents=True, exist_ok=True)
    try:
        result = estimate(desk, source, now=utcnow, echo=typer.echo, folder=folder)
    except SourceError as exc:
        raise _fail(str(exc)) from exc
    typer.echo("")
    for line in result.lines(desk.data.max_gb):
        typer.echo(line)
    typer.echo(f"\n(Saved to {save(result, folder, utcnow())}; {source.requests} requests used.)")


@d_data_app.command("download")
def d_data_download(
    minutes: Annotated[
        float, typer.Option(help="Stop after this many minutes (0: until the history is complete).")
    ] = 0,
    retry_empty: Annotated[
        list[str] | None,
        typer.Option(help="Ask again for the days of this dataset that came back empty."),
    ] = None,
) -> None:
    """Download what is missing (resumable; the nightly job does the same, time-limited)."""
    from papertrader.d.history import SourceError, run_download
    from papertrader.d.store import StoreBusyError, StoreFullError
    from papertrader.db.types import utcnow

    runtime = _system_d()
    source = _d_source(runtime)
    try:
        progress = run_download(runtime.settings, runtime.config.desk, runtime.session_factory, now=utcnow,
                                minutes=minutes or None, echo=typer.echo, source=source,
                                retry_empty=retry_empty or ())  # fmt: skip
    except (StoreBusyError, StoreFullError, SourceError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(progress.summary())


@d_data_app.command("news-check")
def d_data_news_check() -> None:
    """Ask Alpaca for headlines on a few dates: how far back does D's login get news?"""
    from datetime import date, time

    from papertrader.d.history import SourceError
    from papertrader.ingest.timeutil import at_new_york

    runtime = _system_d()
    source = _d_source(runtime)
    big = ["AAPL", "TSLA", "NVDA", "AMZN"]
    typer.echo(f"{'day':<12}{'AAPL TSLA NVDA AMZN':>22}{'all stocks':>12}")
    for day in (date(2016, 6, 1), date(2019, 6, 3), date(2022, 6, 1), date(2024, 6, 3), date(2025, 6, 2),
                date(2026, 3, 2), date(2026, 6, 1), date(2026, 11, 2)):  # fmt: skip
        start, end = at_new_york(day, time(0)), at_new_york(day, time(23, 59))
        try:
            few, every = len(source.news(big, start, end)), len(source.news([], start, end))
        except SourceError as exc:
            typer.echo(f"{day.isoformat():<12}  refused: {exc}")
            continue
        typer.echo(f"{day.isoformat():<12}{few:>22}{every:>12}")


@d_data_app.command("filings")
def d_data_filings() -> None:
    """Download the SEC's filings of every company and match them to D's stocks (the news of
    the backtest years; about 1.5 GB to download, then 10-30 minutes of reading)."""
    import polars as pl

    from papertrader.d.filings import FilingsError, refresh
    from papertrader.d.store import Store, StoreBusyError, StoreFullError

    runtime = _system_d()
    agent = runtime.settings.sec_user_agent
    if not agent:
        raise _fail("SEC_USER_AGENT is not set in .env (the SEC requires a contact on every request; "
                    "system A uses the same setting).")  # fmt: skip
    store = Store(runtime.settings.d_store, max_gb=runtime.config.desk.data.max_gb)
    try:
        with store.lock():
            mapping, filings = refresh(store, agent, echo=typer.echo)
    except (FilingsError, StoreFullError, StoreBusyError) as exc:
        raise _fail(str(exc)) from exc
    stocks = store.read("meta", "symbols").filter(pl.col("kind") == "stock").height
    by_ticker = mapping.filter(pl.col("how") == "ticker").height
    typer.echo(f"Matched {mapping['symbol'].n_unique():,} of {stocks:,} stocks to SEC companies ({by_ticker:,} "
               f"by ticker, {mapping.height - by_ticker:,} by name); {filings.height:,} filings since October 2015.")  # fmt: skip


@d_data_app.command("extra")
def d_data_extra() -> None:
    """Free extra data for the premium sleeves: Cboe VIX/VIX3M, FRED T-bills, Binance BTC/ETH."""
    from papertrader.d.extra import ExtraDataError, http_fetch, refresh
    from papertrader.d.store import Store, StoreBusyError
    from papertrader.db.types import utcnow

    runtime = _system_d()
    store = Store(runtime.settings.d_store, max_gb=runtime.config.desk.data.max_gb)
    typer.echo("Downloading the extra data (Cboe, FRED, Binance; free, no keys) ...")
    try:
        with store.lock():
            counts = refresh(store, http_fetch(), utcnow().date(), echo=typer.echo)
    except (ExtraDataError, StoreBusyError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(", ".join(f"{name}: {n:,} rows" for name, n in counts.items()))


@d_data_app.command("insiders")
def d_data_insiders() -> None:
    """The SEC's insider trades (Forms 4, 2013-2024, by quarter; free, about 600 MB) for lab v3."""
    from papertrader.d.extra import ExtraDataError, http_fetch
    from papertrader.d.insiders import InsiderDataError, refresh
    from papertrader.d.store import Store, StoreBusyError, StoreFullError
    from papertrader.db.types import utcnow

    runtime = _system_d()
    agent = runtime.settings.sec_user_agent
    if not agent:
        raise _fail("SEC_USER_AGENT is not set in .env (the SEC requires a contact on every request; "
                    "system A uses the same setting).")  # fmt: skip
    store = Store(runtime.settings.d_store, max_gb=runtime.config.desk.data.max_gb)
    typer.echo("Downloading the SEC's insider files (48 quarters; kept ones are skipped) ...")
    try:
        with store.lock():
            counts = refresh(store, http_fetch(120.0, agent), utcnow().date(), echo=typer.echo)
    except (ExtraDataError, InsiderDataError, StoreFullError, StoreBusyError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"{counts['quarters']} quarters kept ({counts['new']} new), "
               f"{counts['trades']:,} open-market trades.")  # fmt: skip


@d_data_app.command("status")
def d_data_status() -> None:
    """What the history covers: files, days, size, and survivorship."""
    from papertrader.d.estimate import load
    from papertrader.d.report import coverage
    from papertrader.d.store import Store

    runtime = _system_d()
    desk = runtime.config.desk
    store = Store(runtime.settings.d_store)
    for line in coverage(store, runtime.session_factory, desk.data.max_gb).lines():
        typer.echo(line)
    saved = load(runtime.settings.d_store)
    if saved:
        typer.echo(f"\nLast estimate ({saved['made_at'][:10]}): {saved['total_gb']:.1f} GB, "
                   f"about {saved['hours']:.1f} hours of downloading.")  # fmt: skip
    if not all(runtime.settings.alpaca_keys("D")):
        typer.secho("System D's Alpaca keys are not in .env yet (ALPACA_D_API_KEY, ALPACA_D_SECRET_KEY).",
                    fg=typer.colors.YELLOW)  # fmt: skip


@d_app.command("backtest")
def d_backtest(
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (default: the development start).")
    ] = "",
    end: Annotated[
        str, typer.Option(help="Last day, YYYY-MM-DD (default: the end of the check year).")
    ] = "",
    workers: Annotated[int, typer.Option(help="Years run side by side (processes).")] = 0,
    setup: Annotated[
        list[str] | None, typer.Option(help="Only these setups (repeat the option); default: all.")
    ] = None,
) -> None:
    """Run the playbook's setups over the history and print each setup's scorecard."""
    import os
    from datetime import date

    from papertrader.config import get_config, get_settings
    from papertrader.d.backtest import HoldoutError, run_backtest, save
    from papertrader.d.scorecard import lines
    from papertrader.d.store import Store
    from papertrader.db.types import utcnow

    settings, desk = get_settings(), get_config().desk
    unknown = set(setup or ()) - set(desk.research.setups)
    if unknown:
        raise _fail(f"unknown setups: {', '.join(sorted(unknown))} (see docs/D_PLAYBOOK.md)")
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
    except ValueError as exc:
        raise _fail(f"dates are written YYYY-MM-DD: {exc}") from exc
    count = workers or max(1, min(4, (os.cpu_count() or 2) - 1))
    store = Store(settings.d_store)
    typer.echo(f"Backtesting on {count} processes (a few minutes a year) ...")
    try:
        result = run_backtest(
            store, desk, first, last, workers=count, setups=setup or None, echo=typer.echo
        )
    except (HoldoutError, FileNotFoundError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    report = lines(result.trades, result.days, desk, result.start, result.end)
    saved = save(result, settings.d_store / "backtests", utcnow())
    report_path = saved.with_name(saved.name.replace("-trades.parquet", "-report.txt"))
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
    typer.echo("")
    for line in report:
        typer.echo(line)
    typer.echo(
        f"\n(Took {result.seconds / 60:.0f} minutes. Trades saved to {saved}; this report to {report_path}.)"
    )


@d_app.command("swing")
def d_swing(
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (default: the development start).")
    ] = "",
    end: Annotated[
        str, typer.Option(help="Last day, YYYY-MM-DD (default: the end of the check year).")
    ] = "",
    workers: Annotated[int, typer.Option(help="Years run side by side (processes).")] = 0,
) -> None:
    """Earnings drift held for days: the swing test after D2 (needs `d data filings`)."""
    import os
    from datetime import date

    from papertrader.config import get_config, get_settings
    from papertrader.d.backtest import HoldoutError
    from papertrader.d.store import Store
    from papertrader.d.swing import lines, run_swing, save
    from papertrader.db.types import utcnow

    settings, desk = get_settings(), get_config().desk
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
    except ValueError as exc:
        raise _fail(f"dates are written YYYY-MM-DD: {exc}") from exc
    count = workers or max(1, min(4, (os.cpu_count() or 2) - 1))
    typer.echo(f"Swing test on {count} processes ...")
    try:
        result = run_swing(
            Store(settings.d_store), desk, first, last, workers=count, echo=typer.echo
        )
    except (HoldoutError, FileNotFoundError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    report = lines(result.trades, desk, result.start, result.end)
    saved = save(result, settings.d_store / "backtests", utcnow())
    report_path = saved.with_name(saved.name.replace("-trades.parquet", "-report.txt"))
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
    typer.echo("")
    for line in report:
        typer.echo(line)
    typer.echo(
        f"\n(Took {result.seconds / 60:.0f} minutes. Trades saved to {saved}; this report to {report_path}.)"
    )


@d_app.command("lab")
def d_lab(
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (default: the development start).")
    ] = "",
    end: Annotated[
        str, typer.Option(help="Last day, YYYY-MM-DD (default: the end of the check year).")
    ] = "",
    only: Annotated[
        list[str] | None, typer.Option(help="Only these strategies (repeat); default: all.")
    ] = None,
) -> None:
    """The strategy lab: the pre-registered strategies of docs/D_LAB.md and their verdicts."""
    from datetime import date

    from papertrader.config import get_config, get_settings
    from papertrader.d.backtest import HoldoutError
    from papertrader.d.lab import STRATEGIES, lines, run_lab
    from papertrader.d.store import Store
    from papertrader.db.types import utcnow

    settings, desk = get_settings(), get_config().desk
    unknown = set(only or ()) - set(STRATEGIES)
    if unknown:
        raise _fail(f"unknown strategies: {', '.join(sorted(unknown))} (see docs/D_LAB.md)")
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
    except ValueError as exc:
        raise _fail(f"dates are written YYYY-MM-DD: {exc}") from exc
    typer.echo("Strategy lab (docs/D_LAB.md) ...")
    try:
        result = run_lab(
            Store(settings.d_store), desk, first, last, only=only or None, echo=typer.echo
        )
    except (HoldoutError, FileNotFoundError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    report = lines(result.trades, desk, result.start, result.end)
    folder = settings.d_store / "backtests"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"{utcnow():%Y%m%d-%H%M}"
    result.trades.write_parquet(folder / f"{stamp}-lab-trades.parquet", compression="zstd")
    (folder / f"{stamp}-lab-report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    typer.echo("")
    for line in report:
        typer.echo(line)
    typer.echo(f"\n(Trades and this report saved in {folder}.)")


@d_app.command("lab3")
def d_lab3(
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (default: the development start).")
    ] = "",
    end: Annotated[
        str, typer.Option(help="Last day, YYYY-MM-DD (default: the end of the check year).")
    ] = "",
    only: Annotated[
        list[str] | None, typer.Option(help="Only these strategies (repeat); default: both.")
    ] = None,
) -> None:
    """Lab v3: insider clusters and tender offers (docs/D_LAB.md) and their verdicts."""
    from datetime import date

    from papertrader.config import get_config, get_settings
    from papertrader.d.backtest import HoldoutError
    from papertrader.d.lab3 import STRATEGIES, lines3, run_lab3
    from papertrader.d.store import Store
    from papertrader.db.types import utcnow

    settings, desk = get_settings(), get_config().desk
    unknown = set(only or ()) - set(STRATEGIES)
    if unknown:
        raise _fail(
            f"unknown strategies: {', '.join(sorted(unknown))} (lab v3 has {', '.join(STRATEGIES)})"
        )
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
    except ValueError as exc:
        raise _fail(f"dates are written YYYY-MM-DD: {exc}") from exc
    typer.echo("Lab v3 (docs/D_LAB.md) ...")
    try:
        result = run_lab3(
            Store(settings.d_store), desk, first, last, only=only or None, echo=typer.echo
        )
    except (HoldoutError, FileNotFoundError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    report = lines3(result.trades, desk, result.start, result.end)
    folder = settings.d_store / "backtests"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"{utcnow():%Y%m%d-%H%M}"
    result.trades.write_parquet(folder / f"{stamp}-lab3-trades.parquet", compression="zstd")
    (folder / f"{stamp}-lab3-report.txt").write_text("\n".join(report) + "\n", encoding="utf-8")
    typer.echo("")
    for line in report:
        typer.echo(line)
    typer.echo(f"\n(Trades and this report saved in {folder}.)")


@d_app.command("machine")
def d_machine(
    start: Annotated[
        str, typer.Option(help="First day, YYYY-MM-DD (default: the development start).")
    ] = "",
    end: Annotated[
        str, typer.Option(help="Last day, YYYY-MM-DD (default: the end of the check year).")
    ] = "",
    sleeve: Annotated[
        list[str] | None,
        typer.Option(help="Combine these sleeves (repeat); default: the ones that pass."),
    ] = None,
    open_holdout: Annotated[
        bool,
        typer.Option("--open-holdout", help="Run on through the sealed years, once (recorded)."),
    ] = False,
) -> None:
    """The premium sleeves of lab v2 and the machine that combines them (docs/D_LAB.md)."""
    from datetime import date

    from papertrader.config import get_config, get_settings
    from papertrader.d.backtest import HoldoutError
    from papertrader.d.machine import MissingDataError, lines, run_machine
    from papertrader.d.store import Store
    from papertrader.db.types import utcnow

    settings, desk = get_settings(), get_config().desk
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
    except ValueError as exc:
        raise _fail(f"dates are written YYYY-MM-DD: {exc}") from exc
    typer.echo("The machine (docs/D_LAB.md, lab v2) ...")
    store = Store(settings.d_store)
    if open_holdout:
        from papertrader.d.machine import record_holdout

        earlier = record_holdout(store, sleeve or [], utcnow())
        if earlier:
            typer.secho(f"The holdout was already opened ({earlier}). If the rules changed since, this is "
                        "no longer a clean test.", fg=typer.colors.YELLOW)  # fmt: skip
    try:
        result = run_machine(store, desk, first, last, sleeves=sleeve or None, holdout=open_holdout,
                             echo=typer.echo)  # fmt: skip
    except (HoldoutError, MissingDataError, FileNotFoundError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    report = lines(result, desk)
    folder = settings.d_store / "backtests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{utcnow():%Y%m%d-%H%M}-machine-report.txt").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    typer.echo("")
    for line in report:
        typer.echo(line)


@d_app.command("summary")
def d_summary() -> None:
    """D's live record in plain text: the machine against SPY, its orders, the helper's calls
    (Claude's take against skip), the data plant and the jobs. What the app's /d page shows."""
    from papertrader.d.summary import summary_text
    from papertrader.db.types import utcnow
    from papertrader.hub import SystemView

    runtime = _system_d()
    view = SystemView("D", runtime.config, runtime.engine, runtime.session_factory)
    typer.echo(summary_text(view, utcnow()))


@d_app.command("odds")
def d_odds() -> None:
    """How sure the day-trading helper is of each setup: the backtest's odds it shows with every call."""
    import math

    from papertrader.config import get_config, get_settings
    from papertrader.d.helper import NAMES, backtest_files, load_odds

    settings, desk = get_settings(), get_config().desk
    folder = settings.d_store / "backtests"
    if not backtest_files(folder):
        raise _fail("no D2 backtest saved yet: run `papertrader d backtest` first")
    table = load_odds(folder, desk)

    def r(x: float) -> str:
        return "    -" if x != x or math.isinf(x) else f"{x:+.2f}"

    typer.echo(
        f"{'setup':<28}{'side':<7}{'trades':>7}{'won':>6}{'range':>10}{'avg R':>7}{'late':>7}{'2024':>7}  grade"
    )
    for (setup, side), o in sorted(table.items(), key=lambda kv: (kv[0][0], -kv[0][1])):
        if side == 0:
            continue
        typer.echo(f"{NAMES.get(setup, setup):<28}{'long' if side == 1 else 'short':<7}{o.n:>7,}{o.win:>6.0%}"
                   f"{f'{o.win_lo:.0%}-{o.win_hi:.0%}':>10}{r(o.avg_r):>7}{r(o.late_r):>7}{r(o.check_r):>7}  {o.grade()}")  # fmt: skip
    typer.echo(f"\n2016-{desk.research.validation_year}, after US costs; 'late' = entered "
               f"{desk.research.copy_delay} minutes late. From {sorted({o.source for o in table.values()})}.")  # fmt: skip


@d_app.command("costs")
def d_costs(
    position_sek: Annotated[float, typer.Option(help="Avanza position size in SEK.")] = 5200.0,
    stop: Annotated[
        float, typer.Option(help="Stop distance below the entry, e.g. 0.039 for 3.9%.")
    ] = 0.039,
) -> None:
    """What trades cost: a backtest, the realism haircut on paper fills, and copying on Avanza."""
    from papertrader.config import get_config
    from papertrader.d.costs import avanza_round_trip, stock_round_trip, worth_copying

    desk = get_config().desk
    typer.echo("A $10,000 long, bought and sold the same day (round trip):")
    typer.echo(f"{'liquidity (avg $ a day)':<26}{'buy at':>8}{'cost':>9}{'bps':>7}{'haircut':>10}")
    for adv, label in (
        (1e9, "$1 billion"),
        (100e6, "$100 million"),
        (20e6, "$20 million"),
        (5e6, "$5 million"),
    ):
        for minute, when in ((1, "09:31"), (60, "10:30")):
            buy, sell = stock_round_trip(50.0, 50.0, 200, adv, minute, 240, desk.costs)
            total = buy.total + sell.total
            typer.echo(f"{label:<26}{when:>8}{'$' + format(total, ',.2f'):>9}{total / 100:>7.1f}"
                       f"{'$' + format(buy.haircut + sell.haircut, ',.2f'):>10}")  # fmt: skip
    cost = avanza_round_trip(position_sek, stop, desk.avanza)
    typer.echo(
        f"\nAvanza, {position_sek:,.0f} SEK with the stop {stop:.1%} below (risk {cost.risk_sek:,.0f} SEK):"
    )
    typer.echo(f"  courtage {cost.courtage_sek:,.0f} SEK + currency exchange {cost.fx_sek:,.0f} SEK "
               f"= {cost.total_sek:,.0f} SEK = {cost.cost_r:.2f}R")  # fmt: skip
    verdict = (
        "worth copying"
        if worth_copying(position_sek, stop, desk.avanza)
        else "too expensive to copy"
    )
    typer.echo(f"  -> {verdict} (the limit is {desk.avanza.max_cost_r:.2f}R)")


# --------------------------------------------------------------------------- the web app (X5)


@web_app.command("serve")
def web_serve(
    host: Annotated[
        str, typer.Option(help="Address to listen on (in Docker: 0.0.0.0).")
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port.")] = 8501,
) -> None:
    """Run the web app. Docker publishes it on this computer only; Tailscale brings it to the iPhone."""
    import uvicorn

    from papertrader.config import get_settings, load_config
    from papertrader.logging_setup import configure_logging
    from papertrader.web.app import create_app

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    try:
        config = load_config(settings.papertrader_config)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    uvicorn.run(create_app(settings, config), host=host, port=port, proxy_headers=False, server_header=False,
                log_config=None, access_log=False)  # fmt: skip


@web_app.command("set-password")
def web_set_password() -> None:
    """Set (or change) the web app's password. Logs out every device."""
    from papertrader.config import get_settings, load_config
    from papertrader.db.types import utcnow
    from papertrader.web import auth

    settings = get_settings()
    minimum = load_config(settings.papertrader_config).web.min_password_length
    typer.echo(
        f"Choose a long password: at least {minimum} characters. A few unrelated words work well,"
    )
    typer.echo("e.g. four words with spaces. Save it in your iPhone's Passwords app.")
    first = typer.prompt("New password", hide_input=True)
    second = typer.prompt("The same again", hide_input=True)
    if first != second:
        raise _fail("The two passwords differ; nothing was changed.")
    try:
        auth.set_password(auth.auth_path(settings.data_dir), first, minimum, utcnow())
    except auth.PasswordError as exc:
        raise _fail(str(exc)) from exc
    typer.secho("Password set. Every device must log in again.", fg=typer.colors.GREEN)


@web_app.command("logout-all")
def web_logout_all() -> None:
    """Log out every device (the password stays the same)."""
    from papertrader.config import get_settings
    from papertrader.web import auth

    if auth.logout_everywhere(auth.auth_path(get_settings().data_dir)) is None:
        raise _fail("No password is set yet: run `papertrader web set-password`.")
    typer.secho("Every device is logged out.", fg=typer.colors.GREEN)
