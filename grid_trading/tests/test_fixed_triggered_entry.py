from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from grid_server.application.fixed_engine import FixedGridEngine
from grid_server.application.grid_performance import strategy_performance
from grid_server.application.service import GridService
from grid_server.domain import CellStage, ExchangeVenue, FixedEntryMode, OrderSide, StrategyStatus, SymbolFilters
from grid_server.domain.grid import fixed_grid_count_for_ratio, round_down
from grid_server.infrastructure.sqlite_store import SQLiteStore
from grid_server.infrastructure.binance import BinanceAPIError
from grid_server.interfaces.api import create_app
from tests.fakes import FakeExchange


def test_binance_point_three_five_percent_grid_exceeds_old_cap_and_meets_minimum() -> None:
    count = fixed_grid_count_for_ratio(
        Decimal("10"), Decimal("80"), Decimal("0.0035"),
    )
    assert count == 596
    config, cells = GridService(None, object()).preview_fixed(
        "SOXLUSDT", Decimal("10"), Decimal("80"), count,
        Decimal("10000"), Decimal("0.01"), venue=ExchangeVenue.BINANCE,
        fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
    )
    assert config.grid_count == len(cells) == 596
    assert all(
        round_down(cell.budget_usdt / cell.buy_price, Decimal("0.01"))
        * cell.buy_price >= Decimal("5")
        for cell in cells
    )


def test_position_preserving_reconfiguration_uses_high_price_gaps() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "high-gaps.sqlite3", venue=ExchangeVenue.BINANCE)
        exchange = FakeExchange(Decimal("80"))
        exchange.filters = SymbolFilters(
            tick_size=Decimal("0.01"), step_size=Decimal("0.01"),
            min_qty=Decimal("0.01"), min_notional=Decimal("5"),
        )
        service = GridService(store)
        config = service.create_fixed(
            "SOXLUSDT", Decimal("70"), Decimal("90"), 20,
            Decimal("2000"), Decimal("0.01"), venue=ExchangeVenue.BINANCE,
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED, upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        store.activate_triggered_fixed_grid(config.strategy_id)
        assert store.arm_upper_seed_cells(config.strategy_id, exchange.mark) == 3
        held = [store.get_cell(config.strategy_id, cell_id)
                for cell_id in store.list_active_upper_seed_cell_ids(config.strategy_id)]
        for cell in held:
            assert cell is not None
            cell.open_qty = Decimal("0.75")
            cell.stage = CellStage.PENDING_EXIT
            store.save_cell(cell)
        exchange.positions[(config.symbol, "LONG")] = Decimal("2.25")
        store.set_status(config.strategy_id, StrategyStatus.STOPPED)

        plan = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("70"), Decimal("88"), 80, exchange,
            grid_budget_usdt=Decimal("500"), preserve_position=True,
        )
        assert plan["delta_qty"] == 0
        assert plan["target_qty"] == Decimal("2.25")
        assert plan["carry_cell_ids"]
        highest_old_buy = max(cell.buy_price for cell in held)
        highest_mapped_index = next(
            cell.index for cell in plan["cells"]
            if cell.buy_price <= highest_old_buy < cell.sell_price
        )
        carried = [cell for cell in plan["cells"] if cell.cell_id in plan["carry_cell_ids"]]
        assert any(cell.index < highest_mapped_index for cell in carried)
        assert all(cell.buy_price > exchange.mark for cell in carried)
        assert len(plan["upper_seed_cell_ids"]) <= 3


def test_uniform_sell_reconfiguration_spreads_existing_qty_without_trading() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "uniform-sells.sqlite3", venue=ExchangeVenue.BINANCE)
        exchange = FakeExchange(Decimal("12"))
        exchange.filters = SymbolFilters(
            tick_size=Decimal("0.01"), step_size=Decimal("0.01"),
            min_qty=Decimal("0.01"), min_notional=Decimal("5"),
        )
        service = GridService(store)
        config = service.create_fixed(
            "SOXLUSDT", Decimal("10"), Decimal("20"), 8,
            Decimal("200"), Decimal("0.01"), venue=ExchangeVenue.BINANCE,
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED, upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        held = store.list_cells(config.strategy_id)[-1]
        held.open_qty = Decimal("5.00")
        held.stage = CellStage.PENDING_EXIT
        store.save_cell(held)
        exchange.positions[(config.symbol, "LONG")] = Decimal("5.00")

        plan = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("10"), Decimal("20"), 8, exchange,
            grid_budget_usdt=Decimal("200"), preserve_position=True,
            allocation_mode="uniform_sells", require_quiesced=False,
        )
        expected = [cell for cell in plan["cells"] if cell.sell_price > exchange.mark]
        assert set(plan["allocations"]) == {cell.cell_id for cell in expected}
        assert sum(plan["allocations"].values(), Decimal("0")) == Decimal("5.00")
        assert all(
            Decimal("5") <= plan["allocations"][cell.cell_id] * cell.buy_price
            <= cell.budget_usdt for cell in expected
        )
        assert plan["delta_qty"] == 0
        assert plan["upper_seed_cell_ids"] == []
        assert plan["config"].upper_seed_frontier is None
        assert exchange.calls.get("place_market_order", 0) == 0

        action = store.request_fixed_reconfiguration(
            "uniform-reconfiguration-1", config.strategy_id,
            Decimal("10"), Decimal("20"), 8, Decimal("200"), True,
            "uniform_sells",
        )
        assert action["allocation_mode"] == "uniform_sells"
        with pytest.raises(ValueError, match="reused"):
            store.request_fixed_reconfiguration(
                "uniform-reconfiguration-1", config.strategy_id,
                Decimal("10"), Decimal("20"), 8, Decimal("200"), True,
                "mapped",
            )


