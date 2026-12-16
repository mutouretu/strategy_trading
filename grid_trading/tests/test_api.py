from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from grid_server.api import create_app
from grid_server.domain import CellStage
from tests.fakes import FakeExchange


class APITests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.exchange = FakeExchange(Decimal("105"))
        self.app = create_app(Path(self.tempdir.name) / "api.sqlite3", lambda: self.exchange)
        self.client = TestClient(self.app)
        self.payload = {
            "symbol": "BTCUSDT",
            "mode": "long",
            "anchor_price": "110",
            "grid_ratio": "0.10",
            "grid_count": 3,
            "order_usdt": "100",
            "leverage": 3,
            "poll_interval_sec": 50.0,
            "move_grid": True,
        }

    def tearDown(self):
        self.client.close()
        self.tempdir.cleanup()

    def test_preview_create_list_and_cells(self):
        preview = self.client.post("/strategies/preview", json=self.payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(len(preview.json()["cells"]), 3)
        self.assertEqual(preview.json()["cells"][-1]["sell_price"], "110")

        created = self.client.post("/strategies", json=self.payload)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["poll_interval_sec"], 50.0)
        self.assertIsNotNone(created.json()["lower_price"])
        self.assertIsNotNone(created.json()["upper_price"])
        self.assertEqual(created.json()["entered"], 0)
        strategy_id = created.json()["strategy_id"]

        listed = self.client.get("/strategies").json()
        self.assertEqual([item["strategy_id"] for item in listed], [strategy_id])
        self.assertEqual(len(self.client.get(f"/strategies/{strategy_id}/cells").json()), 3)

    def test_health_reports_configuration_without_exposing_credentials(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertIsInstance(response.json()["binance_configured"], bool)
        self.assertNotIn("api_key", response.text.lower())
        self.assertNotIn("api_secret", response.text.lower())

    def test_same_symbol_can_have_multiple_strategy_groups(self):
        first = self.client.post("/strategies", json=self.payload).json()
        second = self.client.post("/strategies", json=self.payload).json()
        self.assertNotEqual(first["strategy_id"], second["strategy_id"])
        listed = self.client.get("/strategies").json()
        self.assertEqual([item["symbol"] for item in listed], ["BTCUSDT", "BTCUSDT"])

    def test_edit_rejected_after_configuration_has_been_dispatched(self):
        created = self.client.post("/strategies", json=self.payload).json()
        strategy_id = created["strategy_id"]
        self.app.state.store.mark_started(strategy_id)

        changed = dict(self.payload)
        changed["grid_count"] = 4
        response = self.client.put(f"/strategies/{strategy_id}", json=changed)
        self.assertEqual(response.status_code, 409)
        self.assertIn("immutable", response.json()["detail"])

    def test_manual_price_refresh(self):
        strategy_id = self.client.post("/strategies", json=self.payload).json()["strategy_id"]
        response = self.client.post(f"/strategies/{strategy_id}/refresh-price")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mark_price"], "105")

    def test_position_pool_endpoint_starts_empty(self):
        response = self.client.get("/position-pools")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_trade_activity_reads_only_its_strategy(self):
        strategy_id = self.client.post("/strategies", json=self.payload).json()["strategy_id"]
        self.app.state.store.mark_started(strategy_id)
        self.app.state.store.append_event(strategy_id, "CYCLE_CLOSED", {"cycle_count": 1})

        response = self.client.get(f"/strategies/{strategy_id}/trade-activity")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["strategy_id"], strategy_id)
        self.assertEqual(response.json()["period_hours"], 4)
        self.assertLessEqual(len(response.json()["periods"]), 50)
        daily = self.client.get(
            f"/strategies/{strategy_id}/trade-activity?period_hours=24",
        )
        self.assertEqual(daily.status_code, 200)
        self.assertEqual(daily.json()["period_hours"], 24)
        self.assertEqual(
            self.client.get(
                f"/strategies/{strategy_id}/trade-activity?period_hours=3",
            ).status_code, 422,
        )
        self.assertEqual(
            self.client.get("/strategies/missing/trade-activity").status_code, 404,
        )

    def test_projected_break_even_and_hourly_chart_endpoints(self):
        fixed = self.client.post("/fixed-grids", json={
            "symbol": "SOXLUSDT", "lower_price": "80", "upper_price": "110",
            "grid_count": 4, "grid_budget_usdt": "400",
        })
        self.assertEqual(fixed.status_code, 201, fixed.text)
        strategy_id = fixed.json()["strategy_id"]
        self.app.state.store.mark_started(strategy_id)
        for cell in self.app.state.store.list_cells(strategy_id)[:2]:
            cell.stage = CellStage.PENDING_EXIT
            cell.open_qty = Decimal("1")
            self.app.state.store.save_cell(cell)
        self.exchange.mark = Decimal("85")
        self.exchange.set_position("SOXLUSDT", "LONG", Decimal("2"))
        self.exchange.get_position_prices = lambda symbol, side="LONG": (
            Decimal("90"), Decimal("90"),
        )

        response = self.client.get(f"/strategies/{strategy_id}/projected-break-even")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["sell_count"], 1)
        first_samples = self.app.state.store.list_break_even_samples(
            strategy_id, "2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00",
        )
        self.assertEqual(len(first_samples), 1)
        self.exchange.mark = Decimal("86")
        self.client.get(f"/strategies/{strategy_id}/projected-break-even")
        self.assertEqual(self.app.state.store.list_break_even_samples(
            strategy_id, "2000-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00",
        ), first_samples)

        self.exchange.get_position_prices = lambda symbol, side="LONG": (
            Decimal("90"), Decimal("0"),
        )
        zero_break_even = self.client.get(f"/strategies/{strategy_id}/projected-break-even")
        self.assertEqual(zero_break_even.status_code, 200, zero_break_even.text)
        self.assertEqual(zero_break_even.json()["platform_break_even"], "0")
        self.exchange.mark = Decimal("0")
        zero_mark = self.client.get(f"/strategies/{strategy_id}/projected-break-even")
        self.assertEqual(zero_mark.status_code, 200, zero_mark.text)
        self.assertEqual(zero_mark.json()["status"], "unavailable")

        activity = self.client.get(f"/strategies/{strategy_id}/break-even-activity")
        self.assertEqual(activity.status_code, 200, activity.text)
        self.assertEqual(activity.json()["period_hours"], 4)
        daily = self.client.get(
            f"/strategies/{strategy_id}/break-even-activity?period_hours=24",
        )
        self.assertEqual(daily.status_code, 200)
        self.assertEqual(daily.json()["period_hours"], 24)

    def test_cells_include_recorded_entry_and_remaining_exit_quantities(self):
        strategy_id = self.client.post("/strategies", json=self.payload).json()["strategy_id"]
        cell = self.app.state.store.list_cells(strategy_id)[0]
        cell.stage = CellStage.PENDING_EXIT
        cell.entry_order_id = 101
        cell.exit_order_id = 202
        cell.open_qty = Decimal("0.800")
        cell.exit_executed_qty = Decimal("0.200")
        self.app.state.store.save_cell(cell)
        self.app.state.store.append_event(
            strategy_id,
            "ENTRY_FILLED",
            {"order_id": 101, "qty": "1.000"},
            cell.cell_id,
        )
        self.app.state.store.append_event(
            strategy_id,
            "EXIT_PLACED",
            {"order_id": 202, "qty": "1.000"},
            cell.cell_id,
        )

        payload = self.client.get(f"/strategies/{strategy_id}/cells").json()[0]

        self.assertEqual(payload["entry_qty"], "1.000")
        self.assertEqual(payload["exit_qty"], "0.800")

    def test_running_strategy_can_queue_and_list_boundary_cell_action(self):
        strategy_id = self.client.post("/strategies", json=self.payload).json()["strategy_id"]
        self.app.state.store.mark_started(strategy_id)

        queued = self.client.post(
            f"/strategies/{strategy_id}/cell-actions",
            json={"operation": "add", "boundary": "upper"},
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        self.assertEqual(queued.json()["status"], "pending")
        self.assertEqual(queued.json()["boundary"], "upper")

        actions = self.client.get(f"/strategies/{strategy_id}/cell-actions")
        self.assertEqual(actions.status_code, 200)
        self.assertEqual(actions.json()[0]["id"], queued.json()["id"])

    def test_cell_action_is_rejected_for_draft_strategy(self):
        strategy_id = self.client.post("/strategies", json=self.payload).json()["strategy_id"]
        response = self.client.post(
            f"/strategies/{strategy_id}/cell-actions",
            json={"operation": "remove", "boundary": "lower"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("running strategy", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
