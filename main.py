#!/usr/bin/env python3
"""
Interactive Bittensor stake / unstake tool.

python3 main.py --wallet my-wallet

Commands:
    in 28 10      -> stake 10 TAO to netuid 28
    out 28        -> unstake all from netuid 28
    out 28 10     -> unstake 10 Alpha from netuid 28
    pos 28        -> show position on netuid 28
    bal           -> show coldkey balance
    help          -> show commands
    q / quit      -> exit

Important:
- Always stakes to TARGET_HOTKEY_SS58.
- Wallet is initialized and coldkey is unlocked once at startup.
- Every command asks for confirmation before running.
- Raw SDK response is not printed.
- Auto slippage tolerance is enabled by default.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shlex
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Optional

import bittensor as bt


TARGET_HOTKEY_SS58 = "5Gq2gs4ft5dhhjbHabvVbAhjMCV2RgKmVJKAFCUWiirbRT21"
MIN_TX_AMOUNT = 0.0005


@dataclass
class AntiMevPolicy:
    mev_protection: bool = True
    safe_staking: bool = True
    safe_unstaking: bool = True
    allow_partial_stake: bool = False

    # Base fallback tolerance.
    # 0.005 = 0.5%
    rate_tolerance: float = 0.005

    # Auto-calculate tolerance from estimated slippage.
    auto_rate_tolerance: bool = True

    # Added on top of calculated slippage.
    # 0.01 = 1% extra buffer.
    tolerance_buffer: float = 0.01

    # Maximum allowed auto tolerance.
    # 1.0 = 100%; lower is safer but can fail for large swaps.
    max_rate_tolerance: float = 1.0

    # Warn in final check if tolerance is large.
    # 0.10 = 10%
    high_tolerance_warning: float = 0.10

    wait_for_inclusion: bool = True

    # Default is fast mode. We manually poll stake after submit.
    wait_for_finalization: bool = False
    wait_for_revealed_execution: bool = False

    period: Optional[int] = None


@dataclass
class TxResult:
    ok: bool
    action: str
    message: str
    network: str
    netuid: Optional[int] = None
    hotkey_ss58: Optional[str] = None
    before_stake: Optional[str] = None
    after_stake: Optional[str] = None
    balance: Optional[str] = None
    fee: Optional[str] = None
    tx_hash: Optional[str] = None


def setup_logger(verbose: bool = True) -> logging.Logger:
    logger = logging.getLogger("inout")
    logger.setLevel(logging.INFO if verbose else logging.WARNING)

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(handler)

    return logger


log = setup_logger()


@contextmanager
def progress_spinner(message: str):
    stop_event = threading.Event()

    def spin():
        symbols = "|/-\\"
        i = 0
        while not stop_event.is_set():
            print(f"\r{message} {symbols[i % len(symbols)]}", end="", flush=True)
            i += 1
            time.sleep(0.5)

        print("\r" + " " * (len(message) + 4) + "\r", end="", flush=True)

    thread = threading.Thread(target=spin, daemon=True)
    thread.start()

    try:
        yield
    finally:
        stop_event.set()
        thread.join(timeout=1)


def remove_none_values(data: Any) -> Any:
    if isinstance(data, dict):
        return {
            key: remove_none_values(value)
            for key, value in data.items()
            if value is not None
        }

    if isinstance(data, list):
        return [remove_none_values(item) for item in data]

    return data


def print_json(data: Any) -> None:
    if isinstance(data, TxResult):
        data = asdict(data)

    data = remove_none_values(data)

    # ensure_ascii=False prints τ directly instead of \u03c4.
    print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def confirm_action(title: str, details: dict[str, Any]) -> bool:
    print()
    print("=" * 72)
    print(f"FINAL CHECK: {title}")
    print("=" * 72)
    print_json(details)
    print("=" * 72)
    answer = input("Type 'yes' to continue, anything else to cancel: ").strip()

    if answer == "yes":
        print("Confirmed.")
        print()
        return True

    print("Cancelled.")
    print()
    return False


class BittensorStakeManager:
    def __init__(
        self,
        wallet_name: str,
        wallet_hotkey: Optional[str] = None,
        network: str = "finney",
        policy: Optional[AntiMevPolicy] = None,
        dry_run: bool = False,
    ):
        self.wallet_name = wallet_name
        self.wallet_hotkey = wallet_hotkey
        self.network = network
        self.policy = policy or AntiMevPolicy()
        self.dry_run = dry_run

        log.info(f"Connecting to Bittensor network: {network}")
        self.subtensor = bt.Subtensor(network=network)

        log.info(f"Loading wallet: {wallet_name}")
        if wallet_hotkey:
            self.wallet = bt.Wallet(name=wallet_name, hotkey=wallet_hotkey)
        else:
            self.wallet = bt.Wallet(name=wallet_name)

        if self.dry_run:
            log.warning("DRY-RUN mode enabled. Coldkey will not be unlocked.")
        else:
            log.info("Unlocking coldkey once. It will remain available until this program exits.")
            self.wallet.unlock_coldkey()
            log.info("Coldkey unlocked successfully.")

        log.info(f"Fixed validator hotkey: {TARGET_HOTKEY_SS58}")

    @property
    def coldkey_ss58(self) -> str:
        if hasattr(self.wallet, "coldkeypub") and self.wallet.coldkeypub:
            return self.wallet.coldkeypub.ss58_address

        if hasattr(self.wallet, "coldkey") and self.wallet.coldkey:
            return self.wallet.coldkey.ss58_address

        raise RuntimeError("Could not read coldkey SS58 address from wallet.")

    def get_balance(self) -> Any:
        return self.subtensor.get_balance(self.coldkey_ss58)

    def get_stake(self, netuid: int) -> Any:
        self._validate_netuid(netuid)

        return self.subtensor.get_stake(
            coldkey_ss58=self.coldkey_ss58,
            hotkey_ss58=TARGET_HOTKEY_SS58,
            netuid=netuid,
        )

    def policy_summary(self) -> dict[str, Any]:
        return {
            "mev_protection": self.policy.mev_protection,
            "safe_staking": self.policy.safe_staking,
            "safe_unstaking": self.policy.safe_unstaking,
            "allow_partial_stake": self.policy.allow_partial_stake,
            "base_rate_tolerance": self.policy.rate_tolerance,
            "auto_rate_tolerance": self.policy.auto_rate_tolerance,
            "tolerance_buffer": self.policy.tolerance_buffer,
            "max_rate_tolerance": self.policy.max_rate_tolerance,
            "high_tolerance_warning": self.policy.high_tolerance_warning,
            "wait_for_inclusion": self.policy.wait_for_inclusion,
            "wait_for_finalization": self.policy.wait_for_finalization,
            "wait_for_revealed_execution": self.policy.wait_for_revealed_execution,
            "period": self.policy.period,
        }

    def stake_tao(self, netuid: int, tao_amount: float) -> TxResult:
        """
        Stake TAO to the fixed validator hotkey.

        Main transaction call:
        self.subtensor.add_stake(...)
        """
        log.info(f"[STAKE] Command received: in {netuid} {tao_amount}")

        self._validate_netuid(netuid)
        self._validate_amount(tao_amount)
        log.info("[STAKE] Input validation passed.")

        log.info("[STAKE] Checking coldkey balance...")
        balance = self.get_balance()
        log.info(f"[STAKE] Current free balance: {balance}")

        self._ensure_balance(balance, tao_amount)
        log.info("[STAKE] Balance check passed.")

        log.info(f"[STAKE] Reading current stake on netuid {netuid}...")
        before_stake = self.get_stake(netuid)
        log.info(f"[STAKE] Current stake before tx: {before_stake}")

        tx_rate_tolerance, tolerance_info = self.get_effective_rate_tolerance(
            action="stake",
            netuid=netuid,
            amount=tao_amount,
        )
        log.info(f"[STAKE] Calculated rate_tolerance: {tx_rate_tolerance}")

        estimated_result = self.estimate_stake_result(
            netuid=netuid,
            tao_amount=tao_amount,
        )

        warning = self.build_tolerance_warning(tx_rate_tolerance)

        confirmed = confirm_action(
            "STAKE TAO",
            {
                "action": "stake",
                "network": self.network,
                "coldkey_ss58": self.coldkey_ss58,
                "fixed_hotkey_ss58": TARGET_HOTKEY_SS58,
                "netuid": netuid,
                "stake_amount_tao": tao_amount,
                "estimated_result": estimated_result,
                "current_balance": str(balance),
                "current_stake_before": str(before_stake),
                "calculated_tolerance": tolerance_info,
                "effective_rate_tolerance": tx_rate_tolerance,
                "effective_rate_tolerance_percent": tx_rate_tolerance * 100,
                "warning": warning,
                "dry_run": self.dry_run,
                "protection": self.policy_summary(),
            },
        )

        if not confirmed:
            return TxResult(
                ok=False,
                action="stake_cancelled",
                message="Cancelled by user before submitting transaction.",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(balance),
            )

        if self.dry_run:
            log.warning("[STAKE] DRY-RUN enabled. Transaction will not be submitted.")
            return TxResult(
                ok=True,
                action="stake_dry_run",
                message=(
                    f"DRY RUN: would stake {tao_amount} TAO "
                    f"to fixed hotkey on netuid {netuid}."
                ),
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(balance),
            )

        amount = bt.Balance.from_tao(tao_amount)

        try:
            log.info("[STAKE] Submitting stake transaction now...")

            with progress_spinner("[STAKE] Waiting for SDK submit/inclusion"):
                result = self.subtensor.add_stake(
                    wallet=self.wallet,
                    netuid=netuid,
                    hotkey_ss58=TARGET_HOTKEY_SS58,
                    amount=amount,
                    safe_staking=self.policy.safe_staking,
                    allow_partial_stake=self.policy.allow_partial_stake,
                    rate_tolerance=tx_rate_tolerance,
                    mev_protection=self.policy.mev_protection,
                    period=self.policy.period,
                    raise_error=True,
                    wait_for_inclusion=self.policy.wait_for_inclusion,
                    wait_for_finalization=self.policy.wait_for_finalization,
                    wait_for_revealed_execution=self.policy.wait_for_revealed_execution,
                )

            log.info("[STAKE] Transaction call returned from SDK.")
            log.info(f"[STAKE] Result: {self._result_message(result)}")
            log.info(f"[STAKE] Fee: {self._result_fee(result)}")
            log.info(f"[STAKE] Tx hash: {self._result_hash(result)}")

            after_stake = self.wait_for_stake_change(
                netuid=netuid,
                before_stake=before_stake,
                timeout_seconds=90,
                poll_seconds=3.0,
            )

            new_balance = self.get_balance()
            log.info(f"[STAKE] Balance after tx: {new_balance}")

            return TxResult(
                ok=self._result_success(result),
                action="stake",
                message=self._result_message(result),
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                after_stake=str(after_stake),
                balance=str(new_balance),
                fee=self._result_fee(result),
                tx_hash=self._result_hash(result),
            )

        except Exception as exc:
            log.exception("[STAKE] Stake failed.")
            return TxResult(
                ok=False,
                action="stake",
                message=f"Stake failed: {exc}",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(balance),
            )

    def unstake_alpha(self, netuid: int, alpha_amount: float) -> TxResult:
        """
        Unstake Alpha amount from the fixed validator hotkey.

        For dynamic subnets:
            out <netuid> <amount> means unstake Alpha amount.

        Main transaction call:
        self.subtensor.unstake(...)
        """
        log.info(f"[UNSTAKE] Command received: out {netuid} {alpha_amount}")

        self._validate_netuid(netuid)
        self._validate_amount(alpha_amount)
        log.info("[UNSTAKE] Input validation passed.")

        log.info(f"[UNSTAKE] Reading current stake on netuid {netuid}...")
        before_stake = self.get_stake(netuid)
        log.info(f"[UNSTAKE] Current stake before tx: {before_stake}")

        self._ensure_enough_stake(before_stake, alpha_amount)
        log.info("[UNSTAKE] Stake check passed.")

        current_balance = self.get_balance()

        tx_rate_tolerance, tolerance_info = self.get_effective_rate_tolerance(
            action="unstake",
            netuid=netuid,
            amount=alpha_amount,
        )
        log.info(f"[UNSTAKE] Calculated rate_tolerance: {tx_rate_tolerance}")

        estimated_result = self.estimate_unstake_result(
            netuid=netuid,
            alpha_amount=alpha_amount,
        )
        estimated_result = self.add_min_expected_tao(
            estimated_result=estimated_result,
            tx_rate_tolerance=tx_rate_tolerance,
        )

        warning = self.build_tolerance_warning(tx_rate_tolerance)

        confirmed = confirm_action(
            "UNSTAKE SPECIFIC ALPHA AMOUNT",
            {
                "action": "unstake",
                "network": self.network,
                "coldkey_ss58": self.coldkey_ss58,
                "fixed_hotkey_ss58": TARGET_HOTKEY_SS58,
                "netuid": netuid,
                "unstake_amount_alpha": alpha_amount,
                "estimated_result": estimated_result,
                "current_balance": str(current_balance),
                "current_stake_before": str(before_stake),
                "calculated_tolerance": tolerance_info,
                "effective_rate_tolerance": tx_rate_tolerance,
                "effective_rate_tolerance_percent": tx_rate_tolerance * 100,
                "warning": warning,
                "dry_run": self.dry_run,
                "protection": self.policy_summary(),
                "note": "For dynamic subnets, out <netuid> <amount> is Alpha amount, not TAO.",
            },
        )

        if not confirmed:
            return TxResult(
                ok=False,
                action="unstake_cancelled",
                message="Cancelled by user before submitting transaction.",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(current_balance),
            )

        if self.dry_run:
            log.warning("[UNSTAKE] DRY-RUN enabled. Transaction will not be submitted.")
            return TxResult(
                ok=True,
                action="unstake_dry_run",
                message=(
                    f"DRY RUN: would unstake {alpha_amount} Alpha "
                    f"from fixed hotkey on netuid {netuid}."
                ),
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(current_balance),
            )

        amount = bt.Balance.from_tao(alpha_amount).set_unit(netuid)

        try:
            log.info("[UNSTAKE] Submitting unstake transaction now...")

            with progress_spinner("[UNSTAKE] Waiting for SDK submit/inclusion"):
                result = self.subtensor.unstake(
                    wallet=self.wallet,
                    netuid=netuid,
                    hotkey_ss58=TARGET_HOTKEY_SS58,
                    amount=amount,
                    safe_unstaking=self.policy.safe_unstaking,
                    allow_partial_stake=self.policy.allow_partial_stake,
                    rate_tolerance=tx_rate_tolerance,
                    mev_protection=self.policy.mev_protection,
                    period=self.policy.period,
                    raise_error=True,
                    wait_for_inclusion=self.policy.wait_for_inclusion,
                    wait_for_finalization=self.policy.wait_for_finalization,
                    wait_for_revealed_execution=self.policy.wait_for_revealed_execution,
                )

            log.info("[UNSTAKE] Transaction call returned from SDK.")
            log.info(f"[UNSTAKE] Result: {self._result_message(result)}")
            log.info(f"[UNSTAKE] Fee: {self._result_fee(result)}")
            log.info(f"[UNSTAKE] Tx hash: {self._result_hash(result)}")

            after_stake = self.wait_for_stake_change(
                netuid=netuid,
                before_stake=before_stake,
                timeout_seconds=90,
                poll_seconds=3.0,
            )

            new_balance = self.get_balance()
            log.info(f"[UNSTAKE] Balance after tx: {new_balance}")

            return TxResult(
                ok=self._result_success(result),
                action="unstake",
                message=self._result_message(result),
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                after_stake=str(after_stake),
                balance=str(new_balance),
                fee=self._result_fee(result),
                tx_hash=self._result_hash(result),
            )

        except Exception as exc:
            log.exception("[UNSTAKE] Unstake failed.")
            return TxResult(
                ok=False,
                action="unstake",
                message=f"Unstake failed: {exc}",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(self.get_balance()),
            )

    def unstake_all(self, netuid: int) -> TxResult:
        """
        Unstake all from the fixed validator hotkey on one subnet.

        Main transaction call:
        self.subtensor.unstake_all(...)
        """
        log.info(f"[UNSTAKE_ALL] Command received: out {netuid}")

        self._validate_netuid(netuid)
        log.info("[UNSTAKE_ALL] Input validation passed.")

        log.info(f"[UNSTAKE_ALL] Reading current stake on netuid {netuid}...")
        before_stake = self.get_stake(netuid)
        log.info(f"[UNSTAKE_ALL] Current stake before tx: {before_stake}")

        alpha_amount = self._balance_to_float(before_stake)
        if alpha_amount <= 0:
            return TxResult(
                ok=False,
                action="unstake_all",
                message="No stake found to unstake.",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(self.get_balance()),
            )

        current_balance = self.get_balance()

        tx_rate_tolerance, tolerance_info = self.get_effective_rate_tolerance(
            action="unstake_all",
            netuid=netuid,
            amount=alpha_amount,
        )
        log.info(f"[UNSTAKE_ALL] Calculated rate_tolerance: {tx_rate_tolerance}")

        estimated_result = self.estimate_unstake_result(
            netuid=netuid,
            alpha_amount=alpha_amount,
        )
        estimated_result = self.add_min_expected_tao(
            estimated_result=estimated_result,
            tx_rate_tolerance=tx_rate_tolerance,
        )

        warning = self.build_tolerance_warning(tx_rate_tolerance)

        confirmed = confirm_action(
            "UNSTAKE ALL",
            {
                "action": "unstake_all",
                "network": self.network,
                "coldkey_ss58": self.coldkey_ss58,
                "fixed_hotkey_ss58": TARGET_HOTKEY_SS58,
                "netuid": netuid,
                "unstake": "ALL",
                "unstake_amount_alpha": alpha_amount,
                "estimated_result": estimated_result,
                "current_balance": str(current_balance),
                "current_stake_before": str(before_stake),
                "calculated_tolerance": tolerance_info,
                "effective_rate_tolerance": tx_rate_tolerance,
                "effective_rate_tolerance_percent": tx_rate_tolerance * 100,
                "warning": warning,
                "dry_run": self.dry_run,
                "protection": self.policy_summary(),
            },
        )

        if not confirmed:
            return TxResult(
                ok=False,
                action="unstake_all_cancelled",
                message="Cancelled by user before submitting transaction.",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(current_balance),
            )

        if self.dry_run:
            log.warning("[UNSTAKE_ALL] DRY-RUN enabled. Transaction will not be submitted.")
            return TxResult(
                ok=True,
                action="unstake_all_dry_run",
                message=f"DRY RUN: would unstake ALL from fixed hotkey on netuid {netuid}.",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(current_balance),
            )

        try:
            log.info("[UNSTAKE_ALL] Submitting unstake-all transaction now...")

            with progress_spinner("[UNSTAKE_ALL] Waiting for SDK submit/inclusion"):
                result = self.subtensor.unstake_all(
                    wallet=self.wallet,
                    netuid=netuid,
                    hotkey_ss58=TARGET_HOTKEY_SS58,
                    rate_tolerance=tx_rate_tolerance,
                    mev_protection=self.policy.mev_protection,
                    period=self.policy.period,
                    raise_error=True,
                    wait_for_inclusion=self.policy.wait_for_inclusion,
                    wait_for_finalization=self.policy.wait_for_finalization,
                    wait_for_revealed_execution=self.policy.wait_for_revealed_execution,
                )

            log.info("[UNSTAKE_ALL] Transaction call returned from SDK.")
            log.info(f"[UNSTAKE_ALL] Result: {self._result_message(result)}")
            log.info(f"[UNSTAKE_ALL] Fee: {self._result_fee(result)}")
            log.info(f"[UNSTAKE_ALL] Tx hash: {self._result_hash(result)}")

            after_stake = self.wait_for_stake_change(
                netuid=netuid,
                before_stake=before_stake,
                timeout_seconds=90,
                poll_seconds=3.0,
            )

            new_balance = self.get_balance()
            log.info(f"[UNSTAKE_ALL] Balance after tx: {new_balance}")

            return TxResult(
                ok=self._result_success(result),
                action="unstake_all",
                message=self._result_message(result),
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                after_stake=str(after_stake),
                balance=str(new_balance),
                fee=self._result_fee(result),
                tx_hash=self._result_hash(result),
            )

        except Exception as exc:
            log.exception("[UNSTAKE_ALL] Unstake all failed.")
            return TxResult(
                ok=False,
                action="unstake_all",
                message=f"Unstake all failed: {exc}",
                network=self.network,
                netuid=netuid,
                hotkey_ss58=TARGET_HOTKEY_SS58,
                before_stake=str(before_stake),
                balance=str(self.get_balance()),
            )

    def position(self, netuid: int) -> dict[str, str]:
        self._validate_netuid(netuid)

        return {
            "network": self.network,
            "coldkey_ss58": self.coldkey_ss58,
            "fixed_hotkey_ss58": TARGET_HOTKEY_SS58,
            "netuid": str(netuid),
            "balance": str(self.get_balance()),
            "stake": str(self.get_stake(netuid)),
        }

    def wait_for_stake_change(
        self,
        netuid: int,
        before_stake: Any,
        *,
        timeout_seconds: int = 90,
        poll_seconds: float = 3.0,
    ) -> Any:
        """
        Poll get_stake() until stake changes or timeout.
        """
        before_value = self._balance_to_float(before_stake)
        start = time.time()

        log.info(f"[CONFIRM] Watching stake on netuid {netuid} until it changes...")
        log.info(f"[CONFIRM] Before stake: {before_stake}")

        while True:
            current_stake = self.get_stake(netuid)
            current_value = self._balance_to_float(current_stake)

            if abs(current_value - before_value) > 0.000000001:
                log.info(f"[CONFIRM] Stake changed: {current_stake}")
                return current_stake

            elapsed = int(time.time() - start)

            if elapsed >= timeout_seconds:
                log.warning(
                    f"[CONFIRM] Timeout after {timeout_seconds}s. "
                    f"Stake still reads: {current_stake}"
                )
                return current_stake

            log.info(
                f"[CONFIRM] No visible stake change yet. "
                f"Elapsed={elapsed}s. Checking again in {poll_seconds}s..."
            )
            time.sleep(poll_seconds)

    def estimate_stake_result(self, netuid: int, tao_amount: float) -> dict[str, Any]:
        """
        Estimate how much Alpha will be received after staking TAO.
        """
        self._validate_netuid(netuid)
        self._validate_amount(tao_amount)

        if netuid == 0:
            alpha_balance = bt.Balance.from_tao(tao_amount)
            return {
                "netuid": netuid,
                "stake_amount_tao": tao_amount,
                "estimated_alpha_received": str(alpha_balance),
                "ideal_alpha_no_slippage": str(alpha_balance),
                "slippage_amount": "0",
                "slippage_percent": 0.0,
                "slippage_percent_display": "0.0000%",
                "note": "Root subnet uses TAO directly.",
            }

        subnet = self.subtensor.subnet(netuid=netuid)

        with_slippage = subnet.tao_to_alpha_with_slippage(tao_amount)

        if isinstance(with_slippage, tuple):
            alpha_received = with_slippage[0]
            slippage_amount = with_slippage[1] if len(with_slippage) > 1 else None
        else:
            alpha_received = with_slippage
            slippage_amount = None

        ideal_alpha = subnet.tao_to_alpha(tao_amount)
        slippage_percent = subnet.tao_to_alpha_with_slippage(
            tao_amount,
            percentage=True,
        )
        slippage_float = abs(self._as_float(slippage_percent))

        return {
            "netuid": netuid,
            "stake_amount_tao": tao_amount,
            "estimated_alpha_received": str(alpha_received),
            "ideal_alpha_no_slippage": str(ideal_alpha),
            "slippage_amount": str(slippage_amount),
            "slippage_percent": slippage_float,
            "slippage_percent_display": f"{slippage_float * 100:.4f}%",
            "note": (
                "Pre-execution estimate only. Final Alpha can differ because "
                "subnet AMM price can move before execution."
            ),
        }

    def estimate_unstake_result(self, netuid: int, alpha_amount: float) -> dict[str, Any]:
        """
        Estimate how much TAO will be received after unstaking Alpha.
        Always returns estimated_tao_received_now_float to avoid KeyError.
        """
        self._validate_netuid(netuid)
        self._validate_amount(alpha_amount)

        if netuid == 0:
            tao_balance = bt.Balance.from_tao(alpha_amount)
            tao_float = float(alpha_amount)

            return {
                "netuid": netuid,
                "unstake_amount_alpha": alpha_amount,
                "estimated_tao_received": str(tao_balance),
                "estimated_tao_received_now": str(tao_balance),
                "estimated_tao_received_now_float": tao_float,
                "ideal_tao_no_slippage": str(tao_balance),
                "slippage_amount": "0",
                "slippage_percent": 0.0,
                "slippage_percent_display": "0.0000%",
                "note": "Root subnet uses TAO directly.",
            }

        subnet = self.subtensor.subnet(netuid=netuid)
        alpha_balance = bt.Balance.from_tao(alpha_amount).set_unit(netuid)

        with_slippage = subnet.alpha_to_tao_with_slippage(alpha_balance)

        if isinstance(with_slippage, tuple):
            tao_received = with_slippage[0]
            slippage_amount = with_slippage[1] if len(with_slippage) > 1 else None
        else:
            tao_received = with_slippage
            slippage_amount = None

        ideal_tao = subnet.alpha_to_tao(alpha_balance)
        slippage_percent = subnet.alpha_to_tao_with_slippage(
            alpha_balance,
            percentage=True,
        )

        tao_received_float = self._balance_to_float(tao_received)
        slippage_float = abs(self._as_float(slippage_percent))

        return {
            "netuid": netuid,
            "unstake_amount_alpha": alpha_amount,

            # Both old and new key names are included.
            "estimated_tao_received": str(tao_received),
            "estimated_tao_received_now": str(tao_received),
            "estimated_tao_received_now_float": tao_received_float,

            "ideal_tao_no_slippage": str(ideal_tao),
            "slippage_amount": str(slippage_amount),
            "slippage_percent": slippage_float,
            "slippage_percent_display": f"{slippage_float * 100:.4f}%",
            "note": (
                "Pre-execution estimate only. Final TAO can differ because "
                "subnet AMM price can move before execution."
            ),
        }

    def add_min_expected_tao(
        self,
        estimated_result: dict[str, Any],
        tx_rate_tolerance: float,
    ) -> dict[str, Any]:
        """
        Adds a minimum expected TAO display based on effective rate tolerance.
        This is a safety-display number, not a guaranteed exact output.
        """
        tao_float = estimated_result.get("estimated_tao_received_now_float")

        if tao_float is None:
            tao_text = (
                estimated_result.get("estimated_tao_received_now")
                or estimated_result.get("estimated_tao_received")
            )

            if tao_text is None:
                estimated_result["minimum_expected_with_tolerance"] = "unknown"
                estimated_result["minimum_expected_with_tolerance_float"] = None
                estimated_result["minimum_expected_note"] = (
                    "Could not calculate minimum expected TAO because estimate was missing."
                )
                return estimated_result

            tao_float = self._balance_to_float(tao_text)
            estimated_result["estimated_tao_received_now_float"] = tao_float

        min_expected_tao = tao_float * (1 - tx_rate_tolerance)

        estimated_result["minimum_expected_with_tolerance"] = f"τ{min_expected_tao:.9f}"
        estimated_result["minimum_expected_with_tolerance_float"] = min_expected_tao
        estimated_result["minimum_expected_note"] = (
            "Minimum display is estimate_now * (1 - effective_rate_tolerance). "
            "It is a safety display, not a guaranteed exact received amount."
        )

        return estimated_result

    def calculate_stake_rate_tolerance(
        self,
        netuid: int,
        tao_amount: float,
    ) -> dict[str, Any]:
        """
        Calculate adaptive rate_tolerance for staking.
        """
        if netuid == 0:
            return {
                "netuid": netuid,
                "action": "stake",
                "calculated_slippage": 0.0,
                "calculated_slippage_percent": 0.0,
                "buffer": 0.0,
                "base_tolerance": self.policy.rate_tolerance,
                "recommended_tolerance": self.policy.rate_tolerance,
                "recommended_tolerance_percent": self.policy.rate_tolerance * 100,
                "note": "Root subnet uses TAO directly.",
            }

        subnet = self.subtensor.subnet(netuid=netuid)

        slippage = subnet.tao_to_alpha_with_slippage(
            tao_amount,
            percentage=True,
        )

        calculated_slippage = abs(self._as_float(slippage))

        recommended = max(
            self.policy.rate_tolerance,
            calculated_slippage + self.policy.tolerance_buffer,
        )
        recommended = self._clamp_tolerance(recommended)

        return {
            "netuid": netuid,
            "action": "stake",
            "amount_tao": tao_amount,
            "calculated_slippage": calculated_slippage,
            "calculated_slippage_percent": calculated_slippage * 100,
            "buffer": self.policy.tolerance_buffer,
            "buffer_percent": self.policy.tolerance_buffer * 100,
            "base_tolerance": self.policy.rate_tolerance,
            "base_tolerance_percent": self.policy.rate_tolerance * 100,
            "recommended_tolerance": recommended,
            "recommended_tolerance_percent": recommended * 100,
            "max_rate_tolerance": self.policy.max_rate_tolerance,
            "max_rate_tolerance_percent": self.policy.max_rate_tolerance * 100,
        }

    def calculate_unstake_rate_tolerance(
        self,
        netuid: int,
        alpha_amount: float,
    ) -> dict[str, Any]:
        """
        Calculate adaptive rate_tolerance for unstaking.
        """
        if netuid == 0:
            return {
                "netuid": netuid,
                "action": "unstake",
                "calculated_slippage": 0.0,
                "calculated_slippage_percent": 0.0,
                "buffer": 0.0,
                "base_tolerance": self.policy.rate_tolerance,
                "recommended_tolerance": self.policy.rate_tolerance,
                "recommended_tolerance_percent": self.policy.rate_tolerance * 100,
                "note": "Root subnet uses TAO directly.",
            }

        subnet = self.subtensor.subnet(netuid=netuid)
        alpha_balance = bt.Balance.from_tao(alpha_amount).set_unit(netuid)

        slippage = subnet.alpha_to_tao_with_slippage(
            alpha_balance,
            percentage=True,
        )

        calculated_slippage = abs(self._as_float(slippage))

        recommended = max(
            self.policy.rate_tolerance,
            calculated_slippage + self.policy.tolerance_buffer,
        )
        recommended = self._clamp_tolerance(recommended)

        return {
            "netuid": netuid,
            "action": "unstake",
            "amount_alpha": alpha_amount,
            "calculated_slippage": calculated_slippage,
            "calculated_slippage_percent": calculated_slippage * 100,
            "buffer": self.policy.tolerance_buffer,
            "buffer_percent": self.policy.tolerance_buffer * 100,
            "base_tolerance": self.policy.rate_tolerance,
            "base_tolerance_percent": self.policy.rate_tolerance * 100,
            "recommended_tolerance": recommended,
            "recommended_tolerance_percent": recommended * 100,
            "max_rate_tolerance": self.policy.max_rate_tolerance,
            "max_rate_tolerance_percent": self.policy.max_rate_tolerance * 100,
        }

    def get_effective_rate_tolerance(
        self,
        *,
        action: str,
        netuid: int,
        amount: Optional[float] = None,
    ) -> tuple[float, dict[str, Any]]:
        """
        Returns the actual rate_tolerance to use for the transaction.
        """
        if not self.policy.auto_rate_tolerance:
            return self.policy.rate_tolerance, {
                "auto_rate_tolerance": False,
                "rate_tolerance": self.policy.rate_tolerance,
                "rate_tolerance_percent": self.policy.rate_tolerance * 100,
            }

        if action == "stake":
            if amount is None:
                raise ValueError("Stake amount is required for tolerance calculation.")

            info = self.calculate_stake_rate_tolerance(netuid, amount)
            info["auto_rate_tolerance"] = True
            return float(info["recommended_tolerance"]), info

        if action == "unstake":
            if amount is None:
                raise ValueError("Unstake amount is required for tolerance calculation.")

            info = self.calculate_unstake_rate_tolerance(netuid, amount)
            info["auto_rate_tolerance"] = True
            return float(info["recommended_tolerance"]), info

        if action == "unstake_all":
            if amount is None:
                current_stake = self.get_stake(netuid)
                amount = self._balance_to_float(current_stake)
            else:
                current_stake = None

            info = self.calculate_unstake_rate_tolerance(netuid, amount)
            info["action"] = "unstake_all"
            info["amount_alpha"] = amount
            info["auto_rate_tolerance"] = True
            if current_stake is not None:
                info["current_stake"] = str(current_stake)

            return float(info["recommended_tolerance"]), info

        raise ValueError(f"Unknown action for tolerance calculation: {action}")

    def build_tolerance_warning(self, tx_rate_tolerance: float) -> Optional[str]:
        if tx_rate_tolerance >= self.policy.high_tolerance_warning:
            return (
                f"High slippage tolerance: {tx_rate_tolerance * 100:.4f}%. "
                "This subnet/amount may be illiquid. Consider using smaller chunks."
            )
        return None

    @staticmethod
    def _validate_netuid(netuid: int) -> None:
        if not isinstance(netuid, int) or netuid < 0:
            raise ValueError("netuid must be a non-negative integer.")

    @staticmethod
    def _validate_amount(amount: float) -> None:
        if amount <= 0:
            raise ValueError("amount must be greater than zero.")

        if amount < MIN_TX_AMOUNT:
            raise ValueError(f"amount must be at least {MIN_TX_AMOUNT}.")

    @staticmethod
    def _as_float(value: Any) -> float:
        """
        Convert SDK numeric-ish values to float.
        Handles float, int, Balance-like objects, tuples, and strings.
        """
        if value is None:
            return 0.0

        if isinstance(value, tuple):
            value = value[-1]

        if isinstance(value, (int, float)):
            return float(value)

        if hasattr(value, "tao"):
            return float(value.tao)

        text = str(value)
        text = (
            text.replace("τ", "")
            .replace("פ", "")
            .replace("ف", "")
            .replace("ו", "")
            .replace("ვ", "")
            .replace(",", "")
            .replace("%", "")
            .replace("\u200e", "")
            .replace("\u200f", "")
            .strip()
        )

        match = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text)
        if not match:
            raise ValueError(f"Could not parse numeric value from: {value}")

        return float(match.group(0))

    @staticmethod
    def _balance_to_float(balance: Any) -> float:
        return BittensorStakeManager._as_float(balance)

    def _ensure_balance(self, balance: Any, tao_amount: float) -> None:
        balance_tao = self._balance_to_float(balance)
        if balance_tao < tao_amount:
            raise ValueError(
                f"Insufficient balance. Balance={balance}; requested={tao_amount} TAO."
            )

    def _ensure_enough_stake(self, stake: Any, amount: float) -> None:
        stake_float = self._balance_to_float(stake)
        if stake_float < amount:
            raise ValueError(
                f"Insufficient stake. Current stake={stake}; requested={amount}."
            )

    def _clamp_tolerance(self, tolerance: float) -> float:
        if tolerance < 0:
            return 0.0

        if tolerance > self.policy.max_rate_tolerance:
            return self.policy.max_rate_tolerance

        return tolerance

    @staticmethod
    def _result_success(result: Any) -> bool:
        if hasattr(result, "success"):
            return bool(result.success)
        return bool(result)

    @staticmethod
    def _result_message(result: Any) -> str:
        if hasattr(result, "message") and result.message:
            return str(result.message)
        if hasattr(result, "error") and result.error:
            return str(result.error)
        return "Success" if BittensorStakeManager._result_success(result) else "Failed"

    @staticmethod
    def _result_fee(result: Any) -> Optional[str]:
        for attr in ("transaction_tao_fee", "extrinsic_fee"):
            value = getattr(result, attr, None)
            if value is not None:
                return str(value)
        return None

    @staticmethod
    def _result_hash(result: Any) -> Optional[str]:
        receipt = getattr(result, "extrinsic_receipt", None)

        if receipt is None:
            return None

        tx_hash = getattr(receipt, "extrinsic_hash", None)
        if tx_hash:
            return str(tx_hash)

        text = str(receipt)
        if "hash:" in text:
            return text.split("hash:", 1)[1].split(">", 1)[0].strip()

        return None


def print_help() -> None:
    print(
        """
