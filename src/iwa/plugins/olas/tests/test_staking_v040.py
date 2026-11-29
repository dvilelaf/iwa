"""Tests for StakingToken v0.4.0 support (reward distribution, new events)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from eth_abi import encode
from web3 import Web3
from web3.datastructures import AttributeDict

from iwa.core.types import EthereumAddress
from iwa.plugins.olas.constants import (
    OLAS_TRADER_STAKING_CONTRACTS,
    STAKING_CONTRACTS,
    AgentType,
    ContractStatus,
)
from iwa.plugins.olas.contracts.staking import (
    STAKING_V040_ABI_PATH,
    RewardDistributionType,
    StakingContract,
    clear_staking_version_cache,
    parse_version,
)

ADDR_V040 = "0xd467492f65fca11786982b9743ed4e1f79ce81a1"  # Omenstrat X (Gnosis)
ADDR_V020 = "0x1e215da0541b4a77a66e21f17413a877b84ab129"  # Omenstrat I (Gnosis)
ADDR_MULTISIG = "0x2222222222222222222222222222222222222222"
ADDR_OWNER = "0x3333333333333333333333333333333333333333"


@pytest.fixture(autouse=True)
def _clear_version_cache():
    clear_staking_version_cache()
    yield
    clear_staking_version_cache()


def _make_contract(address: str, version):
    """Build a StakingContract whose VERSION() read returns `version` (or raises it)."""

    def fake_read(self):
        if isinstance(version, Exception):
            raise version
        return version

    with (
        patch("iwa.plugins.olas.contracts.staking.ActivityCheckerContract"),
        patch("iwa.core.contracts.contract.ChainInterfaces"),
        patch.object(StakingContract, "_read_version", fake_read),
    ):
        contract = StakingContract(address, "gnosis")
        _ = contract.version  # resolve while the fake is active
        return contract


def _abi_has(abi, kind, name, n_inputs):
    return any(
        e.get("type") == kind and e.get("name") == name and len(e.get("inputs", [])) == n_inputs
        for e in abi
    )


class TestParseVersion:
    def test_parses_semver(self):
        assert parse_version("0.4.0") == (0, 4, 0)
        assert parse_version("1.10.2") == (1, 10, 2)

    def test_garbage_is_lowest(self):
        assert parse_version(None) == (0,)
        assert parse_version("v0.4") == (0,)
        assert parse_version(MagicMock()) == (0,)


class TestVersionDetection:
    def test_init_makes_no_rpc_call(self):
        with (
            patch("iwa.plugins.olas.contracts.staking.ActivityCheckerContract"),
            patch("iwa.core.contracts.contract.ChainInterfaces"),
            patch.object(StakingContract, "_read_version") as read,
        ):
            StakingContract(ADDR_V040, "gnosis")
            read.assert_not_called()

    def test_v040_loads_new_abi(self):
        c = _make_contract(ADDR_V040, "0.4.0")
        assert c.version == "0.4.0"
        assert c.supports_reward_distribution
        assert _abi_has(c.abi, "function", "stake", 2)
        assert _abi_has(c.abi, "event", "ServiceStaked", 6)
        assert _abi_has(c.abi, "event", "RewardClaimed", 7)

    def test_newer_versions_also_use_new_abi(self):
        assert _make_contract(ADDR_V040, "0.5.1").supports_reward_distribution

    def test_v020_keeps_legacy_abi(self):
        c = _make_contract(ADDR_V020, "0.2.0")
        assert not c.supports_reward_distribution
        assert not _abi_has(c.abi, "function", "stake", 2)
        assert _abi_has(c.abi, "event", "ServiceStaked", 5)

    def test_failure_is_not_cached(self):
        c = _make_contract(ADDR_V040, RuntimeError("rpc down"))
        assert c.version is None
        assert not c.supports_reward_distribution
        # A later instance must retry instead of trusting the failure
        c2 = _make_contract(ADDR_V040, "0.4.0")
        assert c2.supports_reward_distribution

    def test_version_is_cached_per_contract(self):
        _make_contract(ADDR_V040, "0.4.0")
        c = _make_contract(ADDR_V040, RuntimeError("must not be called"))
        assert c.version == "0.4.0"


class TestPrepareStake:
    def test_v040_stakes_with_rewards_to_multisig(self):
        c = _make_contract(ADDR_V040, "0.4.0")
        c.prepare_transaction = MagicMock(return_value={"data": "0x"})
        c.prepare_stake_tx(ADDR_OWNER, 42)
        kwargs = c.prepare_transaction.call_args.kwargs
        assert kwargs["method_name"] == "stake"
        assert list(kwargs["method_kwargs"].values()) == [42, 2]
        assert RewardDistributionType.SERVICE_MULTISIG == 2

    def test_v020_stakes_with_single_argument(self):
        c = _make_contract(ADDR_V020, "0.2.0")
        c.prepare_transaction = MagicMock(return_value={"data": "0x"})
        c.prepare_stake_tx(ADDR_OWNER, 42)
        assert list(c.prepare_transaction.call_args.kwargs["method_kwargs"].values()) == [42]

    def test_retries_detection_before_staking(self):
        c = _make_contract(ADDR_V040, RuntimeError("rpc down"))
        c._read_version = MagicMock(return_value="0.4.0")
        c.prepare_transaction = MagicMock(return_value={"data": "0x"})
        c.prepare_stake_tx(ADDR_OWNER, 42)
        assert list(c.prepare_transaction.call_args.kwargs["method_kwargs"].values()) == [42, 2]
        assert _abi_has(c.abi, "function", "stake", 2)

    def test_stake_overload_encodes_two_arguments(self):
        """web3 must resolve stake(uint256,uint256) from two positional args."""
        abi = json.loads(STAKING_V040_ABI_PATH.read_text())
        w3 = Web3()
        contract = w3.eth.contract(address=str(EthereumAddress(ADDR_V040)), abi=abi)
        data = contract.functions.stake(42, 2)._encode_transaction_data()
        selector = Web3.keccak(text="stake(uint256,uint256)")[:4].hex()
        assert data.removeprefix("0x").startswith(selector.removeprefix("0x"))


class TestServiceInfo:
    def test_get_service_info_accepts_seven_fields(self):
        c = _make_contract(ADDR_V040, "0.4.0")
        result = (ADDR_MULTISIG, ADDR_OWNER, [10, 3], 1000, 777, 1, 2)
        c.call = MagicMock(return_value=result)
        c._activity_checker = MagicMock()
        c._activity_checker.get_multisig_nonces.return_value = (12, 5)
        c.get_required_requests = MagicMock(return_value=2)
        c.get_next_epoch_start = MagicMock()
        c.get_next_epoch_start.return_value.__sub__ = MagicMock(
            return_value=MagicMock(total_seconds=lambda: 10)
        )
        c.ts_checkpoint = MagicMock(return_value=0)
        c.is_liveness_ratio_passed = MagicMock(return_value=True)
        with patch.object(
            type(c), "activity_checker", new=property(lambda self: self._activity_checker)
        ):
            info = c.get_service_info(1)
        assert info["accrued_reward_wei"] == 777
        assert info["mech_requests_this_epoch"] == 2
        assert info["inactivity_count"] == 1

    def test_get_accrued_rewards_v040_getter(self):
        c = _make_contract(ADDR_V040, "0.4.0")
        c.call = MagicMock(return_value=(ADDR_MULTISIG, ADDR_OWNER, 1000, 555, 0, 2))
        assert c.get_accrued_rewards(1) == 555


def _encode_log(abi, event_name, indexed, data_types, data_values, address):
    event = next(e for e in abi if e.get("type") == "event" and e["name"] == event_name)
    sig = f"{event_name}({','.join(i['type'] for i in event['inputs'])})"
    topics = [Web3.keccak(text=sig)] + [bytes.fromhex(encode([t], [v]).hex()) for t, v in indexed]
    return AttributeDict(
        {
            "address": str(EthereumAddress(address)),
            "topics": topics,
            "data": encode(data_types, data_values),
            "logIndex": 0,
            "transactionIndex": 0,
            "transactionHash": b"\x00" * 32,
            "blockHash": b"\x00" * 32,
            "blockNumber": 1,
        }
    )


class TestEventDecoding:
    def _contract_with_offline_web3(self, version, address):
        c = _make_contract(address, version)
        offline = Web3().eth.contract(address=str(EthereumAddress(address)), abi=c.abi)
        return c, offline

    def test_v040_events_are_extracted(self):
        c, offline = self._contract_with_offline_web3("0.4.0", ADDR_V040)
        staked = _encode_log(
            c.abi,
            "ServiceStaked",
            [("uint256", 42), ("address", ADDR_OWNER), ("address", ADDR_MULTISIG)],
            ["uint256", "uint256[]", "uint256"],
            [7, [1, 2], 2],
            ADDR_V040,
        )
        claimed = _encode_log(
            c.abi,
            "RewardClaimed",
            [("uint256", 42), ("address", ADDR_OWNER), ("address", ADDR_MULTISIG)],
            ["uint256", "uint256[]", "address[]", "uint256[]"],
            [7, [1, 2], [ADDR_MULTISIG], [123]],
            ADDR_V040,
        )
        with patch.object(type(c), "contract", new=property(lambda self: offline)):
            events = c.extract_events({"logs": [staked, claimed]})
        by_name = {e["name"]: e["args"] for e in events}
        assert by_name["ServiceStaked"]["rewardDistributionInfo"] == 2
        assert by_name["RewardClaimed"]["rewardAmounts"] == [123]

    def test_legacy_abi_misses_v040_events(self):
        """Documents why the v0.4.0 ABI is needed: the old one cannot see the new events."""
        new, _ = self._contract_with_offline_web3("0.4.0", ADDR_V040)
        clear_staking_version_cache()
        old, offline_old = self._contract_with_offline_web3("0.2.0", ADDR_V040)
        staked = _encode_log(
            new.abi,
            "ServiceStaked",
            [("uint256", 42), ("address", ADDR_OWNER), ("address", ADDR_MULTISIG)],
            ["uint256", "uint256[]", "uint256"],
            [7, [1, 2], 2],
            ADDR_V040,
        )
        with patch.object(type(old), "contract", new=property(lambda self: offline_old)):
            events = old.extract_events({"logs": [staked]})
        assert "ServiceStaked" not in [e["name"] for e in events]


class TestClaimAmountFromV040Event:
    def test_sums_reward_amounts(self):
        from iwa.plugins.olas.contracts.staking import StakingState
        from iwa.plugins.olas.service_manager.drain import DrainManagerMixin

        mixin = DrainManagerMixin()
        mixin.service = MagicMock(
            service_id=1,
            staking_contract_address=ADDR_V040,
            multisig_address=ADDR_MULTISIG,
            service_owner_address=ADDR_OWNER,
            service_name="t",
            key="gnosis:1",
        )
        mixin.chain_name = "gnosis"
        mixin.wallet = MagicMock()
        mixin.wallet.sign_and_send_transaction.return_value = (
            True,
            {"transactionHash": MagicMock(hex=lambda: "0xabc")},
        )

        staking = MagicMock()
        staking.get_staking_state.return_value = StakingState.STAKED
        staking.calculate_staking_reward.return_value = 999
        staking.prepare_claim_tx.return_value = {"to": ADDR_V040, "data": b""}
        staking.extract_events.return_value = [
            {"name": "RewardClaimed", "args": {"receivers": ["a", "b"], "rewardAmounts": [60, 40]}}
        ]
        with (
            patch("iwa.plugins.olas.service_manager.drain.response_cache"),
            patch("iwa.core.db.log_transaction"),
            patch("iwa.core.pricing.PriceService"),
        ):
            ok, amount = mixin.claim_rewards(staking_contract=staking)
        assert ok and amount == 100


class TestCatalog:
    def test_2026_nominees_present(self):
        by_addr = {str(c.address).lower(): c for c in STAKING_CONTRACTS}
        omen_x = by_addr[ADDR_V040]
        assert omen_x.agent_id == AgentType.TRADER
        assert omen_x.bond_olas == 10000
        assert omen_x.required_requests == 1
        assert by_addr["0xc6860d6127fa605403f1567513d9c6ebfb8a278a"].agent_id == AgentType.CONNECT
        assert by_addr["0xad7f7de6909f1de49c14f4003d37485a02012159"].agent_id == AgentType.BASIUS

    def test_new_trader_contracts_reach_triton_shim(self):
        gnosis = OLAS_TRADER_STAKING_CONTRACTS["gnosis"]
        assert "Omenstrat X (10k OLAS)" in gnosis
        assert "Omenstrat I (5k OLAS)" in gnosis

    def test_known_depleted_contracts_are_marked(self):
        by_name = {c.name: c for c in STAKING_CONTRACTS}
        assert by_name["Expert 7 MM v2 (10k OLAS)"].status == ContractStatus.DEPLETED