def test_triggered_fixed_grid_starts_without_position_and_pairs_fills() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "triggered.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        preview = GridService(store).preview_fixed_reconfiguration(
            config.strategy_id, Decimal("81"), Decimal("121"), 4, exchange,
            require_quiesced=False,
        )
        assert preview["target_qty"] == 0
        assert preview["upper_seed_cell_ids"] == []

        engine.tick()
        cells = store.list_cells(config.strategy_id)
        assert store.get_strategy(config.strategy_id).fixed_entry_mode == FixedEntryMode.PRICE_TRIGGERED
        assert exchange.calls.get("place_market_order", 0) == 0
        assert exchange.get_positions() == []
        assert len([cell for cell in cells if cell.stage == CellStage.PENDING_ENTRY]) == 3
        assert cells[-1].stage == CellStage.UNTRIGGERED
        assert all(order["side"] == OrderSide.BUY for order in exchange.placed)
        seed = store.get_capital_action(f"seed:{config.strategy_id}")
        assert seed is not None and seed["status"] == "applied" and seed["order_id"] is None
        order_count = len(exchange.placed)

        # Restarting after the zero-position seed keeps the armed buy orders.
        FixedGridEngine(store, exchange, config.strategy_id).tick()
        assert len(exchange.placed) == order_count
        exchange.mark = Decimal("110")
        engine.tick()
        upper = store.list_cells(config.strategy_id)[-1]
        assert upper.stage == CellStage.PENDING_ENTRY and upper.entry_order_id is not None
        assert exchange.get_positions() == []

        exchange.fill(upper.entry_order_id, upper.buy_price)
        engine.tick()
        upper = store.get_cell(config.strategy_id, upper.cell_id)
        assert upper is not None and upper.stage == CellStage.PENDING_EXIT
        assert upper.exit_order_id is not None
        assert exchange.orders[upper.exit_order_id].side == OrderSide.SELL
        assert sum(p.quantity for p in exchange.get_positions()) == upper.open_qty
        store.save_strategy_trades(config.strategy_id, [{
            "id": 1, "orderId": upper.entry_order_id, "side": "BUY",
            "qty": str(upper.open_qty), "price": str(upper.buy_price),
            "realizedPnl": "0", "commission": "0.01", "commissionAsset": "USDT",
            "time": int(datetime.now(timezone.utc).timestamp() * 1000),
        }])
        performance = strategy_performance(store, store.get_strategy(config.strategy_id), coverage_complete=True)
        assert Decimal(performance["initial_entry_price"]) == upper.buy_price

        exit_order_id = upper.exit_order_id
        filled_qty = upper.open_qty
        sell_price = upper.sell_price
        exchange.fill(exit_order_id, sell_price)
        store.save_strategy_trades(config.strategy_id, [{
            "id": 2, "orderId": exit_order_id, "side": "SELL",
            "qty": str(filled_qty), "price": str(sell_price),
            "realizedPnl": "0", "commission": "0.02", "commissionAsset": "USDT",
            "time": int(datetime.now(timezone.utc).timestamp() * 1000) + 1,
        }])
        exchange.mark = upper.sell_price
        engine.tick()
        upper = store.get_cell(config.strategy_id, upper.cell_id)
        assert upper is not None and upper.cycle_count == 1
        assert upper.stage == CellStage.PENDING_ENTRY and upper.entry_order_id is not None
        assert exchange.get_positions() == []
        assert exchange.calls.get("place_market_order", 0) == 0
        performance = strategy_performance(store, store.get_strategy(config.strategy_id), coverage_complete=True)
        assert performance["completed_cycles"] == 1
        assert Decimal(performance["net_grid_profit_usdt"]) == (
            filled_qty * (sell_price - upper.buy_price) - Decimal("0.03")
        )


