"""Fees, levies, commissions and KYC limits, all in integer KOBO (never floats)."""
from __future__ import annotations

from dataclasses import dataclass

KOBO_PER_NAIRA = 100


def kobo(naira: float | int | None) -> int | None:
    return None if naira is None else int(round(naira * KOBO_PER_NAIRA))


@dataclass(frozen=True)
class Limits:
    single: int | None        # max per transaction (kobo)
    daily: int | None         # max debits per day (kobo)
    max_balance: int | None   # max wallet balance (kobo)


class Pricing:
    def __init__(self, fees_cfg: dict, kyc_cfg: dict):
        self.fees = fees_cfg or {}
        self._limits = {
            int(tier): Limits(
                kobo(v["single_tx_limit_ngn"]),
                kobo(v["daily_limit_ngn"]),
                kobo(v["max_balance_ngn"]),
            )
            for tier, v in kyc_cfg["tiers"].items()
        }

    def limits(self, tier: int) -> Limits:
        return self._limits[tier]

    @staticmethod
    def _component(rule: dict | None, amount: int) -> int:
        if not rule:
            return 0
        if amount < (kobo(rule.get("min_amount_ngn", 0)) or 0):
            return 0
        value = kobo(rule.get("flat_ngn", 0)) or 0
        if "percent" in rule:
            bps = round(rule["percent"] * 100)       # 1.5% -> 150 basis points (an integer)
            value += amount * bps // 10_000          # integer maths: exact, no float money
        if "cap_ngn" in rule:
            value = min(value, kobo(rule["cap_ngn"]))
        return value

    def charges(self, txn_type: str, amount: int) -> tuple[int, int, int]:
        """Return (fee, levy, commission) in kobo for one transaction."""
        rule = self.fees.get(txn_type) or {}
        return (
            self._component(rule.get("fee"), amount),
            self._component(rule.get("levy"), amount),
            self._component(rule.get("commission"), amount),
        )
