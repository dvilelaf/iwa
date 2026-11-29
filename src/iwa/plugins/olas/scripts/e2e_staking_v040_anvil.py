#!/usr/bin/env python3
r"""End-to-end check of StakingToken v0.2.0 and v0.4.0 support on an Anvil fork of Gnosis.

It takes a real trader service (agent 25, 10k OLAS) staked in a depleted v0.2.0
contract and runs iwa's own ServiceManager code against the fork:

    unstake from v0.2.0 -> stake in Omenstrat X (v0.4.0) -> 2 mech requests
    -> +1 day -> checkpoint -> claim (rewards must land in the multisig)
    -> +3 days -> unstake from v0.4.0

Transactions are sent from impersonated accounts, so no keys are needed.
iwa compares epochs against the wall clock, so while the script runs its
"now" is the fork's latest block timestamp (the fork is fast-forwarded).
Nothing here can reach mainnet: ChainList enrichment is disabled and the only
RPC is the local fork.

Usage:
    anvil --fork-url https://rpc.gnosischain.com --port 8545 --silent &
    cd "$(mktemp -d)" && GNOSIS_RPC=http://127.0.0.1:8545 TESTING=false \\
        CHAINLIST_ENRICHMENT=false python -I path/to/e2e_staking_v040_anvil.py
"""

import os
import sys
import time
import types
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ANVIL_RPC = os.environ.get("GNOSIS_RPC", "http://127.0.0.1:8545")
if "127.0.0.1" not in ANVIL_RPC and "localhost" not in ANVIL_RPC:
    sys.exit(f"Refusing to run against a non-local RPC: {ANVIL_RPC}")
os.environ.setdefault("TESTING", "false")
os.environ.setdefault("CHAINLIST_ENRICHMENT", "false")

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))  # <repo>/src

from web3 import Web3  # noqa: E402

from iwa.core.chain import ChainInterfaces  # noqa: E402
from iwa.core.types import EthereumAddress  # noqa: E402
from iwa.plugins.olas.constants import (  # noqa: E402
    OLAS_CONTRACTS,
    OLAS_TOKEN_ADDRESS_GNOSIS,
    PAYMENT_TYPE_NATIVE,
)
from iwa.plugins.olas.contracts.mech_marketplace import MechMarketplaceContract  # noqa: E402
from iwa.plugins.olas.contracts.service import ServiceRegistryContract  # noqa: E402
from iwa.plugins.olas.contracts.staking import StakingContract, StakingState  # noqa: E402
from iwa.plugins.olas.models import OlasConfig, Service  # noqa: E402
from iwa.plugins.olas.service_manager import ServiceManager  # noqa: E402
from iwa.plugins.olas.service_manager.mech import DEFAULT_PRIORITY_MECH  # noqa: E402

OLD_CONTRACT = "0x1E90522b45c771DCF5f79645B9e96551d2ECaF62"  # QS Expert 2 MM v2 (v0.2.0, depleted)
NEW_CONTRACT = "0xd467492f65fca11786982b9743ed4e1f79ce81a1"  # Omenstrat X (v0.4.0)
MARKETPLACE = OLAS_CONTRACTS["gnosis"]["OLAS_MECH_MARKETPLACE_V2"]
PRIORITY_MECH = DEFAULT_PRIORITY_MECH[str(MARKETPLACE)][0]
ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "address"}],
        "outputs": [{"type": "uint256"}],
    }
]

w3 = Web3(Web3.HTTPProvider(ANVIL_RPC))
olas = w3.eth.contract(address=str(EthereumAddress(OLAS_TOKEN_ADDRESS_GNOSIS)), abi=ERC20_ABI)
failures: list = []


def check(cond: bool, msg: str) -> None:
    """Print and record a check result."""
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


def impersonate(addr: str) -> str:
    """Impersonate an account on the fork and give it gas money."""
    addr = str(EthereumAddress(addr))
    w3.provider.make_request("anvil_impersonateAccount", [addr])
    w3.provider.make_request("anvil_setBalance", [addr, hex(10**21)])
    return addr