def test_triggered_reconfiguration_carries_only_held_cells_and_bounded_upper_seeds() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "triggered-reconfiguration.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        service = GridService(store)
        config = service.create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 20,
            Decimal("2000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED, upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        store.activate_triggered_fixed_grid(config.strategy_id)
        assert store.arm_upper_seed_cells(config.strategy_id, exchange.mark) == 3
        old = store.list_cells(config.strategy_id)
        seed_ids = set(store.list_active_upper_seed_cell_ids(config.strategy_id))
        assert len(seed_ids) == 3
        lower = max((cell for cell in old if cell.sell_price <= exchange.mark),
                    key=lambda cell: cell.index)
        held = [cell for cell in old if cell.cell_id in seed_ids] + [lower]
        for cell in held:
            cell.open_qty = (cell.budget_usdt / cell.buy_price // Decimal("0.001")) * Decimal("0.001")
            cell.stage = CellStage.PENDING_EXIT
            store.save_cell(cell)
        old_qty = sum((cell.open_qty for cell in held), Decimal("0"))
        exchange.positions[(config.symbol, "LONG")] = old_qty
        store.set_status(config.strategy_id, StrategyStatus.STOPPED)

        plan = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("70"), Decimal("130"), 20, exchange,
            grid_budget_usdt=Decimal("2400"),
        )
        assert len(plan["allocations"]) <= len(held)
        assert len(plan["upper_seed_cell_ids"]) <= 3
        assert plan["target_qty"] < Decimal("10")
        delta = plan["delta_qty"]
        store.reconfigure_fixed_cells(
            plan["config"], plan["cells"], plan["allocations"],
            {cell_id: Decimal("0") for cell_id in plan["allocations"]},
            expected_generation=0, mark=exchange.mark,
            position_delta_qty=delta,
            position_delta_order_id=123 if delta else None,
            upper_seed_cell_ids=plan["upper_seed_cell_ids"],
        )
        new = store.list_cells(config.strategy_id)
        assert all(cell.stage == CellStage.UNTRIGGERED for cell in new
                   if cell.buy_price > exchange.mark and cell.cell_id not in plan["allocations"])
        assert store.upper_seed_active_count(config.strategy_id) == len(plan["upper_seed_cell_ids"])
        store.set_status(config.strategy_id, StrategyStatus.RUNNING)
        assert store.arm_upper_seed_cells(config.strategy_id, exchange.mark) <= 3
        assert store.upper_seed_active_count(config.strategy_id) <= 3
        assert len([cell for cell in store.list_cells(config.strategy_id)
                    if cell.buy_price > exchange.mark and cell.stage == CellStage.PENDING_ENTRY]) <= 3


def test_reconfiguration_remaps_upper_seed_frontier_when_grid_count_shrinks() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "shrinking-grid.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        service = GridService(store)
        config = service.create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 20,
            Decimal("2000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED, upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        store.activate_triggered_fixed_grid(config.strategy_id)
        assert store.arm_upper_seed_cells(config.strategy_id, exchange.mark) == 3
        old_frontier = store.get_strategy(config.strategy_id).upper_seed_frontier
        assert old_frontier is not None and old_frontier > 4
        with store.connection() as conn:
            conn.execute(
                "UPDATE strategies SET upper_seed_activation_baseline=? WHERE strategy_id=?",
                (old_frontier, config.strategy_id),
            )
        held = [store.get_cell(config.strategy_id, cell_id)
                for cell_id in store.list_active_upper_seed_cell_ids(config.strategy_id)]
        for cell in held:
            assert cell is not None
            cell.open_qty = (cell.budget_usdt / cell.buy_price // Decimal("0.001")) * Decimal("0.001")
            cell.stage = CellStage.PENDING_EXIT
            store.save_cell(cell)
        exchange.positions[(config.symbol, "LONG")] = sum(
            (cell.open_qty for cell in held), Decimal("0"),
        )
        store.set_status(config.strategy_id, StrategyStatus.STOPPED)

        plan = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("80"), Decimal("120"), 4, exchange,
            grid_budget_usdt=Decimal("2000"),
        )
        assert plan["config"].upper_seed_frontier is not None
        assert plan["config"].upper_seed_frontier <= 4
        delta = plan["delta_qty"]
        store.reconfigure_fixed_cells(
            plan["config"], plan["cells"], plan["allocations"],
            {cell_id: Decimal("0") for cell_id in plan["allocations"]},
            expected_generation=0, mark=exchange.mark,
            position_delta_qty=delta,
            position_delta_order_id=123 if delta else None,
            upper_seed_cell_ids=plan["upper_seed_cell_ids"],
        )
        with store.connection() as conn:
            baseline = conn.execute(
                "SELECT upper_seed_activation_baseline FROM strategies WHERE strategy_id=?",
                (config.strategy_id,),
            ).fetchone()[0]
        assert baseline is None
        store.set_status(config.strategy_id, StrategyStatus.RUNNING)
        assert store.arm_upper_seed_cells(
            config.strategy_id, exchange.mark, defer_until_price_advance=True,
        ) == 0
        with store.connection() as conn:
            baseline = conn.execute(
                "SELECT upper_seed_activation_baseline FROM strategies WHERE strategy_id=?",
                (config.strategy_id,),
            ).fetchone()[0]
        assert baseline <= 4


def test_triggered_reconfiguration_keeps_subminimum_adjustment_in_cells() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "dust-reconfiguration.sqlite3")
        exchange = FakeExchange(Decimal("39.20"))
        exchange.filters = SymbolFilters(
            tick_size=Decimal("0.01"), step_size=Decimal("0.01"),
            min_qty=Decimal("0.01"), min_notional=Decimal("5"),
        )
        service = GridService(store)
        config = service.create_fixed(
            "SOXLUSDT", Decimal("10"), Decimal("100"), 480,
            Decimal("5000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        held = sorted(
            (cell for cell in store.list_cells(config.strategy_id)
             if cell.buy_price <= exchange.mark),
            key=lambda cell: cell.buy_price, reverse=True,
        )[:20]
        for cell in held:
            cell.open_qty = Decimal("0.25")
            cell.stage = CellStage.PENDING_EXIT
            store.save_cell(cell)
        store.set_status(config.strategy_id, StrategyStatus.STOPPED)
        baseline = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("5"), Decimal("50"), 480, exchange,
            require_quiesced=False,
        )
        adjustment = baseline["target_qty"] - baseline["old_qty"]
        assert adjustment != 0
        cell = held[0]
        cell.open_qty += adjustment - Decimal("0.01")
        store.save_cell(cell)
        exchange.positions[(config.symbol, "LONG")] = sum(
            (item.open_qty for item in store.list_cells(config.strategy_id)), Decimal("0")
        )
        plan = service.preview_fixed_reconfiguration(
            config.strategy_id, Decimal("5"), Decimal("50"), 480, exchange,
        )
        assert plan["delta_qty"] == 0
        assert plan["target_qty"] == plan["old_qty"]
        assert plan["config"].grid_budget_usdt == Decimal("5000")
        assert len(plan["allocations"]) == 20
        assert all(qty * next(cell.buy_price for cell in plan["cells"]
                              if cell.cell_id == cell_id) >= Decimal("5")
                   for cell_id, qty in plan["allocations"].items())


def test_triggered_grid_recovers_initialization_after_transient_error() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "retry.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        store.set_status(config.strategy_id, StrategyStatus.ERROR)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        seed = store.get_capital_action(f"seed:{config.strategy_id}")
        assert seed is not None and seed["status"] == "applied"
        assert store.upper_seed_active_count(config.strategy_id) == 3
        assert exchange.calls.get("place_market_order", 0) == 0


def test_triggered_topup_preserves_uncrossed_buy_levels() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "triggered-topup.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        upper = store.list_cells(config.strategy_id)[-1]
        assert upper.stage == CellStage.UNTRIGGERED
        store.create_capital_action("topup-uncrossed", config.strategy_id, "topup", Decimal("40"))
        engine.tick()
        updated = store.get_cell(config.strategy_id, upper.cell_id)
        assert updated is not None
        assert updated.stage == CellStage.UNTRIGGERED
        assert updated.entry_order_id is None
        assert updated.budget_usdt == Decimal("110")
        assert exchange.calls.get("place_market_order", 0) == 0


def _triggered_grid_with_one_held_cell(path: Path):
    store = SQLiteStore(path)
    exchange = FakeExchange(Decimal("100"))
    config = GridService(store).create_fixed(
        "SOLUSDT", Decimal("80"), Decimal("120"), 4,
        Decimal("400"), Decimal("0.01"),
        fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
    )
    store.mark_started(config.strategy_id)
    engine = FixedGridEngine(store, exchange, config.strategy_id)
    engine.tick()
    first = store.list_cells(config.strategy_id)[0]
    assert first.entry_order_id is not None
    exchange.fill(first.entry_order_id, first.buy_price)
    engine.tick()
    held = store.get_cell(config.strategy_id, first.cell_id)
    assert held is not None and held.open_qty > 0
    return store, exchange, config, engine


def test_triggered_topup_uses_immediate_cash_instead_of_full_budget() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, exchange, config, engine = _triggered_grid_with_one_held_cell(
            Path(directory) / "funded-topup.sqlite3"
        )
        exchange.available_balance = Decimal("200")
        client = TestClient(create_app(store.path, lambda: exchange))
        response = client.post(
            f"/strategies/{config.strategy_id}/topups/preview",
            json={"amount_usdt": "400"},
        )
        assert response.status_code == 200, response.text
        preview = response.json()
        assert Decimal(preview["available_usdt"]) < Decimal("400")
        assert Decimal(preview["minimum_available_usdt"]) == (
            Decimal(preview["aggregate_buy_usdt"])
            + Decimal(preview["estimated_opening_fee_usdt"])
            + Decimal(preview["price_buffer_usdt"])
            + Decimal(preview["cash_reserve_usdt"])
        )
        assert Decimal(preview["minimum_available_usdt"]) < exchange.available_balance
        assert preview["can_submit"] is True
        assert Decimal(preview["future_downside_budget_usdt"]) > 0

        store.create_capital_action(
            "funded-topup", config.strategy_id, "topup", Decimal("400"),
            preview["sell_cell_ids"],
        )
        engine.tick()
        assert store.get_capital_action("funded-topup")["status"] == "applied"
        assert store.get_strategy(config.strategy_id).grid_budget_usdt == Decimal("800")
        assert sum((cell.budget_usdt for cell in store.list_cells(config.strategy_id)), Decimal("0")) == Decimal("800")
        assert exchange.calls.get("place_market_order", 0) == 1
        engine.tick()
        assert exchange.calls.get("place_market_order", 0) == 1


def test_triggered_topup_reports_cash_gap_then_rejects_without_market_buy() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, exchange, config, engine = _triggered_grid_with_one_held_cell(
            Path(directory) / "underfunded-topup.sqlite3"
        )
        exchange.available_balance = Decimal("50")
        client = TestClient(create_app(store.path, lambda: exchange))
        response = client.post(
            f"/strategies/{config.strategy_id}/topups/preview",
            json={"amount_usdt": "400"},
        )
        assert response.status_code == 200, response.text
        preview = response.json()
        assert Decimal(preview["aggregate_buy_usdt"]) > exchange.available_balance
        assert Decimal(preview["funding_gap_usdt"]) == (
            Decimal(preview["minimum_available_usdt"]) - exchange.available_balance
        )
        assert preview["can_submit"] is False

        store.create_capital_action(
            "underfunded-topup", config.strategy_id, "topup", Decimal("400"),
            preview["sell_cell_ids"],
        )
        engine.tick()
        assert store.get_capital_action("underfunded-topup")["status"] == "rejected"
        assert store.get_strategy(config.strategy_id).grid_budget_usdt == Decimal("400")
        assert exchange.calls.get("place_market_order", 0) == 0


def test_triggered_topup_rechecks_cash_before_a_planned_order_is_sent() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, exchange, config, engine = _triggered_grid_with_one_held_cell(
            Path(directory) / "planned-topup.sqlite3"
        )
        exchange.available_balance = Decimal("200")
        action = store.create_capital_action(
            "planned-topup", config.strategy_id, "topup", Decimal("400"),
            [cell.cell_id for cell in store.list_cells(config.strategy_id) if cell.open_qty > 0],
        )
        engine._plan_capital_action(action, exchange.mark)
        assert store.get_capital_action("planned-topup")["status"] == "planned"

        exchange.available_balance = Decimal("50")
        FixedGridEngine(store, exchange, config.strategy_id).tick()
        assert store.get_capital_action("planned-topup")["status"] == "rejected"
        assert store.get_strategy(config.strategy_id).grid_budget_usdt == Decimal("400")
        assert exchange.calls.get("place_market_order", 0) == 0


def test_triggered_topup_without_held_cells_only_updates_future_budgets() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "empty-position-topup.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        assert exchange.get_positions() == []
        exchange.available_balance = Decimal("9")
        client = TestClient(create_app(store.path, lambda: exchange))
        response = client.post(
            f"/strategies/{config.strategy_id}/topups/preview",
            json={"amount_usdt": "400"},
        )
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["sell_cell_ids"] == []
        assert Decimal(preview["aggregate_buy_usdt"]) == 0
        assert Decimal(preview["minimum_available_usdt"]) == Decimal("8")
        assert preview["can_submit"] is True

        store.create_capital_action(
            "empty-position-topup", config.strategy_id, "topup", Decimal("400"),
            preview["sell_cell_ids"],
        )
        engine.tick()
        assert store.get_capital_action("empty-position-topup")["status"] == "applied"
        assert store.get_strategy(config.strategy_id).grid_budget_usdt == Decimal("800")
        assert all(cell.budget_usdt == Decimal("200") for cell in store.list_cells(config.strategy_id))
        assert exchange.calls.get("place_market_order", 0) == 0


def test_upper_seed_frontier_never_spreads_on_flat_or_falling_price() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "upper-seed.sqlite3"
        store = SQLiteStore(path)
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        assert store.arm_upper_seed_cells(config.strategy_id, Decimal("100")) == 3
        first = [e for e in store.list_events(config.strategy_id)
                 if e["event_type"] == "UPPER_SEED_TRIGGERED"]
        assert len(first) == 3
        frontier = store.get_strategy(config.strategy_id).upper_seed_frontier
        assert frontier is not None
        assert store.arm_upper_seed_cells(config.strategy_id, Decimal("100")) == 0
        assert store.arm_upper_seed_cells(config.strategy_id, Decimal("90")) == 0
        restarted = SQLiteStore(path)
        assert restarted.arm_upper_seed_cells(config.strategy_id, Decimal("90")) == 0
        assert restarted.get_strategy(config.strategy_id).upper_seed_frontier == frontier
        assert restarted.arm_upper_seed_cells(config.strategy_id, Decimal("105")) == 0
        assert sum(e["event_type"] == "UPPER_SEED_TRIGGERED"
                   for e in restarted.list_events(config.strategy_id)) == 3

        # A completed sale releases only one slot. A new cell is preactivated
        # only after price has reached a higher frontier.
        old = restarted.get_cell(config.strategy_id, first[0]["cell_id"])
        assert old is not None
        old.cycle_count += 1
        old.stage = CellStage.PENDING_ENTRY
        restarted.save_cell(old)
        assert restarted.arm_upper_seed_cells(config.strategy_id, Decimal("105")) == 1
        assert sum(e["event_type"] == "UPPER_SEED_TRIGGERED"
                   for e in restarted.list_events(config.strategy_id)) == 4


def test_upper_seed_reuses_completed_cell_without_stale_slot_conflict() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "upper-seed-reuse.sqlite3")
        config = GridService(store).create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        assert store.arm_upper_seed_cells(config.strategy_id, Decimal("100")) == 3
        first_id = store.list_active_upper_seed_cell_ids(config.strategy_id)[0]
        completed = store.get_cell(config.strategy_id, first_id)
        assert completed is not None
        completed.cycle_count += 1
        completed.stage = CellStage.UNTRIGGERED
        store.save_cell(completed)

        assert store.arm_upper_seed_cells(config.strategy_id, Decimal("100")) == 1
        assert store.upper_seed_active_count(config.strategy_id) == 3
        assert store.list_active_upper_seed_cell_ids(config.strategy_id)[0] == first_id
        assert sum(event["event_type"] == "UPPER_SEED_TRIGGERED"
                   for event in store.list_events(config.strategy_id)) == 4


