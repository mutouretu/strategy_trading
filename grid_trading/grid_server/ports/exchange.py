from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from ..domain import OrderSide, OrderSnapshot, PositionSnapshot, SymbolFilters


class OrderNotFoundError(RuntimeError):
    """The exchange no longer has a queryable record for an order id."""


class ExchangeExecutionUnknownError(RuntimeError):
    """A write may have reached the exchange but its final result is unknown."""


@dataclass(frozen=True)
class PositionAccountingSnapshot:
    """One exchange position snapshot for a continuous break-even basis."""

    quantity: Decimal
    average_price: Decimal
    platform_break_even: Decimal | None
    realized_pnl: Decimal | None
    closing_fee_rate: Decimal | None

    @property
    def continuous_break_even(self) -> Decimal | None:
        if (self.quantity <= 0 or self.realized_pnl is None
                or self.closing_fee_rate is None
                or not Decimal("0") <= self.closing_fee_rate < Decimal("1")):
            return None
        return (self.average_price - self.realized_pnl / self.quantity) / (
            Decimal("1") - self.closing_fee_rate
        )


class Exchange(Protocol):
    def get_mark_price(self, symbol: str) -> Decimal: ...

    def get_symbol_filters(self, symbol: str) -> SymbolFilters: ...

    def set_hedge_mode(self, enabled: bool) -> None: ...

    def set_leverage(self, symbol: str, leverage: int) -> None: ...

    def place_limit_order(
        self,
        symbol: str,
        side: OrderSide,
        position_side: str,
        quantity: Decimal,
        price: Decimal,
        client_order_id: str,
        post_only: bool = False,
    ) -> int: ...

    def place_market_order(
        self,
        symbol: str,
        side: OrderSide,
        position_side: str,
        quantity: Decimal,
        client_order_id: str,
    ) -> int: ...

    def get_available_balance(self, asset: str = "USDT") -> Decimal: ...

    def get_commission_rates(self, symbol: str) -> tuple[Decimal, Decimal]: ...

    def get_order(self, symbol: str, order_id: int) -> OrderSnapshot: ...

    def get_order_by_client_id(
        self,
        symbol: str,
        client_order_id: str,
    ) -> OrderSnapshot: ...

    def get_open_orders(self, symbol: str) -> list[OrderSnapshot]: ...

    def get_positions(self) -> list[PositionSnapshot]: ...

    def get_position_prices(
        self, symbol: str, position_side: str = "LONG",
    ) -> tuple[Decimal | None, Decimal | None]: ...

    def cancel_order(self, symbol: str, order_id: int) -> OrderSnapshot: ...
