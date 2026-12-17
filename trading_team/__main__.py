"""CLI.

  python -m trading_team run            # run continuously (reads .env)
  python -m trading_team --env .env.forex run   # the forex desk, from its own settings file
  python -m trading_team run --once     # one team cycle, then exit
  python -m trading_team status         # balances, positions, P&L, last decisions
  python -m trading_team kill           # stop new entries (exits still work)
  python -m trading_team kill --flatten # stop and close every position now
  python -m trading_team resume         # remove the kill switch
  python -m trading_team audit          # auditor's report for today (UTC)
  python -m trading_team audit --day 2026-12-16
"""
from __future__ import annotations

import argparse
import json
import logging

from .brokers import CcxtBroker, PaperBroker
from .config import Settings
from .journal import Journal
from .llm import ClaudeLLM
from .market import CcxtData, make_exchange
from .team import Desk


def build(s: Settings) -> Desk:
    j = Journal(s.db_path)
    if s.market == "forex" and s.broker == "mt5":
        return build_mt5(s, j)
    if s.market == "forex":
        from .oanda import OandaBroker, OandaClient, OandaData
        # paper: local simulation on OANDA prices; testnet: OANDA practice account; live: real
        client = OandaClient(s.oanda_token, s.oanda_account_id, s.oanda_env)
        data = OandaData(client)
        if s.mode == "paper":
            broker = PaperBroker(j, s.paper_start_balance, s.paper_fee_pct, s.paper_slippage_pct,
                                 leverage=s.paper_leverage)
        else:
            broker = OandaBroker(client)
        return Desk(s, ClaudeLLM(s.model), data, broker, j)

    sandbox = s.mode == "testnet"
    if s.mode == "paper":
        # Paper still reads real public prices; it needs no exchange key.
        data = CcxtData(make_exchange(s.exchange))
        broker = PaperBroker(j, s.paper_start_balance, s.paper_fee_pct, s.paper_slippage_pct)
    else:
        if not (s.api_key and s.api_secret):
            raise SystemExit("EXCHANGE_API_KEY / EXCHANGE_API_SECRET are required for testnet and live")
        ex = make_exchange(s.exchange, s.api_key, s.api_secret, sandbox=sandbox)
        data = CcxtData(ex)
        quote = s.symbols[0].split("/")[1]
        broker = CcxtBroker(ex, quote=quote)
    return Desk(s, ClaudeLLM(s.model), data, broker, j)


def build_mt5(s: Settings, j: Journal, mt5=None) -> Desk:
    """CFI or any MT5 broker. paper: local simulation on MT5 prices (any account);
    testnet: orders on a DEMO account only; live: orders on a REAL account only."""
    from .mt5 import Mt5Broker, Mt5Data, Mt5Session
    session = Mt5Session(s.mt5_login, s.mt5_password, s.mt5_server, s.mt5_path,
                         s.mt5_symbol_suffix, s.mt5_magic, s.mt5_deviation, mt5=mt5)
    acct = session.account()
    is_real = acct.trade_mode == session.mt5.ACCOUNT_TRADE_MODE_REAL
    if s.mode == "testnet" and is_real:
        raise ValueError(f"MT5 account {acct.login} is a REAL account, but TRADING_MODE=testnet. "
                         "Log in to a demo account for testnet.")
    if s.mode == "live" and not is_real:
        raise ValueError(f"MT5 account {acct.login} is a demo account: use TRADING_MODE=testnet.")
    s.account_currency = acct.currency
    for sym in s.symbols:  # fail early on names the broker doesn't offer
        session.info(sym)
    data = Mt5Data(session)
    if s.mode == "paper":
        broker = PaperBroker(j, s.paper_start_balance, s.paper_fee_pct, s.paper_slippage_pct,
                             leverage=s.paper_leverage)
    else:
        broker = Mt5Broker(session)
    return Desk(s, ClaudeLLM(s.model), data, broker, j)


def main() -> None:
    p = argparse.ArgumentParser(prog="trading_team")
    p.add_argument("--env", default=".env", help="settings file (default .env)")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--once", action="store_true")
    sub.add_parser("status")
    k = sub.add_parser("kill")
    k.add_argument("--flatten", action="store_true")
    sub.add_parser("resume")
    a = sub.add_parser("audit")
    a.add_argument("--day", help="UTC day to audit, YYYY-MM-DD (default: today)")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        s = Settings.from_env(args.env)
    except ValueError as e:
        raise SystemExit(f"Settings error: {e}")

    if args.cmd == "kill":
        s.kill_file.write_text("stop")
        print("Kill switch ON: no new entries.")
        if args.flatten:
            build(s).flatten("kill switch")
            print("All positions closed.")
        return
    if args.cmd == "resume":
        s.kill_file.unlink(missing_ok=True)
        print("Kill switch OFF.")
        return

    if s.mode == "live":
        logging.warning("LIVE MODE - REAL MONEY")
    try:
        desk = build(s)
    except (ValueError, RuntimeError) as e:  # bad settings, or MT5 / broker connection errors
        raise SystemExit(f"Setup error: {e}")
    if args.cmd == "status":
        acct = desk.account()
        print(json.dumps({
            "market": s.market, "mode": s.mode, "currency": s.account_currency, "equity": round(acct.equity, 2), "cash": round(acct.cash, 2),
            "day_start_equity": round(acct.day_start_equity, 2),
            "realized_pnl": round(desk.j.realized_pnl(), 2),
            "kill_switch": acct.killed, "open_positions": acct.open_positions,
            "recent_fills": desk.j.recent_fills(10),
        }, indent=1, ensure_ascii=False, default=str))
    elif args.cmd == "audit":
        from .audit import day_bounds
        from .journal import today
        try:
            stats, report, path = desk.audit(*day_bounds(args.day or today()))
        except ValueError as e:
            raise SystemExit(str(e))
        print(f"Report: {path}")
        if report:
            print(f"Grade: {report.grade}" + ("  -  AUDITOR RECOMMENDS A PAUSE" if report.should_pause else ""))
        else:
            print("No auditor report (no activity in the period, or the auditor did not answer).")
    elif args.once:
        desk.cycle()
    else:
        desk.run_forever()


if __name__ == "__main__":
    main()