def test_upper_seed_uses_three_price_protected_buys_and_pairs_sells() -> None:
    class CrossingExchange(FakeExchange):
        def place_limit_order(self, symbol, side, position_side, quantity, price, client_order_id, post_only=False):
            order_id = super().place_limit_order(
                symbol, side, position_side, quantity, price, client_order_id, post_only,
            )
            if side == OrderSide.BUY and not post_only and Decimal(price) >= self.mark:
                self.fill(order_id, self.mark)
            return order_id

    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "upper-seed-orders.sqlite3")
        exchange = CrossingExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        upper_buys = [order for order in exchange.placed
                      if order["side"] == OrderSide.BUY and not order["post_only"]]
        assert len(upper_buys) == 3
        assert exchange.calls.get("place_market_order", 0) == 0
        engine.tick()
        seeded = [cell for cell in store.list_cells(config.strategy_id)
                  if cell.stage == CellStage.PENDING_EXIT and cell.buy_price > Decimal("100")]
        assert len(seeded) == 3
        assert all(cell.exit_order_id is not None for cell in seeded)
        first = seeded[0]
        exchange.fill(first.exit_order_id, first.sell_price)
        exchange.mark = first.sell_price
        engine.tick()
        assert store.upper_seed_active_count(config.strategy_id) <= 3
        assert sum(e["event_type"] == "UPPER_SEED_TRIGGERED"
                   for e in store.list_events(config.strategy_id)) == 4
        exchange.mark = Decimal("90")
        engine.tick()
        assert sum((cell.open_qty for cell in store.list_cells(config.strategy_id)), Decimal("0")) > 0
        assert store.upper_seed_active_count(config.strategy_id) <= 3
        assert sum(e["event_type"] == "UPPER_SEED_TRIGGERED"
                   for e in store.list_events(config.strategy_id)) == 4


