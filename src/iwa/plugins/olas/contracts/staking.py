"""Staking contract interaction.

=============================================================================
OLAS STAKING TOKEN MECHANICS
=============================================================================

When staking a service, the TOTAL OLAS required is split 50/50:

1. minStakingDeposit: Collateral for the staking contract
   - Checked by stakingContract.minStakingDeposit()
   - Goes to the staking contract when stake() is called

2. agentBond: Operator bond for the agent instance
   - Must be deposited BEFORE staking during service creation
   - Stored in Token Utility: getAgentBond(serviceId, agentId)

Both deposits are stored in the Token Utility contract:
- mapServiceIdTokenDeposit(serviceId) -> (token, deposit)
- getAgentBond(serviceId, agentId) -> bond

Example for Hobbyist 1 (100 OLAS total):
- minStakingDeposit: 50 OLAS
- agentBond: 50 OLAS (set during service creation)
- Total: 100 OLAS

The staking contract checks that:
1. Service is in DEPLOYED state
2. Service was created with the correct token (OLAS)
3. minStakingDeposit is met
4. Agent bond was deposited during service registration
"""

import math
import time
from datetime import datetime, timezone
from enum import Enum, IntEnum
from typing import Dict, List, Optional, Tuple, Union

from loguru import logger

from iwa.core.contracts.contract import ContractInstance
from iwa.core.types import EthereumAddress
from iwa.plugins.olas.contracts.activity_checker import ActivityCheckerContract
from iwa.plugins.olas.contracts.base import OLAS_ABI_PATH

# StakingToken v0.4.0 changed the ServiceStaked/ServiceUnstaked/RewardClaimed event
# signatures, added rewardDistributionInfo to ServiceInfo and overloaded stake().
STAKING_V040_ABI_PATH = OLAS_ABI_PATH / "staking_v040.json"
REWARD_DISTRIBUTION_MIN_VERSION = (0, 4, 0)
_VERSION_ABI = [
    {
        "name": "VERSION",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "string"}],
    }
]

# Detected implementation versions, keyed by (chain_name, lowercase address).
_STAKING_VERSION_CACHE: Dict[Tuple[str, str], Optional[str]] = {}


def clear_staking_version_cache() -> None:
    """Clear the detected staking version cache (mainly for testing)."""
    _STAKING_VERSION_CACHE.clear()


def parse_version(version: Optional[str]) -> Tuple[int, ...]:
    """Parse a "major.minor.patch" string; unparseable values count as (0,)."""
    if not isinstance(version, str):
        return (0,)
    try:
        return tuple(int(part) for part in version.strip().split("."))
    except ValueError:
        return (0,)


class RewardDistributionType(IntEnum):
    """Reward receivers in StakingToken v0.4.0+ (first 8 bits of rewardDistributionInfo)."""

    PROPORTIONAL = 0  # Split between agent operators and service owner (stake(uint256) default)
    SERVICE_OWNER = 1
    SERVICE_MULTISIG = 2  # Pre-0.4.0 behaviour
    CUSTOM = 3


class StakingState(Enum):
    """Enum representing the staking state of a service."""

    NOT_STAKED = 0
    STAKED = 1
    EVICTED = 2


