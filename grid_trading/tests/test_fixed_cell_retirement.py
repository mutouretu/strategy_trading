from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from grid_server.application.grid_performance import strategy_performance
from grid_server.application.service import GridService
from grid_server.domain import CellStage, FixedEntryMode, StrategyStatus
from grid_server.infrastructure.sqlite_store import SQLiteStore


class FixedCellRetirementTests(unittest.TestCase):
    def test_sale_retires_only_selected_lot_and_preserves_grid_profit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "grid.sqlite3")
            config = GridService(store, SimpleNamespace()).create_fixed(
                "SOXLUSDT", Decimal("30"), Decimal("90"), 3,
                Decimal("300"), Decimal("0.01"),
                fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            )
            store.mark_started(config.strategy_id)
            store.set_status(config.strategy_id, StrategyStatus.STOPPED)
            target = max(store.list_cells(config.strategy_id), key=lambda cell: cell.buy_price)
            threshold = target.buy_price - Decimal("0.01")
            started = datetime.fromisoformat(store.get_first_started_at(config.strategy_id))

            def trade(trade_id: int, order_id: int, side: str, price: Decimal, pnl: str) -> dict:
                return {
                    "id": trade_id, "orderId": order_id, "side": side,
                    "qty": "1", "price": str(price), "realizedPnl": pnl,
                    "commission": "0.01", "commissionAsset": "USDT",
                    "time": int((started + timedelta(minutes=trade_id)).timestamp() * 1000),
                }

            store.append_event(config.strategy_id, "ENTRY_PLACED", {"order_id": 101}, target.cell_id)
            store.append_event(config.strategy_id, "EXIT_PLACED", {"order_id": 102}, target.cell_id)
            store.append_event(config.strategy_id, "CYCLE_CLOSED", {"order_id": 102, "cycle_count": 1}, target.cell_id)
            store.append_event(config.strategy_id, "ENTRY_PLACED", {"order_id": 103}, target.cell_id)
            target.stage = CellStage.PENDING_EXIT
            target.entry_order_id = 103
            target.open_qty = Decimal("1")
            target.cycle_count = 1
            store.save_cell(target)
            store.save_strategy_trades(config.strategy_id, [
                trade(1, 101, "BUY", target.buy_price, "0"),
                trade(2, 102, "SELL", target.sell_price, "0.5"),
                trade(3, 103, "BUY", target.buy_price, "0"),
                trade(4, 555, "SELL", target.buy_price - 5, "-5"),
            ])
            store.retire_fixed_cells_after_sale(
                config.strategy_id, threshold, {target.cell_id: Decimal("1")},
                555, int((started + timedelta(minutes=4)).timestamp() * 1000),
            )
            current = next(cell for cell in store.list_cells(config.strategy_id) if cell.cell_id == target.cell_id)
            self.assertEqual(current.stage, CellStage.UNTRIGGERED)
            self.assertEqual(current.open_qty, Decimal("0"))
            self.assertEqual(current.cycle_count, 1)
            summary = strategy_performance(
                store, config, coverage_complete=True,
                now=started + timedelta(days=1),
            )
            spread = target.sell_price - target.buy_price
            self.assertEqual(Decimal(summary["net_grid_profit_usdt"]), spread - Decimal("0.02"))
            self.assertEqual(Decimal(summary["retirement_realized_pnl_usdt"]), Decimal("-5"))
            self.assertEqual(Decimal(summary["retirement_trading_fees_usdt"]), Decimal("0.01"))
            self.assertEqual(Decimal(summary["open_buy_qty_by_cell"][target.cell_id]), Decimal("0"))
            self.assertTrue(summary["accounting_complete"])
            with self.assertRaisesRegex(ValueError, "already assigned"):
                store.retire_fixed_cells_after_sale(
                    config.strategy_id, threshold, {target.cell_id: Decimal("1")}, 555, 0,
                )


if __name__ == "__main__":
    unittest.main()