def test_upper_seed_topup_does_not_activate_the_rest_of_the_range() -> None:
    class CrossingExchange(FakeExchange):
        def place_limit_order(self, symbol, side, position_side, quantity, price, client_order_id, post_only=False):
            order_id = super().place_limit_order(
                symbol, side, position_side, quantity, price, client_order_id, post_only,
            )
            if side == OrderSide.BUY and not post_only and Decimal(price) >= self.mark:
                self.fill(order_id, self.mark)
            return order_id

    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "upper-seed-topup.sqlite3")
        exchange = CrossingExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            upper_seed_count=3,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        engine.tick()
        untouched = {
            cell.cell_id for cell in store.list_cells(config.strategy_id)
            if cell.stage == CellStage.UNTRIGGERED
        }
        assert untouched
        store.create_capital_action("upper-seed-topup", config.strategy_id, "topup", Decimal("400"))
        engine.tick()
        for mark in (Decimal("100"), Decimal("90"), Decimal("100")) * 5:
            exchange.mark = mark
            engine.tick()
        cells = store.list_cells(config.strategy_id)
        assert untouched.issubset({cell.cell_id for cell in cells if cell.stage == CellStage.UNTRIGGERED})
        assert store.upper_seed_active_count(config.strategy_id) == 3
        assert sum(e["event_type"] == "UPPER_SEED_TRIGGERED"
                   for e in store.list_events(config.strategy_id)) == 3
        assert store.get_strategy(config.strategy_id).grid_budget_usdt == Decimal("4400")
        assert exchange.calls.get("place_market_order", 0) == 1  # Aggregate top-up only.