Commands:
  in <netuid> <tao_amount>
      Stake TAO to the fixed validator hotkey.
      Example: in 28 10

  out <netuid>
      Unstake ALL from the fixed validator hotkey on that subnet.
      Example: out 28

  out <netuid> <alpha_amount>
      Unstake a specific Alpha amount from the fixed validator hotkey.
      Example: out 28 10

  pos <netuid>
      Show current stake position.
      Example: pos 28

  bal
      Show coldkey balance.

  help
      Show this help.

  q / quit / exit
      Exit program.
""".strip()
    )


def run_repl(manager: BittensorStakeManager) -> int:
    print()
    print("Interactive staking console started.")
    print("Type `help` for commands.")
    print("Every command requires confirmation before it runs.")
    print()

    while True:
        try:
            line = input("tao> ").strip()
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print("\nInterrupted. Type `quit` to exit.")
            continue

        if not line:
            continue

        try:
            parts = shlex.split(line)
        except ValueError as exc:
            print_json({"ok": False, "error": f"Could not parse input: {exc}"})
            continue

        command = parts[0].lower()

        try:
            if command in {"q", "quit", "exit"}:
                confirmed = confirm_action(
                    "EXIT PROGRAM",
                    {
                        "action": "exit",
                        "network": manager.network,
                        "coldkey_ss58": manager.coldkey_ss58,
                        "message": "Wallet object will be released when the process ends.",
                    },
                )

                if confirmed:
                    print("Exiting.")
                    return 0

                continue

            if command == "help":
                print_help()
                continue

            if command == "bal":
                confirmed = confirm_action(
                    "SHOW BALANCE",
                    {
                        "action": "balance",
                        "network": manager.network,
                        "coldkey_ss58": manager.coldkey_ss58,
                        "read_only": True,
                    },
                )

                if not confirmed:
                    continue

                print_json(
                    {
                        "network": manager.network,
                        "coldkey_ss58": manager.coldkey_ss58,
                        "balance": str(manager.get_balance()),
                    }
                )
                continue

            if command == "pos":
                if len(parts) != 2:
                    print_json({"ok": False, "error": "Usage: pos <netuid>"})
                    continue

                netuid = int(parts[1])

                confirmed = confirm_action(
                    "SHOW POSITION",
                    {
                        "action": "position",
                        "network": manager.network,
                        "coldkey_ss58": manager.coldkey_ss58,
                        "fixed_hotkey_ss58": TARGET_HOTKEY_SS58,
                        "netuid": netuid,
                        "read_only": True,
                    },
                )

                if not confirmed:
                    continue

                print_json(manager.position(netuid))
                continue

            if command == "in":
                if len(parts) != 3:
                    print_json({"ok": False, "error": "Usage: in <netuid> <tao_amount>"})
                    continue

                netuid = int(parts[1])
                tao_amount = float(parts[2])

                result = manager.stake_tao(
                    netuid=netuid,
                    tao_amount=tao_amount,
                )
                print_json(result)
                continue

            if command == "out":
                if len(parts) not in {2, 3}:
                    print_json(
                        {
                            "ok": False,
                            "error": "Usage: out <netuid> OR out <netuid> <alpha_amount>",
                        }
                    )
                    continue

                netuid = int(parts[1])

                if len(parts) == 2:
                    result = manager.unstake_all(netuid=netuid)
                else:
                    alpha_amount = float(parts[2])
                    result = manager.unstake_alpha(
                        netuid=netuid,
                        alpha_amount=alpha_amount,
                    )

                print_json(result)
                continue

            print_json(
                {
                    "ok": False,
                    "error": f"Unknown command: {command}. Type `help`.",
                }
            )

        except Exception as exc:
            print_json({"ok": False, "error": str(exc)})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interactive Bittensor stake / unstake tool with fixed validator hotkey."
    )

    parser.add_argument(
        "--wallet",
        required=True,
        help="Wallet coldkey name, for example: scoutminer",
    )
    parser.add_argument(
        "--wallet-hotkey",
        default=None,
        help="Optional wallet hotkey name, for example: default",
    )
    parser.add_argument(
        "--network",
        default="finney",
        choices=["test", "finney", "local"],
        help="Bittensor network. Default: finney.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not unlock coldkey and do not submit real transactions.",
    )
    parser.add_argument(
        "--rate-tolerance",
        type=float,
        default=0.005,
        help="Base fallback tolerance. 0.005 = 0.5%%.",
    )
    parser.add_argument(
        "--no-auto-tolerance",
        action="store_true",
        help="Disable automatic slippage-based rate_tolerance calculation.",
    )
    parser.add_argument(
        "--tolerance-buffer",
        type=float,
        default=0.01,
        help="Extra tolerance added to calculated slippage. 0.01 = 1%%.",
    )
    parser.add_argument(
        "--max-auto-tolerance",
        type=float,
        default=1.0,
        help="Maximum auto tolerance. 1.0 = 100%%.",
    )
    parser.add_argument(
        "--high-tolerance-warning",
        type=float,
        default=0.10,
        help="Warn when effective tolerance is at or above this value. 0.10 = 10%%.",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow partial execution if full amount exceeds price tolerance. Not recommended.",
    )
    parser.add_argument(
        "--disable-mev",
        action="store_true",
        help="Disable MEV Shield. Not recommended for mainnet.",
    )
    parser.add_argument(
        "--strict-wait",
        action="store_true",
        help="Wait inside SDK for finalization and MEV revealed execution. Slower.",
    )
    parser.add_argument(
        "--period",
        type=int,
        default=None,
        help="Optional transaction validity period in blocks.",
    )

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    policy = AntiMevPolicy(
        mev_protection=not args.disable_mev,
        safe_staking=True,
        safe_unstaking=True,
        allow_partial_stake=args.allow_partial,
        rate_tolerance=args.rate_tolerance,
        auto_rate_tolerance=not args.no_auto_tolerance,
        tolerance_buffer=args.tolerance_buffer,
        max_rate_tolerance=args.max_auto_tolerance,
        high_tolerance_warning=args.high_tolerance_warning,
        wait_for_inclusion=True,
        wait_for_finalization=args.strict_wait,
        wait_for_revealed_execution=args.strict_wait,
        period=args.period,
    )

    try:
        manager = BittensorStakeManager(
            wallet_name=args.wallet,
            wallet_hotkey=args.wallet_hotkey,
            network=args.network,
            policy=policy,
            dry_run=args.dry_run,
        )

        return run_repl(manager)

    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130

    except Exception as exc:
        print_json({"ok": False, "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