class StakingContract(ContractInstance):
    """Class to interact with the staking contract.

    Manages staking operations for OLAS services and tracks activity/liveness
    requirements through the associated activity checker.
    """

    name = "staking"
    abi_path = OLAS_ABI_PATH / "staking.json"

    def __init__(self, address: EthereumAddress, chain_name: str = "gnosis"):
        """Initialize StakingContract.

        Args:
            address: The staking contract address.
            chain_name: The chain name (default: gnosis).

        Note:
            minStakingDeposit is 50% of the total OLAS required.
            The other 50% is the agentBond, deposited during service creation.
            Example: Hobbyist 1 (100 OLAS) = 50 deposit + 50 bond

        """
        super().__init__(address, chain_name=chain_name)
        self.chain_name = chain_name
        self._contract_params_cache: Dict[str, int] = {}

        # Implementation version is read lazily (no RPC in __init__).
        self._version: Optional[str] = None
        self._version_checked = False

        self._activity_checker: Optional[ActivityCheckerContract] = None
        self._activity_checker_address: Optional[EthereumAddress] = None

    def _read_version(self) -> Optional[str]:
        """Call VERSION() with a minimal ABI (bypasses the ABI selection below)."""
        web3 = self.chain_interface.web3._web3
        probe = web3.eth.contract(address=str(self.address), abi=_VERSION_ABI)
        return self.chain_interface.with_retry(
            lambda: probe.functions.VERSION().call(),
            operation_name=f"call VERSION on {self.name}",
        )

    def _detect_version(self) -> Optional[str]:
        """Read the implementation VERSION once per contract; None if unavailable.

        Only successful reads are cached, so a transient RPC error is retried later.
        """
        key = (self.chain_name, str(self.address).lower())
        if key in _STAKING_VERSION_CACHE:
            return _STAKING_VERSION_CACHE[key]
        try:
            version = self._read_version()
        except Exception as e:
            logger.debug(f"[Staking] VERSION() unavailable on {self.address}: {e}")
            return None
        if not isinstance(version, str):
            return None
        _STAKING_VERSION_CACHE[key] = version
        return version

    def _resolve_version(self) -> None:
        """Detect the version and switch to the v0.4.0 ABI when it applies."""
        self._version_checked = True
        self._version = self._detect_version()
        if parse_version(self._version) >= REWARD_DISTRIBUTION_MIN_VERSION:
            self._load_abi(STAKING_V040_ABI_PATH)

    @property
    def version(self) -> Optional[str]:
        """Implementation VERSION() string, e.g. "0.4.0"; None if it could not be read."""
        if not self._version_checked:
            self._resolve_version()
        return self._version

    @property
    def contract(self):
        """Web3 contract bound to the ABI that matches the implementation version."""
        if not self._version_checked:
            self._resolve_version()
        return super().contract

    @property
    def supports_reward_distribution(self) -> bool:
        """Whether the contract is StakingToken v0.4.0+ (configurable reward receivers)."""
        if not self._version_checked:
            self._resolve_version()
        return parse_version(self._version) >= REWARD_DISTRIBUTION_MIN_VERSION

    def get_requirements(self) -> Dict[str, Union[str, int]]:
        """Get the contract requirements for token and deposits.

        Returns:
            Dict containing:
                - staking_token: address of the token required
                - min_staking_deposit: amount required to be paid during stake()
                - required_agent_bond: amount required to be set during service creation

        """
        # For Olas Trader contracts (Hobbyist, Alpha, Beta, etc.),
        # the total OLAS is split 50/50:
        # 50% as agent bond (in registry) and 50% as staking deposit (passed to stake()).
        return {
            "staking_token": self.staking_token_address,
            "min_staking_deposit": self.min_staking_deposit,
            "required_agent_bond": self.min_staking_deposit,
        }

    def calculate_accrued_staking_reward(self, service_id: int) -> int:
        """Calculate the accrued staking reward for a given service ID."""
        return self.call("calculateStakingLastReward", service_id)

    def calculate_staking_reward(self, service_id: int) -> int:
        """Calculate the current staking reward for a given service ID."""
        return self.call("calculateStakingReward", service_id)

    def get_epoch_counter(self) -> int:
        """Get the current epoch counter from the staking contract."""
        return self.call("epochCounter")

    def get_next_epoch_start(self) -> datetime:
        """Calculate the start time of the next epoch."""
        return datetime.fromtimestamp(
            self.call("getNextRewardCheckpointTimestamp"),
            tz=timezone.utc,
        )

    def get_service_ids(self) -> List[int]:
        """Get the current staked services."""
        return self.call("getServiceIds")

    def get_service_info(self, service_id: int) -> Dict:
        """Get comprehensive staking information for a service.

        Args:
            service_id: The service ID to query.

        Returns:
            Dict with staking info including nonces, rewards, and liveness status.

        Note:
            Activity nonces from the checker are: (safe_nonce, mech_requests_count).
            For liveness tracking, we use mech_requests_count (index 1).

        """
        result = self.call("getServiceInfo", service_id)
        # Handle potential nested tuple if web3 returns [(struct)]
        if (
            isinstance(result, (list, tuple))
            and len(result) == 1
            and isinstance(result[0], (list, tuple))
        ):
            result = result[0]

        try:
            # v0.4.0+ appends rewardDistributionInfo; the first six fields are unchanged.
            (
                multisig_address,
                owner_address,
                nonces_on_last_checkpoint,
                ts_start,
                accrued_reward,
                inactivity,
            ) = tuple(result)[:6]
        except (TypeError, ValueError) as e:
            # Try to log useful info if unpacking fails
            logger.error(
                f"[Staking] Unpacking failed. Result type: {type(result)}, Result: {result}"
            )
            raise e

        # Get current nonces from activity checker: (safe_nonce, mech_requests)
        current_nonces = self.activity_checker.get_multisig_nonces(multisig_address)
        current_safe_nonce, current_mech_requests = current_nonces

        # Last checkpoint nonces are also (safe_nonce, mech_requests)
        last_safe_nonce = nonces_on_last_checkpoint[0]
        last_mech_requests = nonces_on_last_checkpoint[1]

        # Mech requests this epoch (what matters for liveness)
        mech_requests_this_epoch = current_mech_requests - last_mech_requests

        required_requests = self.get_required_requests()
        epoch_end = self.get_next_epoch_start()
        remaining_seconds = (epoch_end - datetime.now(timezone.utc)).total_seconds()

        # Check liveness ratio using activity checker
        # logic: use the latest of (service_start_time, global_checkpoint_time)
        # If service started AFTER global checkpoint, use service_start_time.
        # If service was already running, use global_checkpoint_time.
        global_ts_checkpoint = self.ts_checkpoint()
        effective_ts_start = max(ts_start, global_ts_checkpoint)

        liveness_passed = self.is_liveness_ratio_passed(
            current_nonces=current_nonces,
            last_nonces=(last_safe_nonce, last_mech_requests),
            ts_start=effective_ts_start,
        )

        return {
            "multisig_address": multisig_address,
            "owner_address": owner_address,
            "current_safe_nonce": current_safe_nonce,
            "current_mech_requests": current_mech_requests,
            "last_checkpoint_safe_nonce": last_safe_nonce,
            "last_checkpoint_mech_requests": last_mech_requests,
            "mech_requests_this_epoch": mech_requests_this_epoch,
            "required_mech_requests": required_requests,
            "remaining_mech_requests": max(0, required_requests - mech_requests_this_epoch),
            "has_enough_requests": mech_requests_this_epoch >= required_requests,
            "accrued_reward_wei": accrued_reward,
            "epoch_end_utc": epoch_end,
            "remaining_epoch_seconds": remaining_seconds,
            "liveness_ratio_passed": liveness_passed,
            "ts_start": ts_start,
            "inactivity_count": inactivity,
        }

    def get_staking_state(self, service_id: int) -> StakingState:
        """Get the staking state for a given service ID."""
        return StakingState(self.call("getStakingState", service_id))

    def ts_checkpoint(self) -> int:
        """Get the timestamp of the last checkpoint.

        Cached until the estimated end of the current epoch (ts_checkpoint + liveness_period).
        """
        now = time.time()
        cache_key = "ts_checkpoint"

        # Check if we have a valid cached value
        if cache_key in self._contract_params_cache:
            ts = self._contract_params_cache[cache_key]
            # Use liveness period to determine if we should re-check
            if now < ts + self.liveness_period:
                return ts

            # If past expected epoch end, check at most once per minute
            last_checked = self._contract_params_cache.get(f"{cache_key}_last_checked", 0)
            if now - last_checked < 60:
                return ts

        # Fetch new value
        ts = self.call("tsCheckpoint")
        self._contract_params_cache[cache_key] = ts
        self._contract_params_cache[f"{cache_key}_last_checked"] = now
        return ts

    def clear_epoch_cache(self) -> None:
        """Clear cache for epoch-dependent properties."""
        self._contract_params_cache.pop("ts_checkpoint", None)
        self._contract_params_cache.pop("ts_checkpoint_last_checked", None)
        logger.debug(f"Cleared epoch cache for StakingContract {self.address}")

    def get_required_requests(self, use_liveness_period: bool = True) -> int:
        """Calculate the required requests for the current epoch.

        Includes a safety margin of 1 extra request.
        """
        requests_safety_margin = 1
        now_ts = time.time()

        # If use_liveness_period is True, we show the requirement for a standard epoch
        # instead of the potentially very long period since the last global checkpoint.
        time_diff = (
            self.liveness_period
            if use_liveness_period
            else max(self.liveness_period, now_ts - self.ts_checkpoint())
        )

        return math.ceil(
            (time_diff * self.activity_checker.liveness_ratio) / 1e18 + requests_safety_margin
        )

    @property
    def activity_checker_address_value(self) -> EthereumAddress:
        """Get the activity checker address."""
        if self._activity_checker_address is None:
            self._activity_checker_address = self.call("activityChecker")
        return self._activity_checker_address

    @property
    def activity_checker_address(self) -> EthereumAddress:
        """Backwards compatibility for activity_checker_address."""
        return self.activity_checker_address_value

    @property
    def activity_checker(self) -> ActivityCheckerContract:
        """Get the activity checker contract."""
        if self._activity_checker is None:
            self._activity_checker = ActivityCheckerContract(
                self.activity_checker_address_value, chain_name=self.chain_name
            )
        return self._activity_checker

    @property
    def available_rewards(self) -> int:
        """Get available rewards."""
        if "availableRewards" not in self._contract_params_cache:
            self._contract_params_cache["availableRewards"] = self.call("availableRewards")
        return self._contract_params_cache["availableRewards"]

    @property
    def balance(self) -> int:
        """Get contract balance."""
        if "balance" not in self._contract_params_cache:
            self._contract_params_cache["balance"] = self.call("balance")
        return self._contract_params_cache["balance"]

    @property
    def liveness_period(self) -> int:
        """Get liveness period."""
        if "livenessPeriod" not in self._contract_params_cache:
            self._contract_params_cache["livenessPeriod"] = self.call("livenessPeriod")
        return self._contract_params_cache["livenessPeriod"]

    @property
    def rewards_per_second(self) -> int:
        """Get rewards per second."""
        if "rewardsPerSecond" not in self._contract_params_cache:
            self._contract_params_cache["rewardsPerSecond"] = self.call("rewardsPerSecond")
        return self._contract_params_cache["rewardsPerSecond"]

    @property
    def max_num_services(self) -> int:
        """Get max number of services."""
        if "maxNumServices" not in self._contract_params_cache:
            self._contract_params_cache["maxNumServices"] = self.call("maxNumServices")
        return self._contract_params_cache["maxNumServices"]

    @property
    def min_staking_deposit(self) -> int:
        """Get min staking deposit."""
        if "minStakingDeposit" not in self._contract_params_cache:
            self._contract_params_cache["minStakingDeposit"] = self.call("minStakingDeposit")
        return self._contract_params_cache["minStakingDeposit"]

    @property
    def min_staking_duration_hours(self) -> float:
        """Get min staking duration in hours."""
        return self.min_staking_duration / 3600

    @property
    def staking_token_address(self) -> EthereumAddress:
        """Get staking token address."""
        if "stakingToken" not in self._contract_params_cache:
            self._contract_params_cache["stakingToken"] = self.call("stakingToken")
        return self._contract_params_cache["stakingToken"]

    def is_liveness_ratio_passed(
        self,
        current_nonces: tuple,
        last_nonces: tuple,
        ts_start: int,
    ) -> bool:
        """Check if the liveness ratio requirement is passed.

        Uses the activity checker's isRatioPass function to determine
        if the service meets liveness requirements for staking rewards.

        Args:
            current_nonces: Current (safe_nonce, mech_requests_count).
            last_nonces: Nonces at the last checkpoint (safe_nonce, mech_requests_count).
            ts_start: Timestamp when staking started or last checkpoint.

        Returns:
            True if liveness requirements are met.

        """
        # Calculate time difference since last checkpoint
        ts_diff = int(time.time()) - ts_start
        if ts_diff <= 0:
            return False

        return self.activity_checker.is_ratio_pass(
            current_nonces=current_nonces,
            last_nonces=last_nonces,
            ts_diff=ts_diff,
        )

    @property
    def min_staking_duration(self) -> int:
        """Get the minimum duration a service must be staked before it can be unstaked."""
        if "minStakingDuration" not in self._contract_params_cache:
            self._contract_params_cache["minStakingDuration"] = self.call("minStakingDuration")
        return self._contract_params_cache["minStakingDuration"]

    def prepare_stake_tx(
        self,
        from_address: EthereumAddress,
        service_id: int,
    ) -> Optional[Dict]:
        """Prepare a stake transaction.

        On v0.4.0+ contracts, stake(uint256) sends rewards to the agent operators and the
        service owner. iwa always stakes with rewards paid to the service multisig, as on
        older contracts, so claim and drain keep working the same way.
        """
        if self.version is None:
            # Detection may have failed on a transient RPC error; never guess silently.
            self._resolve_version()
            if not self.supports_reward_distribution:
                logger.warning(
                    f"[Staking] Could not read VERSION() of {self.address}; using stake(uint256)"
                )
        method_kwargs: Dict[str, int] = {"serviceId": service_id}
        if self.supports_reward_distribution:
            method_kwargs["rewardDistributionInfo"] = int(RewardDistributionType.SERVICE_MULTISIG)
        tx = self.prepare_transaction(
            method_name="stake",
            method_kwargs=method_kwargs,
            tx_params={"from": from_address},
        )
        return tx

    def prepare_unstake_tx(
        self,
        from_address: EthereumAddress,
        service_id: int,
    ) -> Optional[Dict]:
        """Prepare an unstake transaction."""
        tx = self.prepare_transaction(
            method_name="unstake",
            method_kwargs={
                "serviceId": service_id,
            },
            tx_params={"from": from_address},
        )
        return tx

    def prepare_claim_tx(
        self,
        from_address: EthereumAddress,
        service_id: int,
    ) -> Optional[Dict]:
        """Prepare a claim transaction to claim staking rewards.

        Args:
            from_address: The address sending the transaction (service owner).
            service_id: The service ID to claim rewards for.

        Returns:
            Transaction dict ready to be signed and sent.

        """
        tx = self.prepare_transaction(
            method_name="claim",
            method_kwargs={
                "serviceId": service_id,
            },
            tx_params={"from": from_address},
        )
        return tx

    def get_accrued_rewards(self, service_id: int) -> int:
        """Get accrued rewards for a service.

        Args:
            service_id: The service ID to query.

        Returns:
            Accrued rewards in wei (from mapServiceInfo[3]).

        """
        service_info = self.call("mapServiceInfo", service_id)
        # The public getter skips the nonces array: (multisig, owner, tsStart, reward,
        # inactivity[, rewardDistributionInfo]), so reward is at index 3.
        return service_info[3] if len(service_info) > 3 else 0

    def is_checkpoint_needed(self, grace_period_seconds: int = 600) -> bool:
        """Check if the checkpoint needs to be called.

        The checkpoint should be called when:
        1. The current epoch has ended (current time > epoch_end)
        2. A grace period has passed (to allow someone else to call it first)

        Args:
            grace_period_seconds: Seconds to wait after epoch ends before calling.
                                  Defaults to 600 (10 minutes).

        Returns:
            True if checkpoint should be called, False otherwise.

        """
        epoch_end = self.get_next_epoch_start()
        now = datetime.now(timezone.utc)

        # If the epoch has not finished, no need to call
        if now < epoch_end:
            return False

        # If less than grace_period has passed since epoch ended, wait
        if (now - epoch_end).total_seconds() < grace_period_seconds:
            return False

        return True

    def prepare_checkpoint_tx(self, from_address: str) -> Optional[Dict]:
        """Prepare a checkpoint transaction.

        The checkpoint closes the current epoch and starts a new one.
        Anyone can call this once the epoch has ended.

        Args:
            from_address: The address sending the transaction.

        Returns:
            Transaction dict ready to be signed and sent.

        """
        tx = self.prepare_transaction(
            method_name="checkpoint",
            method_kwargs={},
            tx_params={"from": from_address},
        )
        return tx

    def _fetch_events_chunked(
        self,
        event_type: str,
        from_block: int,
        to_block: int,
        chunk_size: int = 500,
    ) -> List:
        """Fetch events in chunks to handle RPC block range limits.

        Uses eth_getLogs (universally supported) instead of eth_newFilter
        which many RPCs don't support or expire quickly.

        All RPC calls go through chain_interface.with_retry() so that
        failures trigger automatic RPC rotation.

        Args:
            event_type: Name of the event (Checkpoint, ServiceInactivityWarning, etc.)
            from_block: Starting block number.
            to_block: Ending block number.
            chunk_size: Max blocks per request (default 500).

        Returns:
            List of event log entries.

        """
        # Verify event exists in ABI (use contract property for fresh provider)
        if getattr(self.contract.events, event_type, None) is None:
            logger.debug(f"Event {event_type} not found in contract ABI")
            return []

        all_logs: List = []
        current_from = from_block

        while current_from <= to_block:
            current_to = min(current_from + chunk_size - 1, to_block)

            try:

                def do_get_logs(fr=current_from, to=current_to):
                    # Re-evaluate self.contract each retry for fresh provider
                    evt = getattr(self.contract.events, event_type)
                    return list(evt.get_logs(from_block=fr, to_block=to))

                logs = self.chain_interface.with_retry(
                    do_get_logs,
                    operation_name=f"get_logs {event_type} [{current_from}-{current_to}]",
                )
                all_logs.extend(logs)
            except Exception as e:
                error_msg = str(e).lower()
                # If range too large, try smaller chunks
                if any(
                    signal in error_msg
                    for signal in ("range", "limit", "10000", "too large", "413")
                ):
                    if chunk_size > 100:
                        logger.debug(
                            "Block range too large, retrying with smaller chunks"
                        )
                        smaller_logs = self._fetch_events_chunked(
                            event_type, current_from, current_to, chunk_size // 2
                        )
                        all_logs.extend(smaller_logs)
                    else:
                        logger.warning(
                            f"Cannot fetch {event_type} events for blocks "
                            f"{current_from}-{current_to}: {e}"
                        )
                else:
                    logger.warning(f"Error fetching {event_type} events: {e}")

            current_from = current_to + 1

        return all_logs

    def get_checkpoint_events(
        self, from_block: int, to_block: Optional[int] = None
    ) -> Dict:
        """Get checkpoint-related events from a block range.

        Retrieves Checkpoint, ServiceInactivityWarning, and ServicesEvicted events
        to determine which services received rewards and which got warnings.

        Uses chunked fetching to handle RPCs that limit block ranges.

        Args:
            from_block: Starting block number.
            to_block: Ending block number (defaults to latest).

        Returns:
            Dict with:
                - epoch: int, the new epoch number
                - rewarded_services: Dict[int, int] mapping service_id -> reward (wei)
                - inactivity_warnings: List[int] of service IDs with warnings
                - evicted_services: List[int] of evicted service IDs
                - checkpoint_block: int, block where checkpoint occurred

        """
        if to_block is None:
            to_block = self.chain_interface.web3.eth.block_number

        result: Dict = {
            "epoch": None,
            "rewarded_services": {},
            "inactivity_warnings": [],
            "evicted_services": [],
            "checkpoint_block": None,
        }

        try:
            # Get Checkpoint events
            checkpoint_logs = self._fetch_events_chunked(
                "Checkpoint", from_block, to_block
            )

            if checkpoint_logs:
                # Take the most recent checkpoint
                latest = checkpoint_logs[-1]
                result["epoch"] = latest.args.get("epoch")
                result["checkpoint_block"] = latest.blockNumber

                # Parse serviceIds and rewards arrays
                service_ids = latest.args.get("serviceIds", [])
                rewards = latest.args.get("rewards", [])

                for sid, reward in zip(service_ids, rewards, strict=True):
                    result["rewarded_services"][sid] = reward

            # Get ServiceInactivityWarning events
            warning_logs = self._fetch_events_chunked(
                "ServiceInactivityWarning", from_block, to_block
            )
            for log in warning_logs:
                service_id = log.args.get("serviceId")
                if service_id is not None:
                    result["inactivity_warnings"].append(service_id)

            # Get ServicesEvicted events
            evicted_logs = self._fetch_events_chunked(
                "ServicesEvicted", from_block, to_block
            )
            for log in evicted_logs:
                evicted_ids = log.args.get("serviceIds", [])
                result["evicted_services"].extend(evicted_ids)

        except Exception as e:
            logger.error(f"Error fetching checkpoint events: {e}")

        return result