def test_upper_seed_preview_and_running_setting_are_persisted() -> None:
    with tempfile.TemporaryDirectory() as directory:
        exchange = FakeExchange(Decimal("100"))
        client = TestClient(create_app(Path(directory) / "upper-seed-api.sqlite3", lambda: exchange))
        payload = {
            "symbol": "SOLUSDT", "lower_price": "80", "upper_price": "120",
            "grid_count": 40, "grid_budget_usdt": "4000",
            "fixed_entry_mode": "price_triggered", "upper_seed_count": 3,
        }
        preview = client.post("/fixed-grids/preview", json=payload)
        assert preview.status_code == 200, preview.text
        assert preview.json()["allocation"]["initial_upper_seed_cell_count"] == 3
        assert Decimal(preview.json()["allocation"]["estimated_upper_seed_buy_usdt"]) > 0
        created = client.post("/fixed-grids", json=payload)
        assert created.status_code == 201, created.text
        sid = created.json()["strategy_id"]
        assert created.json()["upper_seed_count"] == 3
        disabled = client.post(f"/strategies/{sid}/upper-seed", json={"count": 0})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["upper_seed_count"] == 0
        enabled = client.post(f"/strategies/{sid}/upper-seed", json={"count": 3})
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["upper_seed_count"] == 3
        invalid = client.post(f"/strategies/{sid}/upper-seed", json={"count": 2})
        assert invalid.status_code == 400


