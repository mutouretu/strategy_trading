"""Sell and retire held triggered-grid cells above a buy-price threshold.

Run a dry preview first. The strategy must be stopped before --apply. A
journal records the client order ID before submission so a lost response can
be recovered without sending a duplicate sale.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

GRID_ROOT = Path(__file__).resolve().parents[1]
if str(GRID_ROOT) not in sys.path:
    sys.path.insert(0, str(GRID_ROOT))

from grid_server.application.grid_performance import sync_strategy_trades
from grid_server.domain import CellStage, ExchangeVenue, FixedEntryMode, GridKind, OrderSide, OrderStatus, StrategyStatus
from grid_server.infrastructure.binance import BinanceFuturesExchange
from grid_server.infrastructure.okx import OkxSwapExchange
from grid_server.infrastructure.sqlite_store import SQLiteStore
from grid_server.ports.exchange import OrderNotFoundError
from grid_server.shared.config import (
    binance_base_url, binance_credentials, fixed_grid_endpoint_allowed,
    load_environment, okx_base_url, okx_credentials,
    okx_fixed_grid_endpoint_allowed, okx_simulated,
)


def exchange_for(venue: ExchangeVenue):
    if venue == ExchangeVenue.BINANCE:
        base_url = binance_base_url()
        if base_url != "https://fapi.binance.com" or not fixed_grid_endpoint_allowed(base_url):
            raise ValueError("Binance production fixed-grid opt-in is required")
        return BinanceFuturesExchange(*binance_credentials(required=True), base_url)
    base_url = okx_base_url()
    if okx_simulated() or not okx_fixed_grid_endpoint_allowed(base_url, simulated=False):
        raise ValueError("OKX production fixed-grid opt-in is required")
    return OkxSwapExchange(*okx_credentials(required=True), base_url, simulated=False)


def held_cells(store, config, threshold: Decimal):
    if (config.grid_kind != GridKind.FIXED_EQUAL_USDT
            or config.fixed_entry_mode != FixedEntryMode.PRICE_TRIGGERED
            or config.mode.value != "long" or config.archived):
        raise ValueError("requires a live price-triggered fixed long grid")
    cells = store.list_cells(config.strategy_id)
    target = [cell for cell in cells if cell.buy_price > threshold and cell.open_qty > 0]
    if any(cell.stage not in {CellStage.PENDING_EXIT, CellStage.MANUAL_REVIEW}
           for cell in target):
        raise ValueError("a target cell has an unexpected state; reconcile it first")
    if any(cell.buy_price > threshold and cell.stage == CellStage.PENDING_ENTRY
           and cell.entry_order_id is not None for cell in cells):
        raise ValueError("a target cell has a live entry; cancel and reconcile it first")
    return cells, target


def position_quantity(exchange, symbol: str) -> Decimal:
    return sum((position.quantity for position in exchange.get_positions()
                if position.symbol == symbol and position.position_side.upper() in {"LONG", "BOTH"}), Decimal("0"))


def persist_journal(path: Path, data: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    temporary.replace(path)


def quiesce_stopped_orders(store, exchange, config) -> int:
    """Cancel every managed symbol order and book any final partial fills."""
    terminal = {
        OrderStatus.FILLED, OrderStatus.CANCELED,
        OrderStatus.EXPIRED, OrderStatus.REJECTED,
    }
    settled = 0
    for cell in store.list_cells(config.strategy_id):
        if cell.stage == CellStage.PENDING_ENTRY:
            role, order_id = "entry", cell.entry_order_id
        elif cell.stage == CellStage.PENDING_EXIT:
            role, order_id = "exit", cell.exit_order_id
        else:
            continue
        if order_id is None:
            continue
        order = exchange.get_order(config.symbol, order_id)
        if order.status not in terminal:
            order = exchange.cancel_order(config.symbol, order_id)
        if order.status not in terminal:
            for delay in (0.25, 1.0, 2.0):
                time.sleep(delay)
                order = exchange.get_order(config.symbol, order_id)
                if order.status in terminal:
                    break
        if order.status not in terminal:
            raise RuntimeError(f"order {order_id} remained active after cancellation")
        store.settle_reconfiguration_order(config.strategy_id, cell.cell_id, role, order)
        settled += 1
    residual = exchange.get_open_orders(config.symbol)
    if residual:
        raise RuntimeError(f"{len(residual)} symbol orders remain; keep the strategy stopped")
    return settled


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", required=True, choices=("binance", "okx"))
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--strategy-id", required=True)
    parser.add_argument("--above-buy", type=Decimal, required=True)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    load_environment(args.env_file)
    venue = ExchangeVenue(args.venue)
    store = SQLiteStore(args.db, venue=venue)
    config = store.get_strategy(args.strategy_id)
    if config is None or config.venue != venue:
        raise ValueError("strategy is missing or belongs to another venue")
    exchange = exchange_for(venue)
    cells, target = held_cells(store, config, args.above_buy)
    logical = sum((cell.open_qty for cell in cells), Decimal("0"))
    held = sum((cell.open_qty for cell in target), Decimal("0"))
    platform = position_quantity(exchange, config.symbol)
    mark = exchange.get_mark_price(config.symbol)
    summary = {
        "venue": venue.value, "strategy_id": config.strategy_id,
        "status": config.status.value, "threshold_buy_price": str(args.above_buy),
        "mark_price": str(mark), "target_cells": len(target),
        "target_exit_orders": sum(cell.exit_order_id is not None for cell in target),
        "target_quantity": str(held), "target_notional_at_mark": str(held * mark),
        "logical_total_quantity": str(logical), "platform_total_quantity": str(platform),
    }
    print(json.dumps(summary, sort_keys=True))
    if not args.apply:
        return 0
    if config.status != StrategyStatus.STOPPED or not target or held <= 0:
        raise ValueError("stop the strategy and confirm a nonempty target before applying")
    if args.journal is None:
        raise ValueError("--journal is required for --apply")
    if not args.journal.exists():
        settled = quiesce_stopped_orders(store, exchange, config)
        print(json.dumps({"settled_existing_orders": settled}, sort_keys=True))
    for cell in store.list_cells(config.strategy_id):
        if (cell.buy_price > args.above_buy and cell.stage == CellStage.PENDING_ENTRY
                and cell.open_qty == 0 and cell.exit_order_id is None):
            cell.stage = CellStage.UNTRIGGERED
            cell.entry_order_id = None
            cell.entry_client_id = ""
            store.save_cell(cell)
    cells, target = held_cells(store, config, args.above_buy)
    logical = sum((cell.open_qty for cell in cells), Decimal("0"))
    held = sum((cell.open_qty for cell in target), Decimal("0"))
    platform = position_quantity(exchange, config.symbol)
    if logical != platform:
        raise ValueError("platform and logical position differ after settling target exits")
    if not target or held <= 0:
        print(json.dumps({"already_closed": True, "retired_cells": 0}))
        return 0
    if args.journal.exists():
        journal = json.loads(args.journal.read_text())
        if (journal["strategy_id"] != config.strategy_id
                or journal["venue"] != venue.value
                or journal["threshold_buy_price"] != str(args.above_buy)
                or journal["allocations"] != {cell.cell_id: str(cell.open_qty) for cell in target}):
            raise ValueError("existing journal does not match current target cells")
    else:
        journal = {
            "venue": venue.value, "strategy_id": config.strategy_id,
            "threshold_buy_price": str(args.above_buy),
            "allocations": {cell.cell_id: str(cell.open_qty) for cell in target},
            "client_order_id": "fg-ret-" + uuid.uuid4().hex[:20],
            "platform_quantity_before": str(platform),
        }
        persist_journal(args.journal, journal)
    if journal["platform_quantity_before"] != str(logical):
        raise ValueError("journal was created with a different logical position")
    client_id = journal["client_order_id"]
    try:
        order = exchange.get_order_by_client_id(config.symbol, client_id)
    except OrderNotFoundError:
        if journal.get("submission_attempted"):
            raise RuntimeError(
                "prior sale submission is unresolved; inspect the exchange and journal before retrying"
            )
        if platform != logical:
            raise ValueError("platform and logical position differ; do not submit a new sale")
        journal["submission_attempted"] = True
        persist_journal(args.journal, journal)
        order_id = exchange.place_market_order(
            config.symbol, OrderSide.SELL, "LONG", held, client_id,
        )
        journal["order_id"] = order_id
        persist_journal(args.journal, journal)
        order = exchange.get_order(config.symbol, order_id)
    if order.side != OrderSide.SELL or order.original_qty != held:
        raise ValueError("recovered sale order does not match the retirement plan")
    for _ in range(10):
        if order.status == OrderStatus.FILLED:
            break
        time.sleep(1)
        order = exchange.get_order(config.symbol, order.order_id)
    if order.status != OrderStatus.FILLED or order.executed_qty != held:
        raise RuntimeError(f"sale order {order.order_id} is {order.status.value}; keep strategy stopped and review the journal")
    journal["order_id"] = order.order_id
    persist_journal(args.journal, journal)
    for _ in range(5):
        sync_strategy_trades(store, exchange, config)
        fills = [trade for trade in store.list_strategy_trades(config.strategy_id)
                 if trade["order_id"] == order.order_id]
        if sum((Decimal(trade["quantity"]) for trade in fills), Decimal("0")) == held:
            break
        time.sleep(1)
    else:
        raise RuntimeError("sale filled but trade records are incomplete; keep strategy stopped")
    remaining = position_quantity(exchange, config.symbol)
    if remaining != logical - held:
        raise RuntimeError("platform remainder differs from planned logical remainder; keep strategy stopped")
    store.retire_fixed_cells_after_sale(
        config.strategy_id, args.above_buy,
        {cell.cell_id: cell.open_qty for cell in target},
        order.order_id, max(trade["traded_at_ms"] for trade in fills),
    )
    journal["completed"] = True
    persist_journal(args.journal, journal)
    print(json.dumps({
        "retired_cells": len(target), "sold_quantity": str(held),
        "order_id": order.order_id, "average_price": str(order.average_price),
        "remaining_position": str(remaining),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