def chain_now() -> float:
    """Timestamp of the fork's latest block."""
    return float(w3.eth.get_block("latest")["timestamp"])


class ChainDatetime(datetime):
    """datetime whose now() is the fork's time."""

    @classmethod
    def now(cls, tz=None):
        """Return the fork's current time."""
        return datetime.fromtimestamp(chain_now(), tz=tz or timezone.utc)


def chain_clock() -> ExitStack:
    """Make iwa's staking code read "now" from the fork instead of the wall clock."""
    fake_time = types.SimpleNamespace(
        **{k: getattr(time, k) for k in dir(time) if not k.startswith("__")}
    )
    fake_time.time = chain_now
    stack = ExitStack()
    for target in (
        "iwa.plugins.olas.contracts.staking.datetime",
        "iwa.plugins.olas.service_manager.staking.datetime",
    ):
        stack.enter_context(patch(target, ChainDatetime))
    stack.enter_context(patch("iwa.plugins.olas.contracts.staking.time", fake_time))
    return stack


def warp(seconds: int) -> None:
    """Advance the fork's clock and mine a block."""
    w3.provider.make_request("evm_increaseTime", [seconds])
    w3.provider.make_request("evm_mine", [])


class _Accounts:
    def get_tag_by_address(self, _addr):
        """No tags on the fork."""
        return None


class _Master:
    address = "0x000000000000000000000000000000000000bEEF"


class AnvilWallet:
    """Minimal wallet: sends every tx from the impersonated signer."""

    account_service = _Accounts()
    master_account = _Master()

    def sign_and_send_transaction(self, transaction, signer_address_or_tag, chain_name, tags=None):
        """Send the tx from the impersonated signer and wait for the receipt."""
        sender = impersonate(signer_address_or_tag)
        tx = {k: transaction[k] for k in ("to", "data", "value") if k in transaction}
        tx["from"] = sender
        tx_hash = w3.eth.send_transaction(tx)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
        return receipt["status"] == 1, receipt


def pick_service(old: StakingContract):
    """Pick a service in the old contract that is past its minimum staking duration."""
    for sid in old.get_service_ids():
        info = old.get_service_info(sid)
        if chain_now() > info["ts_start"] + old.min_staking_duration:
            return sid, info
    sys.exit("No unstakeable service found in the old contract")


def build_manager(sid: int, info: dict) -> ServiceManager:
    """Build a ServiceManager for the service without touching config files."""
    manager = ServiceManager.__new__(ServiceManager)
    manager.wallet = AnvilWallet()
    manager.olas_config = OlasConfig()
    manager.service = Service(
        service_name=f"anvil_{sid}",
        chain_name="gnosis",
        service_id=sid,
        agent_ids=[25],
        service_owner_eoa_address=info["owner_address"],
        multisig_address=info["multisig_address"],
        staking_contract_address=OLD_CONTRACT,
        token_address=str(OLAS_TOKEN_ADDRESS_GNOSIS),
    )
    manager.chain_name = "gnosis"
    manager.chain_interface = ChainInterfaces().get("gnosis")
    manager.registry = ServiceRegistryContract(
        OLAS_CONTRACTS["gnosis"]["OLAS_SERVICE_REGISTRY"], chain_name="gnosis"
    )
    manager._update_and_save_service_state = lambda: None
    return manager


def mech_request(multisig: str, n: int) -> None:
    """Send n Mech Marketplace v2 requests from the service multisig."""
    sender = impersonate(multisig)
    mp = MechMarketplaceContract(MARKETPLACE, chain_name="gnosis")
    for i in range(n):
        tx = mp.prepare_request_tx(
            from_address=sender,
            request_data=f"iwa-anvil-{i}".encode(),
            priority_mech=PRIORITY_MECH,
            max_delivery_rate=10**16,
            payment_type=bytes.fromhex(PAYMENT_TYPE_NATIVE),
            value=10**16,
        )
        check(tx is not None, f"mech request {i} prepared")
        if tx is None:
            return
        receipt = w3.eth.wait_for_transaction_receipt(
            w3.eth.send_transaction(
                {"from": sender, "to": tx["to"], "data": tx["data"], "value": tx["value"]}
            )
        )
        check(receipt["status"] == 1, f"mech request {i} mined")