def test_triggered_fixed_grid_preview_has_no_seed_buy() -> None:
    with tempfile.TemporaryDirectory() as directory:
        exchange = FakeExchange(Decimal("100"))
        client = TestClient(create_app(Path(directory) / "api.sqlite3", lambda: exchange))
        payload = {
            "symbol": "SOLUSDT", "lower_price": "80", "upper_price": "120",
            "grid_count": 4, "grid_budget_usdt": "400",
            "fixed_entry_mode": "price_triggered",
        }
        preview = client.post("/fixed-grids/preview", json=payload)
        assert preview.status_code == 200, preview.text
        assert preview.json()["allocation"]["seed_quantity"] == "0"
        assert preview.json()["allocation"]["initial_sell_order_count"] == 0
        assert preview.json()["allocation"]["initial_triggerable_buy_cell_count"] == 3
        created = client.post("/fixed-grids", json=payload)
        assert created.status_code == 201, created.text
        assert created.json()["fixed_entry_mode"] == "price_triggered"
        assert client.get("/strategies").json()[0]["fixed_entry_mode"] == "price_triggered"
        client.close()


def test_triggered_cells_stay_armed_with_only_ten_live_buy_orders() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "window.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        armed = [cell for cell in store.list_cells(config.strategy_id)
                 if cell.stage == CellStage.PENDING_ENTRY]
        assert len(armed) > 10
        assert len(exchange.get_open_orders(config.symbol)) == 10
        assert exchange.get_positions() == []
        assert exchange.calls.get("place_market_order", 0) == 0

        exchange.mark = Decimal("95")
        engine.tick()
        # Once crossed, the trigger remains sticky even after the mark falls.
        assert all(store.get_cell(config.strategy_id, cell.cell_id).stage == CellStage.PENDING_ENTRY
                   for cell in armed)
        assert len(exchange.get_open_orders(config.symbol)) <= 10


def test_triggered_grid_recovers_from_error_and_pairs_buy_filled_during_outage() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "recovery.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 40,
            Decimal("4000"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        pending = next(
            cell for cell in store.list_cells(config.strategy_id)
            if cell.entry_order_id is not None
        )
        exchange.fill(pending.entry_order_id, pending.buy_price)
        # A transient exchange failure leaves the scheduler retrying an ERROR
        # strategy. The fill must still be paired on the next successful tick.
        store.set_status(config.strategy_id, StrategyStatus.ERROR)

        engine.tick()

        recovered = store.get_cell(config.strategy_id, pending.cell_id)
        assert recovered is not None and recovered.stage == CellStage.PENDING_EXIT
        assert recovered.exit_order_id is not None
        assert exchange.orders[recovered.exit_order_id].side == OrderSide.SELL
        assert store.get_strategy(config.strategy_id).status == StrategyStatus.RUNNING


def test_late_fee_history_reinvests_into_already_rearmed_buy() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "late-fee.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        config = GridService(store).create_fixed(
            "SOLUSDT", Decimal("80"), Decimal("120"), 1,
            Decimal("100"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            auto_reinvest_enabled=True, auto_reinvest_percent=Decimal("50"),
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        cell = store.list_cells(config.strategy_id)[0]
        first_buy = cell.entry_order_id
        exchange.fill(first_buy, cell.buy_price)
        engine.tick()
        cell = store.list_cells(config.strategy_id)[0]
        first_sell = cell.exit_order_id
        exchange.fill(first_sell, cell.sell_price)
        exchange.mark = cell.sell_price
        engine.tick()  # Exchange fee history has not arrived yet; next buy is rearmed.
        rearmed = store.list_cells(config.strategy_id)[0]
        assert rearmed.stage == CellStage.PENDING_ENTRY and rearmed.entry_order_id is not None
        original_qty = exchange.orders[rearmed.entry_order_id].original_qty
        assert store.list_cell_reinvestments(config.strategy_id) == []

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        store.save_strategy_trades(config.strategy_id, [
            {"id": 1, "orderId": first_buy, "side": "BUY", "qty": str(original_qty),
             "price": str(cell.buy_price), "realizedPnl": "0", "commission": "0.01",
             "commissionAsset": "USDT", "time": now_ms},
            {"id": 2, "orderId": first_sell, "side": "SELL", "qty": str(original_qty),
             "price": str(cell.sell_price), "realizedPnl": "0", "commission": "0.01",
             "commissionAsset": "USDT", "time": now_ms + 1},
        ])
        exchange.get_user_trades = lambda symbol, **kwargs: []
        for _ in range(engine.REINVEST_EVERY_TICKS):
            engine.tick()

        after = store.list_cells(config.strategy_id)[0]
        assert len(store.list_cell_reinvestments(config.strategy_id)) == 1
        eligible = (original_qty * (cell.sell_price - cell.buy_price) - Decimal("0.02")) / 2
        units = int(eligible / (cell.buy_price * exchange.filters.step_size))
        assert after.budget_usdt == Decimal("100") + units * cell.buy_price * exchange.filters.step_size
        assert after.entry_order_id is not None
        assert exchange.orders[after.entry_order_id].original_qty == original_qty + units * exchange.filters.step_size
        assert exchange.calls.get("place_market_order", 0) == 0


def test_triggered_grid_accepts_funded_downside_without_full_budget() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "cash-preview.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        exchange.available_balance = Decimal("350")
        config = GridService(store).create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        FixedGridEngine(store, exchange, config.strategy_id).tick()
        assert len(exchange.get_open_orders(config.symbol)) == 3
        assert exchange.get_positions() == []
        assert exchange.calls.get("place_market_order", 0) == 0

        with tempfile.TemporaryDirectory() as lower_directory:
            low_store = SQLiteStore(Path(lower_directory) / "underfunded.sqlite3")
            low_exchange = FakeExchange(Decimal("100"))
            low_exchange.available_balance = Decimal("303")
            low_config = GridService(low_store).create_fixed(
                "SOXLUSDT", Decimal("80"), Decimal("120"), 4,
                Decimal("400"), Decimal("0.01"),
                fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
            )
            low_store.mark_started(low_config.strategy_id)
            with pytest.raises(ValueError, match="triggered downside requirement"):
                FixedGridEngine(low_store, low_exchange, low_config.strategy_id).tick()
            assert low_exchange.get_open_orders(low_config.symbol) == []


def test_triggered_grid_waits_for_cash_without_stopping_or_overplacing() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "cash-gate.sqlite3")
        exchange = FakeExchange(Decimal("100"))
        exchange.available_balance = Decimal("400")
        config = GridService(store).create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        for order in exchange.get_open_orders(config.symbol):
            exchange.cancel_order(config.symbol, order.order_id)
        exchange.available_balance = Decimal("250")
        engine.tick()
        assert len(exchange.get_open_orders(config.symbol)) == 2
        assert store.get_strategy(config.strategy_id).status == StrategyStatus.RUNNING
        assert any(event["event_type"] == "TRIGGERED_ENTRY_FUNDS_WAIT"
                   for event in store.list_events(config.strategy_id))

        exchange.available_balance = Decimal("50")
        engine.tick()
        assert len(exchange.get_open_orders(config.symbol)) == 2
        exchange.available_balance = Decimal("200")
        engine.tick()
        assert len(exchange.get_open_orders(config.symbol)) == 3
        assert any(event["event_type"] == "TRIGGERED_ENTRY_FUNDS_AVAILABLE"
                   for event in store.list_events(config.strategy_id))


def test_triggered_grid_margin_rejection_waits_for_next_cycle() -> None:
    class OnceInsufficient(FakeExchange):
        rejected = False

        def place_limit_order(self, *args, **kwargs):
            if not self.rejected:
                self.rejected = True
                raise BinanceAPIError("Binance -2019: Margin is insufficient")
            return super().place_limit_order(*args, **kwargs)

    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteStore(Path(directory) / "margin-reject.sqlite3")
        exchange = OnceInsufficient(Decimal("100"))
        exchange.available_balance = Decimal("400")
        config = GridService(store).create_fixed(
            "SOXLUSDT", Decimal("80"), Decimal("120"), 4,
            Decimal("400"), Decimal("0.01"),
            fixed_entry_mode=FixedEntryMode.PRICE_TRIGGERED,
        )
        store.mark_started(config.strategy_id)
        engine = FixedGridEngine(store, exchange, config.strategy_id)
        engine.tick()
        assert store.get_strategy(config.strategy_id).status == StrategyStatus.RUNNING
        assert exchange.get_open_orders(config.symbol) == []
        assert any(event["event_type"] == "TRIGGERED_ENTRY_FUNDS_WAIT"
                   for event in store.list_events(config.strategy_id))
        engine.tick()
        assert exchange.get_open_orders(config.symbol)