def main() -> int:
    """Run the scenario with iwa reading time from the fork."""
    with chain_clock():
        return run()


def run() -> int:
    """Run the scenario; returns the exit code."""
    chain_id = w3.eth.chain_id
    print(f"Anvil fork: chain {chain_id}, block {w3.eth.block_number}")
    if chain_id != 100:
        sys.exit("Expected a Gnosis fork")
    rpc = ChainInterfaces().get("gnosis").chain.rpc
    if "127.0.0.1" not in rpc and "localhost" not in rpc:
        sys.exit(f"iwa is not pointed at the fork ({rpc})")

    old = StakingContract(OLD_CONTRACT, chain_name="gnosis")
    new = StakingContract(NEW_CONTRACT, chain_name="gnosis")
    print("\n[1] Version detection")
    check(old.version == "0.2.0" and not old.supports_reward_distribution, f"old is {old.version}")
    check(new.version == "0.4.0" and new.supports_reward_distribution, f"new is {new.version}")

    sid, info = pick_service(old)
    manager = build_manager(sid, info)
    multisig, owner = info["multisig_address"], info["owner_address"]
    print(f"    service {sid}, owner {owner}, multisig {multisig}")

    print("\n[2] Unstake from v0.2.0 (legacy ServiceUnstaked event)")
    check(manager.unstake(old), "manager.unstake(old) returned True")
    check(old.get_staking_state(sid) == StakingState.NOT_STAKED, "service left the old contract")

    print("\n[3] Stake in v0.4.0 (stake(uint256,uint256) + new ServiceStaked event)")
    check(manager.stake(new), "manager.stake(new) returned True")
    check(new.get_staking_state(sid) == StakingState.STAKED, "service is STAKED in Omenstrat X")
    raw = new.call("getServiceInfo", sid)
    raw = raw[0] if len(raw) == 1 else raw
    check(raw[6] == 2, f"rewardDistributionInfo == 2 (ServiceMultisig), got {raw[6]}")
    sinfo = new.get_service_info(sid)
    check(
        sinfo["required_mech_requests"] >= 1,
        f"required requests: {sinfo['required_mech_requests']}",
    )

    print("\n[4] Activity + checkpoint")
    mech_request(multisig, 2)
    warp(new.liveness_period + 120)
    new.clear_epoch_cache()
    check(
        manager.call_checkpoint(new, grace_period_seconds=0),
        "manager.call_checkpoint returned True",
    )
    reward = new.calculate_staking_reward(sid)
    expected = new.rewards_per_second * new.liveness_period
    check(reward > 0, f"reward accrued: {reward / 1e18:.4f} OLAS (≈1 epoch: {expected / 1e18:.4f})")
    check(new.get_accrued_rewards(sid) == reward, "get_accrued_rewards matches")

    print("\n[5] Claim (rewards must go to the multisig)")
    ms_before = olas.functions.balanceOf(multisig).call()
    owner_before = olas.functions.balanceOf(owner).call()
    with patch("iwa.core.db.log_transaction"), patch("iwa.core.pricing.PriceService"):
        ok, claimed = manager.claim_rewards(staking_contract=new)
    ms_gain = olas.functions.balanceOf(multisig).call() - ms_before
    owner_gain = olas.functions.balanceOf(owner).call() - owner_before
    check(ok, "claim_rewards returned True")
    check(claimed == reward, f"claimed amount from RewardClaimed event: {claimed / 1e18:.4f} OLAS")
    check(ms_gain == claimed, f"multisig received {ms_gain / 1e18:.4f} OLAS")
    check(owner_gain == 0, "owner received nothing")

    print("\n[6] Unstake from v0.4.0 (new ServiceUnstaked event)")
    warp(new.min_staking_duration + 60)
    check(manager.unstake(new), "manager.unstake(new) returned True")
    check(new.get_staking_state(sid) == StakingState.NOT_STAKED, "service left Omenstrat X")

    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
