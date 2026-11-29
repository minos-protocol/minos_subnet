"""Minos Validator - scores miner VCF results with hap.py via platform rounds."""

import sys
import os
import gzip
import math
import shutil
import traceback
from copy import deepcopy
from collections import defaultdict
from pathlib import Path

# Add parent directory to path so we can import base and utils
sys.path.insert(0, str(Path(__file__).parent.parent))

import time
import bittensor as bt
import argparse
import numpy as np
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from dotenv import load_dotenv

from neurons import __SPEC_VERSION__, safe_chrom

# Bittensor SDK compatibility — importing utils.bt_compat restores the
# lowercase bt.subtensor/wallet/config aliases and supplies the wrappers used below.
from utils import bt_compat, im2_weights, reward_normalization

from base import GENOMICS_CONFIG, VALIDATOR_CONFIG, is_docker_available, require_docker, BASE_DIR
from utils import (
    HappyScorer,
    ScoreTracker,
    AdvancedScorer,
)
from utils.weight_tracking import (
    parse_submitted_at,
    parse_deadline,
    CANONICAL_MIN_VALIDATOR_COUNT,
    CANONICAL_MIN_VALIDATOR_STAKE,
)
from utils.scoring import (
    parse_happy_vcf,
    difficulty_class_counts,
)
from utils.file_utils import compute_sha256
from utils.file_utils import download_file_with_fallback
from utils.path_utils import safe_round_dir_name
from utils.platform_client import ValidatorPlatformClient, PlatformConfig, PlatformClientError
from utils.subset_scoring import (
    DEFAULT_CUTOFF_LEAD_SECONDS,
    scoring_window_closed,
    seconds_until_deadline,
    should_stop_secondary_scoring,
)
from utils import scoring_version as scoring_version_util
from templates import DEPRECATED_TEMPLATES, load_template
from templates._common import begin_round, reap_live_containers
from templates.tool_params import validate_round_id

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)
load_dotenv()

# Neurons with validator_permit are excluded from the miner weight list
# (only miners — those without permit — receive weight/emissions)

# The SHAPE of a score payload, not the formula that filled it — that is the
# `scorer` field. v2 adds no fields, so this is unchanged from what every
# deployed validator already writes.
SCORE_SCHEMA_VERSION = "0.1.1"

# The label v1 scores carry. Bound once so a comparison cannot drift from what
# scorer_name() actually writes.
_V1_SCORER = scoring_version_util.scorer_name(scoring_version_util.V1)

# Round timing constants
MAX_WAIT_SECONDS = 14400
MIN_WAIT_SECONDS = 60
BITTENSOR_BLOCK_TIME_SECONDS = 12
MAX_SLEEP_SECONDS = 120
SCORE_GRACE_SECONDS = int(os.getenv("SCORE_GRACE_SECONDS", "60"))

# Per-job ceiling on variant calling while scoring. Separate from
# GENOMICS_CONFIG["variant_calling_timeout"], which neurons/miner.py also reads:
# how long a miner waits for its own calls is a different decision on different
# hardware.
#
# Sized above the slowest config observed to place in a round, measured per
# validator rather than averaged, since this fires per validator. It bounds a
# pathological config; the median job is a small fraction of it.
VALIDATOR_VARIANT_CALLING_TIMEOUT_SECONDS = int(
    os.getenv("VALIDATOR_VARIANT_CALLING_TIMEOUT_SECONDS", "900")
)
SCORE_CUTOFF_LEAD_SECONDS = int(
    os.getenv("SCORE_CUTOFF_LEAD_SECONDS", str(DEFAULT_CUTOFF_LEAD_SECONDS))
)
SCORE_FINALIZATION_DELAY_SECONDS = int(os.getenv("SCORE_FINALIZATION_DELAY_SECONDS", "5"))




OWNER_SYNC_TIMEOUT_SECONDS = float(os.getenv("MINOS_OWNER_SYNC_TIMEOUT", "30"))


def _reward_normalization_enabled(network_cfg) -> bool:
    """Whether the platform is asking for the reward set to be normalised.

    Returns False for any policy it cannot read: enabling this removes hotkeys
    from the reward set, so an unresolved policy leaves the ranking unchanged.

    Module level deliberately: it needs no instance state, so it resolves the
    same way regardless of how complete the calling object is.
    """
    if not isinstance(network_cfg, dict):
        return False
    return network_cfg.get("reward_normalization") is True


def _valid_round_score(value, *, label: str, allow_zero: bool = False) -> Optional[float]:
    """Return the score as a float, or None if it is out of range.

    Valid range is (0, 1], or [0, 1] with ``allow_zero`` — set only where a
    zero was produced deliberately; elsewhere zero means a broken metric.
    """
    try:
        score = float(value)
    except (TypeError, ValueError):
        bt.logging.warning(f"Skipping {label}: invalid combined_final={value!r}")
        return None

    floor_ok = score >= 0.0 if allow_zero else score > 0.0
    if not math.isfinite(score) or not floor_ok or score > 1.0:
        bt.logging.warning(f"Skipping {label}: out-of-range combined_final={score!r}")
        return None

    return score


def _is_zero_input_advanced_fingerprint(metrics: dict, combined_final: float) -> bool:
    """True when a submission looks like the zero-input v1 fingerprint.

    Keyed off the score value, which is brittle under reweighting — but it
    decides which miners get scored at all. Deriving it from the metrics instead
    drops a miner whose callset matched no synthetic target, where v1 scores
    ~0.22 and credits participation.
    """
    return (
        (metrics.get("f1_snp") or 0.0) == 0.0
        and (metrics.get("f1_indel") or 0.0) == 0.0
        and 0.24999 <= combined_final <= 0.25001
    )


def auto_scoring_config():
    """Size concurrent scoring jobs from host CPU/RAM.

    Reserves 4 cores + 16 GB for OS/Docker/hap.py overhead, then picks per-job
    threads (clamped 2-8) and concurrency = min(cpu-bound, ram-bound, 8).
    Memory per job is pinned at 16 GB (DeepVariant minimum).

    Env overrides: MINOS_VALIDATOR_CONCURRENCY, SCORING_THREADS, SCORING_MEMORY_GB.
    """
    cores = os.cpu_count() or 2
    try:
        ram_gb = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) // (1024**3)
    except (ValueError, AttributeError, OSError):
        ram_gb = 16

    usable_cores = max(2, cores - 4)
    usable_ram = max(16, ram_gb - 16)

    auto_threads = min(8, max(2, usable_cores // 4))
    auto_mem_gb = 16

    threads_per_job = int(os.getenv("SCORING_THREADS") or auto_threads)
    mem_per_job_gb = int(os.getenv("SCORING_MEMORY_GB") or auto_mem_gb)

    n_by_cpu = max(1, usable_cores // threads_per_job)
    n_by_mem = max(1, usable_ram // mem_per_job_gb)
    auto_n = min(n_by_cpu, n_by_mem, 8)

    concurrency = max(1, int(os.getenv("MINOS_VALIDATOR_CONCURRENCY") or auto_n))

    return {
        "concurrency": concurrency,
        "threads_per_job": threads_per_job,
        "mem_per_job_gb": mem_per_job_gb,
        "host_cores": cores,
        "host_ram_gb": int(ram_gb),
    }


class Validator:
    """Minos validator for genomics variant calling tasks."""

    async def _declared_scoring_version(self, round_id: str) -> Optional[str]:
        """The version to declare when asking for round data, or None.

        Best effort by design. The declaration is informational -- it lets the
        platform see which scale this validator would score on -- so a failure
        to resolve it must never stop the round being fetched. Returning None
        declares nothing, which is exactly what an older validator sends.
        """
        try:
            return await self._scoring_version(round_id)
        except Exception as exc:  # noqa: BLE001 - declaring must not block scoring
            bt.logging.warning(
                f"Round {round_id}: could not resolve a scoring version to "
                f"declare ({exc}); requesting round data without one"
            )
            return None

    async def _chain_snapshot(self, need_owners: bool = True) -> Dict[str, Any]:
        """One consistent view of the chain: hotkeys, permits, coldkeys.

        Everything the weight vector is built from has to describe the SAME
        block. Refreshing partway through leaves UIDs from one view and
        ownership from another, and a UID that changed hands in between is then
        paid to the wrong hotkey.

        Synced here rather than reused from the main loop, which syncs at the
        END of an iteration: by weight time that snapshot can be a full round
        old and miss a registration that changed who owns what. The sync is
        blocking, so it runs in a thread under a timeout; a slow chain must not
        hold up weights.

        ``owners`` is empty when the sync failed. The caller must then rank
        every hotkey rather than deduplicate on ownership it could not refresh
        -- dropping a miner on stale ownership is the one outcome that cannot
        be undone.
        """
        synced = False
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    bt_compat.sync_metagraph, self.metagraph, self.subtensor
                ),
                timeout=OWNER_SYNC_TIMEOUT_SECONDS,
            )
            synced = True
        except asyncio.TimeoutError:
            bt.logging.warning(
                f"Metagraph sync exceeded {OWNER_SYNC_TIMEOUT_SECONDS}s before "
                f"setting weights; using the last synced view for UIDs and "
                f"skipping coldkey deduplication"
            )
        except Exception as exc:  # noqa: BLE001
            bt.logging.warning(
                f"Could not sync the metagraph before setting weights ({exc}); "
                f"using the last synced view for UIDs and skipping coldkey "
                f"deduplication"
            )

        # UIDs and permits come from this validator's own metagraph -- freshly
        # synced when that worked, last good otherwise.
        #
        # An ordering constraint, not a choice of source. The weight vector is a list
        # INDEXED BY UID, submitted against this metagraph; if the ordering came
        # from any other view of the chain, including a correct one cached a few
        # blocks earlier, the weights land in the wrong slots. It has to be the
        # same view the weights are submitted against.
        # `or []` calls bool() on these, and validator_permit is a numpy array
        # — ambiguous truth value, raises for any length but 1.
        _hotkeys = getattr(self.metagraph, "hotkeys", None)
        hotkeys = list(_hotkeys) if _hotkeys is not None else []
        _permits = getattr(self.metagraph, "validator_permit", None)
        permits = list(_permits) if _permits is not None else []
        # The subnet owner's hotkey, from the same sync as the UID list, so a
        # burn recipient is resolved against the same view as everything else.
        _owner_hotkey = getattr(self.metagraph, "owner_hotkey", None)
        owner_hotkey = _owner_hotkey if isinstance(_owner_hotkey, str) and _owner_hotkey else None

        # need_owners=False skips the platform fallback below: ownership is
        # only read when reward normalization is on, and the fallback is a
        # round-trip to an endpoint that does not exist on every deployment.
        owners = reward_normalization.owners_from_metagraph(self.metagraph)
        if not owners and need_owners:
            # Ownership carries no such constraint: it is not an index into
            # anything, and a hotkey belongs to the coldkey that registered it
            # and stays there. The platform's cached map is therefore a fine
            # source -- and a more available one. The cost of using it is at
            # most a brand-new hotkey being absent, and an absent owner keeps
            # its slot. Skipping deduplication instead would pay one operator's
            # hotkeys several times for one round, which this exists to prevent.
            try:
                payload = await self.platform_client.get_owner_map()
                owners = {
                    str(hk): str(ck)
                    for hk, ck in (payload.get("owners") or {}).items()
                    if hk and ck
                }
                if owners:
                    bt.logging.warning(
                        f"Using the platform's cached ownership map "
                        f"({len(owners)} hotkeys, block {payload.get('block')}): "
                        f"this validator could not read coldkeys from its own "
                        f"metagraph. UIDs and permits are still its own."
                    )
            except Exception as exc:  # noqa: BLE001
                bt.logging.error(
                    f"No ownership available from the chain or the platform "
                    f"({exc}); ranking every hotkey this round"
                )

        return {"hotkeys": hotkeys, "permits": permits, "owners": owners,
                "synced": synced, "owner_hotkey": owner_hotkey}

    def _adopt_round_pin(self, round_id: str, pinned: Optional[str]) -> None:
        """Record the version the platform pinned on this round.

        Declaring on the first fetch means _scoring_version may already have
        resolved from the network config and cached that answer. If the pin
        disagrees, the cache is stale: drop it so the pin wins and every
        validator scoring this round resolves the same version.
        """
        self._round_pinned_version = (round_id, pinned)
        if not pinned:
            return
        normalised = scoring_version_util.normalise(pinned)
        cached = getattr(self, "_scoring_version_cache", None)
        if normalised and cached is not None and cached[0] == round_id and cached[1] != normalised:
            bt.logging.warning(
                f"Round {round_id}: resolved {cached[1]} before the round pin was "
                f"known; the pin says {normalised}. Using the pin."
            )
            self._scoring_version_cache = None

    async def _scoring_version(self, round_id: Optional[str] = None) -> str:
        """The formula to score with, resolved once per round.

        Cached per round deliberately: resolving per miner would let a platform
        change land mid-round and score some miners on one scale and the rest on
        another — the exact mixture this mechanism exists to prevent, produced
        inside a single round rather than across the fleet.

        ``round_id`` is what makes the cache expire. Keying on an attribute the
        validator never sets would freeze the version for the life of the
        process, so a platform flip would not reach a running validator until it
        was restarted — which is most of the point of putting the switch on the
        platform.
        """
        cached = getattr(self, "_scoring_version_cache", None)
        if cached is not None and cached[0] == round_id:
            return cached[1]

        # A version PINNED ON THE ROUND wins outright. Resolving from the live
        # network config makes each validator ask at a different moment, so a
        # platform flip lands between two validators and one round ends up
        # holding both scales -- the fleet-level version of the mixture the
        # per-round cache below prevents within a single validator. A version
        # recorded on the round is the same fact for everyone who scores it,
        # whenever they ask.
        pinned = getattr(self, "_round_pinned_version", None)
        if pinned is not None and pinned[0] == round_id and pinned[1]:
            normalised = scoring_version_util.normalise(pinned[1])
            if normalised:
                self._scoring_version_cache = (round_id, normalised)
                return normalised
            bt.logging.warning(
                f"Round {round_id}: ignoring unrecognised pinned scoring version "
                f"{pinned[1]!r}; resolving from the network config instead"
            )

        # Fetched HERE, not read from a cache. The cached config is refreshed
        # during finalization, which is after this round is scored, so on a
        # validator's first round there is nothing cached yet to read.
        network_config = None
        try:
            network_config = await self.platform_client.get_network_config()
            if isinstance(network_config, dict):
                self._last_network_config = network_config
        except Exception as e:  # noqa: BLE001 - resolve() handles None
            bt.logging.warning(f"Could not read the scoring version ({e}); using the last known")
            network_config = getattr(self, "_last_network_config", None)

        version = scoring_version_util.resolve(network_config, logger=bt.logging)
        self._scoring_version_cache = (round_id, version)
        return version

    def _submit_grace_seconds(self) -> int:
        """How long after scoring_end_time a score is still accepted.

        The platform's advertised value, which is what /submit-score applies;
        the local constant is only the fallback. Holding the local value against
        a platform configured for longer would discard work whose result would
        still have been stored.
        """
        cfg = getattr(self, "_last_network_config", None)
        if not isinstance(cfg, dict) or "score_grace_seconds" not in cfg:
            return SCORE_GRACE_SECONDS
        try:
            published = int(cfg["score_grace_seconds"])
        except (TypeError, ValueError, OverflowError):
            bt.logging.warning(
                "Invalid score_grace_seconds in network config; using local default"
            )
            return SCORE_GRACE_SECONDS
        return SCORE_GRACE_SECONDS if published < 0 else published

    def __init__(self, config=None):
        self.config = config or self.get_config()

        bt.logging.info(f"Setting up validator with spec version: {__SPEC_VERSION__}")
        bt.logging.set_trace(self.config.logging.trace)
        bt.logging.set_debug(self.config.logging.debug)

        try:
            require_docker()
        except RuntimeError as e:
            bt.logging.error(str(e))
            sys.exit(1)

        bt.logging.info(f"Loading wallet: {self.config.wallet.name}/{self.config.wallet.hotkey}")
        self.wallet = bt_compat.make_wallet(config=self.config)
        bt.logging.info(f"Wallet loaded: {self.wallet.hotkey.ss58_address}")

        bt.logging.info(f"Connecting to network: {self.config.subtensor.network}")
        self.subtensor = bt_compat.make_subtensor(config=self.config)
        bt.logging.info(f"Connected to {self.config.subtensor.network}")

        bt.logging.info(f"Loading metagraph for netuid: {self.config.netuid}")
        self.metagraph = bt_compat.get_metagraph(self.subtensor, self.config.netuid)
        bt.logging.info(f"Metagraph loaded: {len(self.metagraph.hotkeys)} neurons")

        self.is_registered = self.wallet.hotkey.ss58_address in self.metagraph.hotkeys
        if self.is_registered:
            self.my_subnet_uid = self.metagraph.hotkeys.index(
                self.wallet.hotkey.ss58_address
            )
            bt.logging.info(f"Validator registered with UID: {self.my_subnet_uid}")
        else:
            self.my_subnet_uid = None
            bt.logging.warning(
                "Validator not registered on subnet 107. "
                "Register with: btcli subnets register --netuid 107 "
                "--wallet.name validator --wallet.hotkey default"
            )
            bt.logging.info("Continuing in demo/unregistered mode — scoring will still run but weights cannot be set")

        self.score_tracker = ScoreTracker()
        bt.logging.info("Score tracker initialized (round-only winner policy)")

        self.setup_genomics_components()
        self.setup_platform_client()

        self.use_platform = self.platform_client is not None

        self._scoring_cfg = auto_scoring_config()
        bt.logging.info(
            f"Scoring auto-tune: {self._scoring_cfg['concurrency']} concurrent × "
            f"{self._scoring_cfg['threads_per_job']} threads × "
            f"{self._scoring_cfg['mem_per_job_gb']} GB "
            f"(host: {self._scoring_cfg['host_cores']}c / {self._scoring_cfg['host_ram_gb']} GB RAM)"
        )
        # DeepVariant OOMs below 16 GB per scoring job.
        if self._scoring_cfg["mem_per_job_gb"] < 16:
            bt.logging.warning(
                f"SCORING_MEMORY_GB={self._scoring_cfg['mem_per_job_gb']} is below "
                f"DeepVariant's 16 GB minimum; DV jobs will OOM. "
                f"Unset to enable auto-tuning."
            )

        bt.logging.info(f"Validator initialization complete")
        bt.logging.info(f"Network: {self.config.subtensor.network}, Netuid: {self.config.netuid}")
        bt.logging.info(f"Docker: {is_docker_available()}, Platform mode: {self.use_platform}")

    def setup_platform_client(self):
        """Setup platform client for task management and scoring."""
        platform_url = os.getenv("PLATFORM_URL", "")
        if not platform_url:
            # Standalone mode is a graceful fallback, not a production deployment path.
            # Without the platform there are no rounds to score — the validator will
            # only maintain its metagraph sync and weight-setting loop.
            bt.logging.info("PLATFORM_URL not set - running in standalone mode (no scoring)")
            self.platform_client = None
            return

        try:
            config = PlatformConfig(
                base_url=platform_url,
                timeout=float(os.getenv("PLATFORM_TIMEOUT", "60"))
            )
            self.platform_client = ValidatorPlatformClient(
                keypair=self.wallet.hotkey,
                config=config
            )
            bt.logging.info(f"Platform client initialized: {platform_url}")
        except Exception as e:
            bt.logging.warning(f"Failed to initialize platform client: {e}")
            self.platform_client = None

    def setup_genomics_components(self):
        """Initialize hap.py scorer."""
        self.happy_scorer = HappyScorer(
            docker_image=GENOMICS_CONFIG.get("happy_docker_image")
        )

        self.scored_rounds = set()  # Track rounds we've already scored

        self._cleanup_old_files()

    def _cleanup_old_files(self, max_age_hours: int = 5):
        """Remove mutated BAMs, truth VCFs, and scoring files older than max_age_hours."""
        cutoff_time = time.time() - (max_age_hours * 3600)
        # Directories with individual files to clean
        file_dirs = [
            BASE_DIR / "output" / "mutated_bams",
            BASE_DIR / "output" / "merged_truth",
            BASE_DIR / "output" / "scoring",
        ]

        total_cleaned = 0
        total_bytes = 0

        for cleanup_dir in file_dirs:
            if not cleanup_dir.exists():
                continue

            for file_path in cleanup_dir.iterdir():
                try:
                    if file_path.is_file() and file_path.stat().st_mtime < cutoff_time:
                        file_size = file_path.stat().st_size
                        file_path.unlink()
                        total_cleaned += 1
                        total_bytes += file_size
                except Exception as e:
                    bt.logging.debug(f"Cleanup failed for {file_path}: {e}")

        # scoring contains round directories — clean entire dirs
        scoring_dir = BASE_DIR / "output" / "scoring"
        if scoring_dir.exists():
            for round_dir in scoring_dir.iterdir():
                try:
                    if round_dir.is_dir() and round_dir.stat().st_mtime < cutoff_time:
                        dir_size = sum(f.stat().st_size for f in round_dir.rglob('*') if f.is_file())
                        shutil.rmtree(round_dir)
                        total_cleaned += 1
                        total_bytes += dir_size
                except Exception as e:
                    bt.logging.debug(f"Cleanup failed for {round_dir}: {e}")

        if total_cleaned > 0:
            bt.logging.info(f"Cleaned {total_cleaned} items ({total_bytes / (1024**3):.2f} GB)")

    def _calculate_wait_until_scoring(self, next_scoring_window: str) -> int:
        """Calculate seconds to wait until the next scoring window.

        Args:
            next_scoring_window: ISO datetime string of next scoring window start

        Returns:
            Seconds to wait (minimum 60 seconds)
        """
        try:
            next_scoring_dt = parse_deadline(next_scoring_window)
            if next_scoring_dt is None:
                return GENOMICS_CONFIG["task_interval"]

            # Both sides in UTC — the platform may send a naive timestamp.
            delta = (next_scoring_dt - datetime.now(timezone.utc)).total_seconds()

            # Return at least MIN_WAIT_SECONDS, at most MAX_WAIT_SECONDS
            return max(MIN_WAIT_SECONDS, min(int(delta), MAX_WAIT_SECONDS))
        except Exception as e:
            bt.logging.warning(f"Failed to parse next_scoring_window '{next_scoring_window}': {e}")
            # Fall back to default interval
            return GENOMICS_CONFIG["task_interval"]

    @staticmethod
    def get_config():
        """Get configuration from argparse and environment."""
        parser = argparse.ArgumentParser(
            description="Minos Validator",
            allow_abbrev=False,
        )

        parser.add_argument(
            "--netuid",
            type=int,
            default=int(os.getenv("NETUID", 107)),
            help="Subnet UID to validate on"
        )

        bt_compat.add_subtensor_args(parser)
        bt.logging.add_args(parser)
        bt_compat.add_wallet_args(parser)

        config = bt_compat.make_config(parser)
        env_network = os.getenv("NETWORK")
        if env_network:
            config.subtensor.network = env_network

        env_netuid = os.getenv("NETUID")
        if env_netuid:
            try:
                config.netuid = int(env_netuid)
            except ValueError:
                bt.logging.warning(f"Invalid NETUID env var: {env_netuid}")

        env_wallet_name = os.getenv("WALLET_NAME")
        if env_wallet_name:
            config.wallet.name = env_wallet_name

        env_wallet_hotkey = os.getenv("WALLET_HOTKEY")
        if env_wallet_hotkey:
            config.wallet.hotkey = env_wallet_hotkey

        return config

    async def score_platform_rounds(self) -> dict:
        """Round-based scoring: fetch scoring rounds from platform, run miner configs, submit scores.

        Flow:
        1. Poll platform for rounds in "scoring" phase
        2. For each scoring round, get all miner submissions (configs + presigned URLs)
        3. Download BAM and truth VCF from presigned URLs
        4. For each miner submission: run their tool_config via templates, generate VCF
        5. Score VCF with HappyScorer against truth VCF
        6. Submit scores to platform via submit_score()

        Returns:
            dict with:
                - next_scoring_window_start: Optional[str] - ISO datetime for smart scheduling
        """
        if not self.platform_client:
            bt.logging.warning("Platform client not initialized - cannot run scoring")
            return {"next_scoring_window_start": None}

        try:
            # 1. Get rounds in scoring phase
            response = await self.platform_client.get_scoring_rounds()
            scoring_rounds = response.get("scoring_rounds", [])
            next_scoring_start = response.get("next_scoring_window_start")

            if not scoring_rounds:
                bt.logging.debug("No rounds in scoring phase")
                return {"next_scoring_window_start": next_scoring_start}

            print(f"\n{'='*60}", flush=True)
            print(f"   ROUND-BASED SCORING", flush=True)
            print(f"   Scoring rounds found: {len(scoring_rounds)}", flush=True)
            print(f"{'='*60}", flush=True)

            for round_info in scoring_rounds:
                round_id = round_info.get("round_id")
                if not round_id:
                    bt.logging.warning(f"Skipping scoring round with missing round_id: {round_info}")
                    continue
                # Absent means unknown, not zero: only a reported 0 may mark the
                # round done without scoring it.
                submission_count = round_info.get("submission_count")

                # Skip rounds we've already scored in this session
                if round_id in self.scored_rounds:
                    bt.logging.debug(f"Round {round_id}: already scored this session, skipping")
                    continue

                if submission_count == 0:
                    bt.logging.info(f"Round {round_id}: no submissions to score")
                    self.scored_rounds.add(round_id)  # Mark as done even if no submissions
                    continue

                if submission_count is None:
                    bt.logging.warning(
                        f"Round {round_id}: listing reported no submission_count; "
                        "scoring the round rather than assuming it is empty"
                    )

                print(f"\n   Scoring round: {round_id}", flush=True)
                print(f"   Region: {round_info.get('region', 'unknown')}", flush=True)
                print(
                    f"   Submissions: "
                    f"{submission_count if submission_count is not None else 'unknown'}",
                    flush=True,
                )

                finalized = await self._score_round_submissions(round_id)
                if finalized:
                    self.scored_rounds.add(round_id)
                    bt.logging.info(f"Round {round_id}: marked as scored")
                else:
                    bt.logging.warning(
                        f"Round {round_id}: not marked scored; will retry until "
                        "weights/history finalize successfully"
                    )

            return {"next_scoring_window_start": next_scoring_start}

        except PlatformClientError as e:
            bt.logging.error(f"Scoring error: {e}")
            print(f"   Scoring error: {e}", flush=True)
            return {"next_scoring_window_start": None}
        except Exception as e:
            bt.logging.error(f"Unexpected error in scoring: {e}")
            bt.logging.debug(traceback.format_exc())
            return {"next_scoring_window_start": None}

    async def _score_round_submissions(self, round_id: str) -> bool:
        """Score submissions for a single round using subset-based assignment.

        Flow:
        1. Fetch scoring assignment from platform (primary range + secondary order).
        2. Download shared BAM + truth VCF once.
        3. Score primary miners in assignment order (no deadline pressure).
        4. Score secondary miners until 3 min before scoring deadline.
        5. After deadline, fetch backfill scores for gap miners from platform.
        6. Feed backfill scores into ScoreTracker, then record_round + set weights.
        """
        rid_check = validate_round_id(round_id)
        if not rid_check["valid"]:
            bt.logging.error(f"_score_round_submissions: invalid round_id '{round_id}': {rid_check['error']}")
            return False

        try:
            # --- Step 1: Fetch assignment from platform ---
            assignment = None
            primary_hotkeys = set()
            secondary_hotkeys_ordered = []
            scoring_deadline = None

            try:
                assignment = await self.platform_client.get_assignment(round_id)
                primary_hotkeys = set(assignment.get("primary_miner_hotkeys", []))
                secondary_hotkeys_ordered = assignment.get("secondary_miner_hotkeys", [])
                # None here means "no deadline" and the guards below fail open on
                # it, so a malformed value must raise rather than be swallowed.
                scoring_deadline = parse_deadline(assignment.get("scoring_deadline"))
                bt.logging.info(
                    f"Round {round_id}: assignment received — "
                    f"primary={len(primary_hotkeys)} miners, "
                    f"secondary={len(secondary_hotkeys_ordered)} miners"
                )
            except (PlatformClientError, TypeError, ValueError) as e:
                # A malformed-but-successful payload (null hotkey list, non-ISO
                # deadline) must degrade to the fallback below, not lose the round.
                bt.logging.warning(
                    f"Round {round_id}: failed to get assignment ({e}). "
                    f"Falling back to scoring all miners."
                )
                # Graceful fallback: score all miners as before (e.g. single-validator setup)

            # --- Step 2: Get all submissions + download shared files ---
            # Declared on the FIRST fetch, not just the retry: a platform that
            # refuses undeclared validators would otherwise refuse everyone here
            # and the retry would never run. Without a pin yet, this resolves
            # from the network config -- which is precisely the claim worth
            # checking, since it is the scale this validator would score on.
            round_data = await self.platform_client.get_round_submissions(
                round_id, scoring_version=await self._declared_scoring_version(round_id)
            )
            # Recorded before anything is scored. When the platform stamps a
            # scoring version on the round, every validator scoring that round
            # uses it regardless of when each one happens to ask.
            self._adopt_round_pin(round_id, round_data.get("scoring_version"))

            submissions = round_data.get("submissions", [])
            region = round_data.get("region", "")

            if not submissions:
                bt.logging.info(f"Round {round_id}: no submissions")
                return False

            # Round files may not be ready at round start. Retry rather than skip
            # the round, re-pulling round data each attempt so repaired files and
            # fresh presigned URLs are picked up.
            download_result = self._download_round_files(round_id, round_data)
            _dl_attempt = 1
            while download_result is None and _dl_attempt < 10:
                # Give up while enough of the window remains to score the next
                # round. scoring_deadline is None without an assignment; the
                # deadline guards fail open on None by design.
                if should_stop_secondary_scoring(scoring_deadline, buffer_seconds=900):
                    bt.logging.error(
                        f"Round {round_id}: files still not ready and <15 min of the "
                        f"scoring window remains — abandoning round to protect the next"
                    )
                    return False
                bt.logging.warning(
                    f"Round {round_id}: files not ready (attempt {_dl_attempt}/10) — retrying in 2 min"
                )
                print(f"   Files not ready (attempt {_dl_attempt}/10); retrying in 2 min...", flush=True)
                await asyncio.sleep(120)
                _dl_attempt += 1
                try:
                    # By the retry the version has been resolved for this round,
                    # so declare it. The first fetch above cannot: the pin it is
                    # fetching is what decides the version.
                    round_data = await self.platform_client.get_round_submissions(
                        round_id, scoring_version=await self._declared_scoring_version(round_id)
                    )
                    self._adopt_round_pin(round_id, round_data.get("scoring_version"))
                except Exception as e:
                    bt.logging.warning(f"Round {round_id}: round-data refresh failed ({e}); reusing previous")
                download_result = self._download_round_files(round_id, round_data)
            if download_result is None:
                bt.logging.error(f"Round {round_id}: files still not ready after 10 attempts — skipping round")
                return False

            work_dir = download_result["work_dir"]
            bam_path = download_result["bam_path"]
            truth_vcf_path = download_result["truth_vcf_path"]
            mutations_vcf_path = download_result.get("mutations_vcf_path")
            ref_path = download_result["ref_path"]
            ref_sdf_path = download_result["ref_sdf_path"]
            truth_bed_path = download_result["truth_bed_path"]

            # --- Step 3 & 4: Order submissions and score ---
            scored_hotkeys = []
            submission_times = {}
            score_tracker_snapshot = self._score_tracker_snapshot()

            # Restart recovery: restore already-scored miners
            already_scored = round_data.get("scored_miners") or {}
            if already_scored:
                print(f"   Restart recovery: {len(already_scored)} miners already scored, skipping", flush=True)
                # A restored score was computed before this process restarted,
                # possibly under a different scoring version. Combining it with
                # scores from the current version puts two scales in one
                # ranking, so a mismatch is dropped and the miner is rescored
                # rather than reused.
                restore_scorer = scoring_version_util.scorer_name(
                    await self._scoring_version(round_id)
                )
                unlabelled = 0
                # A discarded entry has to leave already_scored, or
                # _score_single_miner sees it there and skips the miner -- the
                # score is dropped and never replaced. Iterate a copy so it can
                # be mutated.
                rescore: list = []
                for hotkey, score_info in list(already_scored.items()):
                    combined_final = _valid_round_score(
                        score_info.get("combined_final"),
                        label=f"restored score for {hotkey[:16]}...",
                    )
                    if combined_final is None:
                        continue
                    entry_scorer = score_info.get("scorer")
                    if entry_scorer is None:
                        # No label. Rows written before the platform emitted one
                        # are legitimately unlabelled, so this is not by itself
                        # a mismatch -- but under v2 an unlabelled score is far
                        # more likely to be a v1 number than a v2 one, and
                        # mixing scales is worse than rescoring. Under v1 there
                        # is nothing it could be mixed with, so it is accepted.
                        unlabelled += 1
                        if restore_scorer != _V1_SCORER:
                            bt.logging.warning(
                                f"Discarding unlabelled restored score for "
                                f"{hotkey[:16]}...: this round is ranked on "
                                f"{restore_scorer!r} and an unlabelled score "
                                f"predates the label. It will be rescored."
                            )
                            rescore.append(hotkey)
                            continue
                    elif entry_scorer != restore_scorer:
                        bt.logging.warning(
                            f"Discarding restored score for {hotkey[:16]}...: "
                            f"scored by {entry_scorer!r}, this round is being "
                            f"ranked on {restore_scorer!r}. It will be rescored."
                        )
                        rescore.append(hotkey)
                        continue
                    self.score_tracker.update(hotkey, combined_final)
                    scored_hotkeys.append(hotkey)
                    bt.logging.info(f"Restored score for {hotkey[:16]}...: combined_final={combined_final}")
                for hotkey in rescore:
                    already_scored.pop(hotkey, None)
                if rescore:
                    bt.logging.info(
                        f"Round {round_id}: {len(rescore)} discarded score(s) "
                        f"queued for rescoring on this round's scale"
                    )
                if unlabelled:
                    bt.logging.warning(
                        f"Round {round_id}: {unlabelled} restored score(s) carry no "
                        f"scorer label. Under {restore_scorer} they are "
                        f"{'accepted' if restore_scorer == _V1_SCORER else 'rescored'} "
                        f"rather than trusted blindly."
                    )

            # Build ordered list: primary submissions first, then secondary
            secondary_subs = []
            if primary_hotkeys:
                secondary_order_map = {hk: i for i, hk in enumerate(secondary_hotkeys_ordered)}
                primary_subs = [s for s in submissions if s.get("miner_hotkey") in primary_hotkeys]
                secondary_subs = [s for s in submissions if s.get("miner_hotkey") not in primary_hotkeys]
                secondary_subs.sort(
                    key=lambda s: secondary_order_map.get(s.get("miner_hotkey", ""), 999999)
                )
                ordered_subs = primary_subs + secondary_subs
            else:
                # No assignment (fallback mode) — score all in original order
                ordered_subs = submissions

            # Score primaries first as a barrier, then secondaries (which may be
            # skipped near the deadline). In-flight jobs always finish; the
            # deadline check only prevents starting new secondary work.
            sem = asyncio.Semaphore(self._scoring_cfg["concurrency"])

            grace_seconds = self._submit_grace_seconds()

            async def _reap_past_the_window():
                """Reap variant calling once its output can no longer be stored.

                The two checks below only decide what is STARTED. A job already
                running holds the round open for as long as it takes, up to
                VALIDATOR_VARIANT_CALLING_TIMEOUT_SECONDS, and goes on holding
                CPU and memory that the next round needs -- which is how one
                late round makes the next one late.

                Reaped at the point its result stops being storable, not
                earlier: before that, a job still in flight can finish and have
                its score accepted, and killing it would throw that away.
                """
                if scoring_deadline is None:
                    return  # fallback mode: no assignment, so no window to enforce
                while not scoring_window_closed(scoring_deadline, grace_seconds):
                    await asyncio.sleep(5)
                reaped = await asyncio.get_running_loop().run_in_executor(
                    None, reap_live_containers
                )
                if reaped:
                    bt.logging.warning(
                        f"Round {round_id}: reaped {reaped} variant-calling "
                        f"container(s) still running past the submit window "
                        f"(scoring_end_time + {grace_seconds}s); their results "
                        f"could no longer be stored"
                    )

            async def _bounded_score(sub, is_secondary: bool):
                async with sem:
                    # Past the submit window, so nothing left in the queue can
                    # be stored. Applies to primary work too, which is subject
                    # to the same window.
                    if scoring_window_closed(scoring_deadline, grace_seconds):
                        bt.logging.debug(
                            f"Round {round_id}: submit window closed — dropping "
                            f"{sub.get('miner_hotkey', '')[:16]}... unscored"
                        )
                        return
                    if is_secondary and should_stop_secondary_scoring(
                        scoring_deadline, buffer_seconds=SCORE_CUTOFF_LEAD_SECONDS
                    ):
                        bt.logging.debug(
                            f"Round {round_id}: within {SCORE_CUTOFF_LEAD_SECONDS}s "
                            f"of the deadline, skipping secondary miner "
                            f"{sub.get('miner_hotkey', '')[:16]}..."
                        )
                        return
                    await self._score_single_miner(
                        round_id, sub, already_scored, work_dir, bam_path,
                        ref_path, ref_sdf_path, truth_bed_path, truth_vcf_path,
                        region, scored_hotkeys, submission_times,
                        mutations_vcf_path=mutations_vcf_path,
                    )

            # Scoring is bounded by the window, not by the jobs finishing.
            # Whatever has landed by then is what the round publishes: the
            # sequence after this point -- submit, backfill, set weights -- has
            # to be reached on every round, and a job that will not end must not
            # be able to prevent it.
            async def _run_scoring():

                    if primary_hotkeys:
                        primary_subs_only = [s for s in ordered_subs if s.get("miner_hotkey") in primary_hotkeys]
                        secondary_subs_only = [s for s in ordered_subs if s.get("miner_hotkey") not in primary_hotkeys]

                        if primary_subs_only:
                            bt.logging.info(
                                f"Round {round_id}: scoring {len(primary_subs_only)} primary miners "
                                f"(concurrency={self._scoring_cfg['concurrency']})"
                            )
                            await asyncio.gather(*[_bounded_score(s, False) for s in primary_subs_only])

                        if secondary_subs_only:
                            if should_stop_secondary_scoring(
                                scoring_deadline, buffer_seconds=SCORE_CUTOFF_LEAD_SECONDS
                            ):
                                bt.logging.info(
                                    f"Round {round_id}: approaching deadline — skipping "
                                    f"{len(secondary_subs_only)} secondary miners"
                                )
                            else:
                                bt.logging.info(
                                    f"Round {round_id}: scoring {len(secondary_subs_only)} secondary miners "
                                    f"(concurrency={self._scoring_cfg['concurrency']})"
                                )
                                await asyncio.gather(*[_bounded_score(s, True) for s in secondary_subs_only])
                    else:
                        # No assignment (fallback / single-validator) — mirror the assigned
                        # path: a bounded head is always scored, the tail is deadline-guarded,
                        # so falling behind costs tail coverage rather than the whole round.
                        # Head size mirrors the platform's sharding in
                        # utils/assignment.compute_assignments; MINOS_FALLBACK_PRIMARY_N overrides.
                        n_validators = 1
                        try:
                            permits = getattr(self.metagraph, "validator_permit", None)
                            if permits is not None:
                                n_validators = max(1, sum(1 for p in permits if bool(p)))
                        except Exception:
                            n_validators = 1
                        auto_head = max(1, len(ordered_subs) // n_validators)
                        head_n = max(1, int(os.getenv("MINOS_FALLBACK_PRIMARY_N") or auto_head))
                        head = ordered_subs[:head_n]
                        tail = ordered_subs[head_n:]
                        bt.logging.info(
                            f"Round {round_id}: no assignment — scoring {len(head)} miners as "
                            f"primary, {len(tail)} deadline-guarded (validators={n_validators}, "
                            f"concurrency={self._scoring_cfg['concurrency']})"
                        )
                        await asyncio.gather(*[_bounded_score(s, False) for s in head])
                        if tail:
                            if should_stop_secondary_scoring(
                                scoring_deadline, buffer_seconds=SCORE_CUTOFF_LEAD_SECONDS
                            ):
                                bt.logging.info(
                                    f"Round {round_id}: approaching deadline — skipping "
                                    f"{len(tail)} fallback secondary miners"
                                )
                            else:
                                await asyncio.gather(*[_bounded_score(s, True) for s in tail])


            # Ties every job started below to this round, so a worker left over
            # from an earlier round cannot start a container in this one.
            # Before the reaper and before any job, in both modes.
            begin_round()
            reaper = asyncio.create_task(_reap_past_the_window())
            try:
                if scoring_deadline is None:
                    # No assignment, so no window to enforce.
                    await _run_scoring()
                else:
                    budget = seconds_until_deadline(scoring_deadline) + grace_seconds
                    try:
                        await asyncio.wait_for(_run_scoring(), timeout=max(0.0, budget))
                    except asyncio.TimeoutError:
                        # Cancelling the coroutines unwinds the awaits, but a
                        # job's worker thread keeps going until its container
                        # exits -- so reap here as well as in the watchdog,
                        # which may not have woken yet.
                        reaped = await asyncio.get_running_loop().run_in_executor(
                            None, reap_live_containers
                        )
                        bt.logging.warning(
                            f"Round {round_id}: scoring stopped at the submit "
                            f"window with work still running; reaped {reaped} "
                            f"container(s). Finalizing with the scores already in."
                        )
            finally:
                reaper.cancel()

            # --- Steps 5 & 6: Backfill + finalize ---
            finalized = await self._finalize_round_scores(
                round_id, scored_hotkeys, submission_times, scoring_deadline
            )
            if not finalized:
                self._restore_score_tracker(score_tracker_snapshot)
                return False
            return True

        except Exception as e:
            if "score_tracker_snapshot" in locals():
                self._restore_score_tracker(score_tracker_snapshot)
            bt.logging.error(f"Error scoring round {round_id}: {e}")
            bt.logging.debug(traceback.format_exc())
            return False

    def _score_tracker_snapshot(self) -> dict:
        """Capture ScoreTracker state before applying a round."""
        return {
            "round_scores": dict(self.score_tracker.round_scores),
            "last_raw_scores": dict(self.score_tracker.last_raw_scores),
            "round_history": deepcopy(self.score_tracker.round_history),
            "participation_counts": dict(self.score_tracker._participation_counts),
            "recorded_round_ids": set(self.score_tracker._recorded_round_ids),
        }

    def _restore_score_tracker(self, snapshot: dict):
        """Restore ScoreTracker state after an unfinalized round."""
        self.score_tracker.round_scores = dict(snapshot["round_scores"])
        self.score_tracker.last_raw_scores = dict(snapshot["last_raw_scores"])
        self.score_tracker.round_history = deepcopy(snapshot["round_history"])
        self.score_tracker._participation_counts = defaultdict(
            int, snapshot.get("participation_counts", {})
        )
        self.score_tracker._recorded_round_ids = set(
            snapshot.get("recorded_round_ids", set())
        )

    def _download_round_files(self, round_id, round_data):
        """Download BAM + truth VCF and verify reference files; return paths dict or None on failure."""
        # Resolve primary/backup URL order based on operator preference
        _prefer_hippius = os.getenv("STORAGE_PRIMARY_BACKEND", "hippius").lower() != "aws_s3"

        def _ordered(s3_key: str, hip_key: str):
            s3 = round_data.get(s3_key)
            hip = round_data.get(hip_key)
            primary, backup = (hip, s3) if _prefer_hippius else (s3, hip)
            # download_file does `url.startswith(...)` before its try/except, so
            # a None primary raises AttributeError instead of falling back to
            # the backup. Promote the backup rather than lose the round because
            # the preferred backend was not the one this response carried.
            if not primary and backup:
                return backup, None
            return primary, backup

        bam_url, bam_url_backup = _ordered("bam_presigned_url", "bam_presigned_url_backup")
        bam_index_url, bam_index_url_backup = _ordered("bam_index_presigned_url", "bam_index_presigned_url_backup")
        truth_vcf_url, truth_vcf_url_backup = _ordered("truth_vcf_presigned_url", "truth_vcf_presigned_url_backup")
        truth_vcf_index_url, truth_vcf_index_url_backup = _ordered("truth_vcf_index_presigned_url", "truth_vcf_index_presigned_url_backup")
        mutations_vcf_url, mutations_vcf_url_backup = _ordered("mutations_vcf_presigned_url", "mutations_vcf_presigned_url_backup")
        mutations_vcf_index_url, mutations_vcf_index_url_backup = _ordered("mutations_vcf_index_presigned_url", "mutations_vcf_index_presigned_url_backup")

        if not (bam_url or bam_url_backup) or not (truth_vcf_url or truth_vcf_url_backup):
            bt.logging.error(f"Round {round_id}: missing presigned URLs")
            return None

        # 3. Download BAM and truth VCF to local temp directory
        work_dir = BASE_DIR / "output" / "scoring" / safe_round_dir_name(round_id)
        work_dir.mkdir(parents=True, exist_ok=True)

        bam_path = work_dir / "round.bam"
        bam_index_path = work_dir / "round.bam.bai"
        truth_vcf_path = work_dir / "truth.vcf.gz"

        # Use SHA256-verified downloads (skips download if valid cached file exists)
        bam_sha256 = round_data.get("bam_sha256")
        truth_vcf_sha256 = round_data.get("truth_vcf_sha256")

        print(f"   Downloading BAM...", flush=True)
        if not download_file_with_fallback(bam_url, bam_path, backup_url=bam_url_backup, expected_sha256=bam_sha256, show_progress=True):
            bt.logging.error(f"Round {round_id}: failed to download BAM (primary and backup)")
            return None

        # Always clear old index to prevent stale index with re-downloaded BAM
        if bam_index_path.exists():
            bam_index_path.unlink()
        if bam_index_url or bam_index_url_backup:
            print(f"   Downloading BAM index...", flush=True)
            if not download_file_with_fallback(bam_index_url, bam_index_path, backup_url=bam_index_url_backup, show_progress=False):
                bt.logging.warning(f"Round {round_id}: failed to download BAM index; will build it locally")

        # Build the index locally when none was provided or the download failed;
        # a missing .bai must not block scoring.
        if not bam_index_path.exists():
            print(f"   Building BAM index locally (pysam)...", flush=True)
            try:
                import pysam
                pysam.index(str(bam_path))  # writes round.bam.bai next to the BAM
            except Exception as e:
                bt.logging.warning(f"Round {round_id}: BAM index build failed (continuing): {e}")

        print(f"   Downloading truth VCF...", flush=True)
        if not download_file_with_fallback(truth_vcf_url, truth_vcf_path, backup_url=truth_vcf_url_backup, expected_sha256=truth_vcf_sha256):
            bt.logging.error(f"Round {round_id}: failed to download truth VCF (primary and backup)")
            return None

        # Download or create truth VCF index (required for bcftools region slicing)
        truth_vcf_index = work_dir / "truth.vcf.gz.tbi"
        if truth_vcf_index_url or truth_vcf_index_url_backup:
            print(f"   Downloading truth VCF index...", flush=True)
            if not download_file_with_fallback(truth_vcf_index_url, truth_vcf_index, backup_url=truth_vcf_index_url_backup):
                bt.logging.warning(f"Round {round_id}: failed to download truth VCF index, will re-create locally")

        if not truth_vcf_index.exists():
            print(f"   Building truth VCF index locally (pysam)...", flush=True)
            try:
                import pysam
                pysam.tabix_index(str(truth_vcf_path), preset="vcf", force=True)
                print(f"   Truth VCF indexed successfully", flush=True)
            except Exception as e:
                bt.logging.warning(f"Round {round_id}: truth VCF index build failed (continuing): {e}")

        # Download mutations-only VCF for scoring precision.
        mutations_vcf_path = None
        if mutations_vcf_url or mutations_vcf_url_backup:
            mutations_vcf_path = work_dir / "mutations.vcf.gz"
            mutations_vcf_sha256 = round_data.get("mutations_vcf_sha256")
            print(f"   Downloading mutations VCF...", flush=True)
            if not download_file_with_fallback(mutations_vcf_url, mutations_vcf_path, backup_url=mutations_vcf_url_backup, expected_sha256=mutations_vcf_sha256):
                bt.logging.error(f"Round {round_id}: failed to download mutations VCF (primary and backup)")
                return None
            mutations_vcf_index = work_dir / "mutations.vcf.gz.tbi"
            if mutations_vcf_index_url or mutations_vcf_index_url_backup:
                download_file_with_fallback(mutations_vcf_index_url, mutations_vcf_index, backup_url=mutations_vcf_index_url_backup)
        else:
            bt.logging.error(f"Round {round_id}: no mutations VCF URL provided by platform")
            return None

        print(f"   BAM: {bam_path.stat().st_size / (1024**3):.2f} GB", flush=True)
        print(f"   Processing {len(round_data.get('submissions', []))} submissions...", flush=True)

        # Extract chromosome from region for dynamic path resolution.
        # The chromosome is interpolated into dataset paths below, so it must be
        # an allowlisted name before any path is built from it.
        region = round_data.get("region", "")
        chrom = safe_chrom(region)
        if chrom is None:
            bt.logging.error(
                f"Round {round_id}: region {region!r} does not name a supported "
                f"chromosome (chr1-22, chrX, chrY, chrM) — refusing to build paths from it"
            )
            return None

        # Reference path (local dataset — multi-chromosome aware)
        ref_path = BASE_DIR / "datasets" / "reference" / chrom / f"{chrom}.fa"
        ref_sdf_path = BASE_DIR / "datasets" / "reference" / chrom / f"{chrom}.sdf"

        # Fallback to old flat structure for backward compatibility
        if not ref_path.exists():
            ref_path_legacy = BASE_DIR / "datasets" / "reference" / "chr20.fa"
            if chrom == "chr20" and ref_path_legacy.exists():
                ref_path = ref_path_legacy
                ref_sdf_path = BASE_DIR / "datasets" / "reference" / "chr20.sdf"
            else:
                bt.logging.error(f"Reference not found: {ref_path}. Ensure reference data for {chrom} is downloaded.")
                return None

        # Truth BED — only needed for GIAB-only scoring (no mutations VCF).
        # With synthetic-only scoring the mutations VCF defines the evaluation scope,
        # so the high-confidence BED region filter is unnecessary.
        truth_bed_path = None
        if not mutations_vcf_path:
            bed_path = BASE_DIR / "datasets" / "truth" / f"sample_GRCh38_1_22_v4.2.1_benchmark_noinconsistent.{chrom}.bed"
            if bed_path.exists():
                truth_bed_path = bed_path
            else:
                legacy_bed = BASE_DIR / "datasets" / "truth" / "sample_GRCh38_1_22_v4.2.1_benchmark_noinconsistent.chr20.bed"
                if chrom == "chr20" and legacy_bed.exists():
                    truth_bed_path = legacy_bed

        # The platform uploads a merged truth VCF (GIAB + synthetic) to object storage.
        # Use it directly — no need to re-parse or re-merge.
        # Verify it has variants before proceeding.
        truth_variant_count = 0
        try:
            opener = gzip.open if str(truth_vcf_path).endswith('.gz') else open
            with opener(truth_vcf_path, 'rt') as f:
                for line in f:
                    if not line.startswith('#'):
                        truth_variant_count += 1
        except Exception as e:
            bt.logging.error(f"Round {round_id}: cannot read truth VCF: {e}")
            return None

        if truth_variant_count == 0:
            bt.logging.error(f"Round {round_id}: truth VCF has 0 variants — cannot score")
            return None

        print(f"   Truth VCF: {truth_variant_count} variants", flush=True)

        return {
            "work_dir": work_dir,
            "bam_path": bam_path,
            "truth_vcf_path": truth_vcf_path,
            "mutations_vcf_path": mutations_vcf_path,
            "ref_path": ref_path,
            "ref_sdf_path": ref_sdf_path,
            "truth_bed_path": truth_bed_path,
        }

    async def _score_single_miner(self, round_id, sub, already_scored, work_dir,
                                   bam_path, ref_path, ref_sdf_path, truth_bed_path,
                                   truth_vcf_path, region, scored_hotkeys, submission_times,
                                   mutations_vcf_path=None):
        """Run a single miner's tool, score the output, and submit results."""
        miner_hotkey = sub.get("miner_hotkey")
        tool_name = sub.get("tool_name")
        if not miner_hotkey or not tool_name:
            bt.logging.warning(f"Skipping submission with missing miner_hotkey or tool_name: {sub}")
            return
        tool_config = sub.get("tool_config", {})

        # Skip miners already scored (restart recovery)
        if miner_hotkey in already_scored:
            bt.logging.debug(f"Skipping {miner_hotkey[:16]}... (already scored)")
            # Capture submission time for tiebreaking even for restored miners
            _ts = parse_submitted_at(sub.get("submitted_at"))
            if _ts is not None:
                submission_times[miner_hotkey] = _ts
            return

        # Capture submission timestamp for tiebreaking
        _ts = parse_submitted_at(sub.get("submitted_at"))
        if _ts is not None:
            submission_times[miner_hotkey] = _ts

        print(f"\n   --- Miner {miner_hotkey[:16]}... ({tool_name}) ---", flush=True)

        try:
            # Run variant calling with miner's config
            # Use full hotkey to avoid collisions between similar hotkeys
            miner_vcf_path = work_dir / f"miner_{miner_hotkey}.vcf.gz"

            scoring_start = time.time()
            result = await self._run_miner_tool(
                tool_name=tool_name,
                tool_config=tool_config,
                bam_path=bam_path,
                ref_path=ref_path,
                output_vcf_path=miner_vcf_path,
                region=region
            )

            if not result.get("success"):
                bt.logging.warning(f"Miner {miner_hotkey[:16]}: tool failed - {result.get('error')}")
                print(f"   Tool failed: {result.get('error', 'Unknown error')[:100]}", flush=True)
                bt.logging.warning(
                    f"Miner {miner_hotkey[:16]}: no valid local score; leaving for backfill"
                )
                return

            variant_count = result.get("variant_count", 0)
            print(f"   Variants called: {variant_count}", flush=True)

            # 5. Score with hap.py, off-loop like variant calling below: score_vcf
            # blocks on a docker subprocess, and running it inline would serialise
            # the fan-out above and stall the deadline checks. asyncio.to_thread
            # rather than run_in_executor: it carries the job's round into the
            # worker thread, which run_container checks before starting anything.
            metrics = await asyncio.to_thread(
                self.happy_scorer.score_vcf,
                truth_vcf=str(truth_vcf_path),
                query_vcf=str(miner_vcf_path),
                reference_fasta=str(ref_path),
                confident_bed=str(truth_bed_path) if truth_bed_path and truth_bed_path.exists() else None,
                region=region,
                reference_sdf=str(ref_sdf_path) if ref_sdf_path.exists() else None,
                mutations_vcf=str(mutations_vcf_path) if mutations_vcf_path else None,
            )

            scoring_elapsed = time.time() - scoring_start

            # 6. Upload VCF artifacts to platform storage (audit trail)
            output_vcf_s3_key = None
            output_vcf_sha256_val = None
            happy_output_s3_key = None
            original_query_stem = miner_vcf_path.stem
            happy_vcf_path = work_dir / f"happy_{original_query_stem}.vcf.gz"

            try:
                # Platform requires uploads to be namespaced under the validator's
                # hotkey so each validator can only write to its own audit prefix.
                vcf_s3_prefix = f"scoring/{self.wallet.hotkey.ss58_address}/{safe_round_dir_name(round_id)}"

                # Upload miner output VCF
                if miner_vcf_path.exists():
                    output_vcf_sha256_val = compute_sha256(miner_vcf_path)
                    output_vcf_s3_key = f"{vcf_s3_prefix}/{miner_hotkey}.vcf.gz"
                    if not await self.platform_client.upload_file_to_s3(
                        str(miner_vcf_path), output_vcf_s3_key
                    ):
                        if self.is_registered:
                            bt.logging.warning(f"Failed to upload miner VCF for {miner_hotkey[:16]}")
                        output_vcf_s3_key = None

                # Upload hap.py annotated VCF (contains BD/BVT tags)
                if happy_vcf_path.exists():
                    happy_output_s3_key = f"{vcf_s3_prefix}/happy_{miner_hotkey}.vcf.gz"
                    if not await self.platform_client.upload_file_to_s3(
                        str(happy_vcf_path), happy_output_s3_key
                    ):
                        if self.is_registered:
                            bt.logging.warning(f"Failed to upload hap.py VCF for {miner_hotkey[:16]}")
                        happy_output_s3_key = None

                if output_vcf_s3_key:
                    print(f"   VCFs uploaded to platform storage for audit trail", flush=True)
            except Exception as e:
                if self.is_registered:
                    bt.logging.warning(f"VCF upload failed for {miner_hotkey[:16]}: {e}")

            if metrics is None:
                print("   Scoring failed; no local score recorded", flush=True)
                bt.logging.warning(
                    f"Miner {miner_hotkey[:16]}: hap.py returned no valid metrics; leaving for backfill"
                )
                return

            # 7. Validate and submit score to platform (with VCF storage keys)
            print(f"   SNP F1={metrics.get('f1_snp', 0):.4f}  INDEL F1={metrics.get('f1_indel', 0):.4f}", flush=True)
            # The active scoring version comes from network configuration, not
            # from this node. v1 and v2 are different scales, so every score in
            # a round has to come from the same one. See utils/scoring_version:
            # if network configuration cannot be read, the validator keeps the
            # version it last resolved rather than reverting to v1.
            scoring_version = await self._scoring_version(round_id)

            legacy_score_v1 = None
            try:
                legacy_score_v1 = AdvancedScorer.compute_advanced_score(metrics)
            except Exception as e:
                bt.logging.warning(f"v1 score unavailable for {miner_hotkey[:16]} ({e})")

            score_v2 = None
            if scoring_version == scoring_version_util.V2:
                try:
                    if happy_vcf_path.exists():
                        _recs = parse_happy_vcf(
                            str(happy_vcf_path), truth_vcf_path=str(truth_vcf_path)
                        )
                        if _recs is None:
                            # Atomic parse failed. Scoring a partial callset
                            # would inflate the core, so decline the score
                            # rather than produce a plausible wrong one.
                            bt.logging.error(
                                f"v2 score unavailable for {miner_hotkey[:16]}: "
                                "hap.py VCF could not be parsed completely"
                            )
                        elif _recs:
                            score_v2 = AdvancedScorer.compute_score_v2(
                                metrics, difficulty_class_counts(_recs)
                            )
                except Exception as e:
                    bt.logging.warning(f"v2 score unavailable for {miner_hotkey[:16]} ({e})")

                if score_v2 is None:
                    # Never fall back to v1 here: the rest of the fleet is on v2
                    # this round, and one v1 score mixed into that ranking is
                    # worse than one missing score.
                    bt.logging.error(
                        f"Platform selected v2 but it is unavailable for "
                        f"{miner_hotkey[:16]}; refusing to fall back to v1 "
                        f"(incomparable scales). Miner not scored."
                    )
                    print("   v2 unavailable; no local score recorded", flush=True)
                    return
                if legacy_score_v1 is not None:
                    bt.logging.info(
                        f"score v2={score_v2:.4f} (v1={legacy_score_v1:.4f} "
                        f"delta={score_v2 - legacy_score_v1:+.4f}) "
                        f"miner={miner_hotkey[:16]}"
                    )
                advanced_score = score_v2
            else:
                if legacy_score_v1 is None:
                    bt.logging.error(
                        f"v1 score unavailable for {miner_hotkey[:16]}; not scored."
                    )
                    print("   v1 unavailable; no local score recorded", flush=True)
                    return
                bt.logging.info(f"score v1={legacy_score_v1:.4f} miner={miner_hotkey[:16]}")
                advanced_score = legacy_score_v1

            combined_final = _valid_round_score(
                advanced_score / 100.0,
                label=f"local score for {miner_hotkey[:16]}...",
                # v2 scores an implausible callset exactly 0.0.
                allow_zero=True,
            )
            if combined_final is None:
                print("   Invalid score; no local score recorded", flush=True)
                return
            if _is_zero_input_advanced_fingerprint(metrics, combined_final):
                bt.logging.warning(
                    f"Miner {miner_hotkey[:16]}: AdvancedScorer all-zero-input fingerprint; "
                    "not submitting or ranking locally"
                )
                print("   Invalid zero-input score; no local score recorded", flush=True)
                return

            score_result = await self._submit_miner_score(
                round_id, miner_hotkey, metrics, scoring_elapsed,
                advanced_score=advanced_score,
                combined_final=combined_final,
                output_vcf_s3_key=output_vcf_s3_key,
                output_vcf_sha256=output_vcf_sha256_val,
                happy_output_s3_key=happy_output_s3_key,
                scoring_version=scoring_version,
            )
            if not score_result:
                bt.logging.warning(
                    f"Miner {miner_hotkey[:16]}: platform did not accept local score; leaving for backfill"
                )
                print("   Platform rejected/failed score; no local score recorded", flush=True)
                return

            # 8. Parse and submit variant-level results (non-blocking).
            # The validator gzips the per-variant breakdown locally, uploads
            # it via /v2/get-upload-url (R2 -> Hippius -> AWS cascade decided
            # server-side), then POSTs only a small pointer. Failure here
            # never blocks scoring — it's audit data, not consensus data.
            try:
                if happy_vcf_path.exists() and score_result:
                    score_id = score_result.get("score_id")
                    if score_id:
                        variant_results = parse_happy_vcf(str(happy_vcf_path), truth_vcf_path=str(truth_vcf_path))
                        if variant_results is None:
                            bt.logging.warning(
                                f"Not uploading variant results for {miner_hotkey[:16]}: "
                                "hap.py VCF parse failed, the records would be partial"
                            )
                        elif variant_results:
                            await self.platform_client.submit_variant_results(
                                score_id=score_id,
                                round_id=round_id,
                                results=variant_results,
                            )
                            print(f"   Uploaded {len(variant_results)} variant-level results", flush=True)
            except Exception as e:
                bt.logging.warning(f"Variant results submission failed for {miner_hotkey[:16]}: {e}")

            # Log results and update current-round score
            round_score = self.score_tracker.update(miner_hotkey, combined_final)
            scored_hotkeys.append(miner_hotkey)
            print(f"   Score: {advanced_score:.2f}/100  Round score: {round_score:.4f}", flush=True)

        except Exception as e:
            bt.logging.error(f"Error scoring miner {miner_hotkey[:16]}: {e}")
            print(f"   Error: {str(e)[:100]}", flush=True)
            bt.logging.warning(
                f"Miner {miner_hotkey[:16]}: exception produced no valid local score; leaving for backfill"
            )

    async def _finalize_round_scores(
        self,
        round_id: str,
        scored_hotkeys: list,
        submission_times: dict,
        scoring_deadline=None,
    ) -> bool:
        """Backfill gap miners from platform, record participation, then set weights.

        Order matters:
        1. Wait for scoring window + score grace to close (final-score gate).
        2. Fetch backfill scores for miners not personally covered.
        3. Feed each backfill score into ScoreTracker.update().
        4. Call record_round() ONCE with the complete set (personal + backfill).
        5. Set chain weights from the finalized current-round state.
        """
        # --- Step 1: Wait for scoring window + late-score grace to close ---
        score_grace_seconds = SCORE_GRACE_SECONDS
        finalization_delay_seconds = SCORE_FINALIZATION_DELAY_SECONDS
        if self.platform_client:
            try:
                network_cfg = await self.platform_client.get_network_config()
                # Kept so _scoring_version can read the advertised formula. It
                # is only ever REPLACED on a successful fetch, so a failed one
                # leaves the last good config in place rather than clearing it.
                # Tagged with the round so IM2 can tell this round's config
                # from a last good one left over from an earlier round.
                if isinstance(network_cfg, dict):
                    self._last_network_config = network_cfg
                    self._network_config_round = round_id
                if isinstance(network_cfg, dict):
                    platform_grace = int(
                        network_cfg.get("score_grace_seconds", score_grace_seconds)
                    )
                    platform_delay = int(
                        network_cfg.get(
                            "score_finalization_delay_seconds",
                            finalization_delay_seconds,
                        )
                    )
                    if platform_grace >= 0:
                        score_grace_seconds = max(score_grace_seconds, platform_grace)
                    if platform_delay >= 0:
                        finalization_delay_seconds = max(
                            finalization_delay_seconds, platform_delay
                        )
            except (TypeError, ValueError) as exc:
                bt.logging.warning(
                    f"Invalid platform score-grace config ({exc}); "
                    f"using local defaults grace={score_grace_seconds}s, "
                    f"finalization={finalization_delay_seconds}s"
                )

        if scoring_deadline is not None:
            now = datetime.now(timezone.utc)
            # Same helper as the parse sites, so "naive means UTC" is stated once.
            scoring_deadline = parse_deadline(scoring_deadline)
            final_score_deadline = scoring_deadline + timedelta(
                seconds=score_grace_seconds + finalization_delay_seconds
            )
            wait_secs = (final_score_deadline - now).total_seconds()
            if wait_secs > 0:
                # This is the single-task main loop, so a very large wait must
                # not park the validator. Clamp as _calculate_wait_until_scoring does.
                if wait_secs > MAX_WAIT_SECONDS:
                    bt.logging.error(
                        f"Round {round_id}: scoring deadline implies a "
                        f"{wait_secs:.0f}s wait, beyond the {MAX_WAIT_SECONDS}s "
                        f"ceiling. Clamping to the ceiling "
                        f"(deadline {final_score_deadline.isoformat()})."
                    )
                    wait_secs = MAX_WAIT_SECONDS
                bt.logging.info(
                    f"Round {round_id}: waiting {wait_secs:.0f}s for score grace "
                    f"+ finalization delay before fetching backfill/canonical scores"
                )
                await asyncio.sleep(wait_secs + 5)

        # --- Step 2: Fetch backfill scores from platform ---
        # Build the complete set of hotkeys (valid local scores + backfill)
        # before calling record_round(). Failed local attempts are deliberately
        # excluded so peer scores can fill them.
        all_scored_hotkeys = list(dict.fromkeys(scored_hotkeys))  # deduplicated, ordered

        if self.platform_client:
            try:
                backfill_response = None
                for attempt in range(6):
                    try:
                        backfill_response = await self.platform_client.get_backfill_scores(
                            round_id=round_id,
                            scored_miner_hotkeys=all_scored_hotkeys,
                        )
                        break
                    except PlatformClientError as e:
                        if "Too Early" not in str(e) or attempt >= 5:
                            raise
                        wait_seconds = min(15, 5 * (attempt + 1))
                        bt.logging.info(
                            f"Round {round_id}: platform final-score gate still closed; "
                            f"retrying backfill in {wait_seconds}s"
                        )
                        await asyncio.sleep(wait_seconds)

                backfill_scores = backfill_response.get("backfill_scores", [])
                overlap_deltas = backfill_response.get("overlap_deltas", [])
                unscored = backfill_response.get("unscored_miner_hotkeys", [])

                # --- Step 3: Feed backfill into ScoreTracker ---
                # No scale check on these entries. The round carries the
                # version (rounds.scoring_version, adopted in _adopt_round_pin),
                # so every validator scoring it resolved the same one — there is
                # no mixture to detect.
                for entry in backfill_scores:
                    hk = entry.get("miner_hotkey")
                    combined_final = _valid_round_score(
                        entry.get("combined_final"),
                        label=f"backfill score for {hk[:16] if hk else '?'}...",
                        allow_zero=True,
                    )
                    if combined_final is None:
                        continue
                    if hk and hk not in set(all_scored_hotkeys):
                        self.score_tracker.update(hk, combined_final)
                        all_scored_hotkeys.append(hk)
                        # Capture submitted_at for tiebreaking
                        submitted_at = entry.get("submitted_at")
                        if submitted_at and hk not in submission_times:
                            _ts = parse_submitted_at(submitted_at)
                            submission_times[hk] = _ts if _ts is not None else float("inf")

                        source = entry.get("primary_validator_hotkey", "?")
                        bt.logging.info(
                            f"Backfilled {hk[:16]}...: combined_final={combined_final:.4f} "
                            f"(from {source[:16]}...)"
                        )

                if backfill_scores:
                    bt.logging.info(
                        f"Round {round_id}: backfilled {len(backfill_scores)} miners, "
                        f"{len(unscored)} miners had no score from any validator"
                    )

                # Log overlap integrity warnings
                for delta_entry in overlap_deltas:
                    delta = delta_entry.get("delta")
                    if delta is not None and delta > 0.05:
                        bt.logging.warning(
                            f"Overlap integrity warning: miner {delta_entry.get('miner_hotkey', '')[:16]}... "
                            f"delta={delta:.4f} vs peer {delta_entry.get('peer_validator_hotkey', '')[:16]}..."
                        )

            except PlatformClientError as e:
                bt.logging.error(
                    f"Round {round_id}: backfill fetch failed ({e}). "
                    "Skipping weight submission to avoid validator divergence."
                )
                return False

        # --- Step 4: Record round with COMPLETE hotkey set ---
        # This must happen after backfill so only miners with a valid local or
        # peer score participate in this round's ranking.
        if not all_scored_hotkeys:
            self.score_tracker.round_scores.clear()
            self.score_tracker.last_raw_scores.clear()
            bt.logging.error(
                f"Round {round_id}: no valid local or backfill scores; "
                "skipping weight submission to avoid reusing stale round scores"
            )
            return False

        if all_scored_hotkeys:
            self.score_tracker.record_round(round_id, all_scored_hotkeys)
            bt.logging.info(
                f"Round {round_id}: recorded participation for {len(all_scored_hotkeys)} miners "
                f"({len(scored_hotkeys)} personal + {len(all_scored_hotkeys) - len(scored_hotkeys)} backfill)"
            )

        # --- Step 5: Set chain weights ---
        weights_finalized = await self._set_weights_after_round(round_id, submission_times)
        # IM2 (mechanism 1) runs whatever IM1 returned: its vector does not
        # depend on this round's scores, so a failed IM1 is no reason to skip
        # it. It never decides the round's outcome either -- the return value
        # and the retry below are IM1's alone, exactly as before IM2 existed.
        try:
            await self._set_im2_weights(round_id)
        except Exception as exc:  # noqa: BLE001 - IM2 must never affect IM1
            bt.logging.error(
                f"Round {round_id}: IM2 weight submission raised ({exc}); "
                f"IM1 result unaffected"
            )
        if not weights_finalized:
            bt.logging.error(
                f"Round {round_id}: weight finalization failed; round will be retried"
            )
            return False
        print(f"\n   Round {round_id} scoring complete", flush=True)
        return True

    async def _run_miner_tool(
        self,
        tool_name: str,
        tool_config: dict,
        bam_path: Path,
        ref_path: Path,
        output_vcf_path: Path,
        region: str
    ) -> dict:
        """Run a miner's variant calling tool via templates."""
        try:
            # Deprecated tools stay runnable: submissions made before the cutover
            # must remain scorable. Log so late arrivals stay visible.
            if tool_name in DEPRECATED_TEMPLATES:
                bt.logging.warning(
                    f"Scoring submission with deprecated tool '{tool_name}': "
                    f"{DEPRECATED_TEMPLATES[tool_name]}"
                )

            # Load the template for this tool
            template = load_template(tool_name)

            # Merge miner's config with validator's infrastructure settings
            # SECURITY: Whitelist only the keys templates actually use
            # Reject everything else — prevents unknown param injection
            ALLOWED_CONFIG_KEYS = {
                "tool", "version",
                "gatk_options", "deepvariant_options",
                "freebayes_options", "bcftools_options",
            }
            sanitized_config = {k: v for k, v in tool_config.items()
                                if k in ALLOWED_CONFIG_KEYS}

            # Per-job thread/memory come from auto_scoring_config (set in __init__);
            # SCORING_THREADS / SCORING_MEMORY_GB env vars override there.
            config = {
                **sanitized_config,  # Miner's quality params FIRST
                "timeout": VALIDATOR_VARIANT_CALLING_TIMEOUT_SECONDS,
                "threads": self._scoring_cfg["threads_per_job"],
                "memory_gb": self._scoring_cfg["mem_per_job_gb"],
                "ref_build": "GRCh38",  # Standard reference build
            }

            # Run variant calling off the event loop. asyncio.to_thread carries
            # the job's round into the worker thread; run_in_executor does not.
            result = await asyncio.to_thread(
                template.variant_call,
                bam_path=bam_path,
                reference_path=ref_path,
                output_vcf_path=output_vcf_path,
                region=region,
                config=config,
            )

            return result

        except ValueError as e:
            return {"success": False, "variant_count": 0, "error": f"Unknown tool: {tool_name}"}
        except Exception as e:
            return {"success": False, "variant_count": 0, "error": str(e)}

    async def _submit_miner_score(
        self,
        round_id: str,
        miner_hotkey: str,
        metrics: dict,
        validation_runtime: float,
        advanced_score: float,
        combined_final: float,
        output_vcf_s3_key: str = None,
        output_vcf_sha256: str = None,
        happy_output_s3_key: str = None,
        scoring_version: str = None,
    ):
        """Submit scoring results to platform.

        Submits the already-computed v2 consensus score so platform history,
        backfill, and on-chain ranking use exactly the same value.

        Returns:
            Dict with score_id on success, None on failure.
        """
        def _json_safe_float(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(number):
                return None
            return number

        def _build_advanced_metrics_payload(
            source_metrics: dict,
            advanced_score: float,
            combined_final: float,
            snp_final: float,
            indel_final: float,
        ) -> dict:
            payload = {
                # The scorer that ACTUALLY ran. Hardcoding a name mislabels
                # every v1 score as v2, and the label is what a reader uses to
                # tell two incomparable scales apart.
                "scorer": scoring_version_util.scorer_name(scoring_version),
                "score_schema_version": SCORE_SCHEMA_VERSION,
                "scoring_status": "scored",
                "advanced_score": advanced_score,
                "combined_final": combined_final,
                "snp_final": snp_final,
                "indel_final": indel_final,
            }

            for key, value in (source_metrics or {}).items():
                number = _json_safe_float(value)
                if number is not None:
                    payload[key] = number

            # Keep the canonical aliases explicit even if source_metrics had
            # missing or non-finite values.
            payload["advanced_score"] = advanced_score
            payload["combined_final"] = combined_final
            payload["snp_final"] = snp_final
            payload["indel_final"] = indel_final
            return payload

        try:
            if metrics is None:
                bt.logging.warning(
                    f"No score submitted for {miner_hotkey[:16]}: metrics missing"
                )
                return None
            else:
                try:
                    advanced_score = float(advanced_score)
                except (TypeError, ValueError):
                    return None
                if not math.isfinite(advanced_score) or not 0.0 <= advanced_score <= 100.0:
                    return None
                combined_final = _valid_round_score(
                    combined_final,
                    label=f"platform submission for {miner_hotkey[:16]}...",
                    allow_zero=True,
                )
                if combined_final is None:
                    return None
                if not math.isclose(
                    combined_final,
                    advanced_score / 100.0,
                    rel_tol=0.0,
                    abs_tol=1e-12,
                ):
                    bt.logging.error(
                        f"No score submitted for {miner_hotkey[:16]}: v2 score "
                        "and combined_final disagree"
                    )
                    return None
                if _is_zero_input_advanced_fingerprint(metrics, combined_final):
                    bt.logging.warning(
                        f"No score submitted for {miner_hotkey[:16]}: "
                        "AdvancedScorer all-zero-input fingerprint"
                    )
                    return None
                snp_final = metrics.get("f1_snp", 0.0)
                indel_final = metrics.get("f1_indel", 0.0)

                bt.logging.info(
                    f"Platform score ({scoring_version_util.scorer_name(scoring_version)}): "
                    f"combined_final={combined_final:.4f}, "
                    f"snp_final={snp_final:.4f}, indel_final={indel_final:.4f}"
                )

                result = await self.platform_client.submit_score(
                    scoring_version=scoring_version,
                    round_id=round_id,
                    miner_hotkey=miner_hotkey,
                    snp_f1=metrics.get("f1_snp"),
                    snp_precision=metrics.get("precision_snp"),
                    snp_recall=metrics.get("recall_snp"),
                    snp_tp=metrics.get("tp_snp"),
                    snp_fp=metrics.get("fp_snp"),
                    snp_fn=metrics.get("fn_snp"),
                    indel_f1=metrics.get("f1_indel"),
                    indel_precision=metrics.get("precision_indel"),
                    indel_recall=metrics.get("recall_indel"),
                    indel_tp=metrics.get("tp_indel"),
                    indel_fp=metrics.get("fp_indel"),
                    indel_fn=metrics.get("fn_indel"),
                    ti_tv_ratio=metrics.get("titv_query_snp"),
                    het_hom_ratio=metrics.get("hethom_query_snp"),
                    additional_metrics=_build_advanced_metrics_payload(
                        metrics,
                        advanced_score,
                        combined_final,
                        snp_final,
                        indel_final,
                    ),
                    validation_runtime_seconds=validation_runtime,
                    output_vcf_s3_key=output_vcf_s3_key,
                    output_vcf_sha256=output_vcf_sha256,
                    happy_output_s3_key=happy_output_s3_key,
                )
            bt.logging.info(f"Score submitted for {miner_hotkey[:16]}...")
            return result
        except Exception as e:
            if self.is_registered:
                bt.logging.warning(f"Failed to submit score for {miner_hotkey[:16]}: {e}")
            return None

    async def _set_weights_after_round(self, round_id: str, submission_times: dict = None) -> bool:
        """Compute weight distribution, set on chain (if registered), and POST history to platform.

        Platform submission happens regardless of chain registration so the
        public dashboard reflects what each validator would have set even when
        running unregistered (preprod, demo). Chain set_weights still requires
        registration.
        """
        try:
            # Compute weights over the miners finalized for this round.
            tracked_miners = list(self.score_tracker.round_scores.keys())
            if not tracked_miners:
                bt.logging.info("No miners scored — skipping weight assignment")
                return False

            # Refresh the participation window from the platform right before
            # weighting so eligibility never rides on stale in-memory state.
            # Best-effort: on failure keep the in-memory window.
            try:
                _state = await self.platform_client.get_validator_state()
                if self.score_tracker.refresh_participation_window(_state.get("round_history", [])):
                    # Re-count this just-finalized round in case the snapshot predates it.
                    self.score_tracker.record_round(round_id, tracked_miners)
                    _eligible_n = sum(
                        1 for hk in tracked_miners if self.score_tracker.is_eligible(hk)
                    )
                    bt.logging.info(
                        f"Eligibility refreshed from platform: "
                        f"{_eligible_n}/{len(tracked_miners)} current-round miners eligible"
                    )
            except Exception as e:
                bt.logging.warning(f"Participation refresh failed (using in-memory window): {e}")

            # Network reward params are authoritative. If the platform cannot
            # provide a complete policy, fail closed instead of silently using
            # stale local defaults.
            network_cfg = await self.platform_client.get_network_config()
            if isinstance(network_cfg, dict):
                self._last_network_config = network_cfg
                self._network_config_round = round_id  # read by _set_im2_weights
            required_policy_fields = {
                "burn_rate",
                "burn_uid",
                "winner_weight",
                "dust_top_n",
                "dust_decay",
            }
            if not network_cfg:
                bt.logging.error(
                    "Network reward config unavailable — skipping weight "
                    "submission to avoid stale reward policy"
                )
                return False
            if not isinstance(network_cfg, dict):
                bt.logging.error(
                    f"Network reward config has invalid shape: {network_cfg!r} — "
                    "skipping weight submission"
                )
                return False
            missing_policy_fields = sorted(required_policy_fields - set(network_cfg))
            if missing_policy_fields:
                bt.logging.error(
                    "Network reward config missing required fields "
                    f"{missing_policy_fields} — skipping weight submission"
                )
                return False
            try:
                burn_rate = float(network_cfg["burn_rate"])
                burn_uid = int(network_cfg["burn_uid"])
                winner_weight = float(network_cfg["winner_weight"])
                dust_top_n = int(network_cfg["dust_top_n"])
                dust_decay = float(network_cfg["dust_decay"])
                canonical_min_validator_count = int(
                    network_cfg.get(
                        "canonical_min_validator_count",
                        CANONICAL_MIN_VALIDATOR_COUNT,
                    )
                )
                canonical_min_validator_stake = float(
                    network_cfg.get(
                        "canonical_min_validator_stake",
                        CANONICAL_MIN_VALIDATOR_STAKE,
                    )
                )
            except (TypeError, ValueError) as exc:
                bt.logging.error(
                    f"Invalid network reward config {network_cfg}: {exc} — "
                    "skipping weight submission"
                )
                return False

            miner_budget = 1.0 - burn_rate
            if not 0.0 <= burn_rate <= 1.0:
                bt.logging.error(f"Invalid burn_rate={burn_rate} — skipping weight submission")
                return False
            if burn_uid < 0:
                bt.logging.error(f"Invalid burn_uid={burn_uid} — skipping weight submission")
                return False
            if not 0.0 <= winner_weight <= miner_budget:
                bt.logging.error(
                    f"Invalid winner_weight={winner_weight} for "
                    f"miner_budget={miner_budget} — skipping weight submission"
                )
                return False
            if dust_top_n < 1:
                bt.logging.error(f"Invalid dust_top_n={dust_top_n} — skipping weight submission")
                return False
            # Same bounds weight_tracking enforces. Rejecting here names the
            # value; letting it through surfaces as a generic round failure.
            if not math.isfinite(dust_decay) or not 0.0 <= dust_decay <= 1.0:
                bt.logging.error(f"Invalid dust_decay={dust_decay} — skipping weight submission")
                return False
            if canonical_min_validator_count < 1:
                bt.logging.error(
                    f"Invalid canonical_min_validator_count={canonical_min_validator_count} "
                    "— skipping weight submission"
                )
                return False
            if canonical_min_validator_stake < 0.0:
                bt.logging.error(
                    f"Invalid canonical_min_validator_stake={canonical_min_validator_stake} "
                    "— skipping weight submission"
                )
                return False

            # ONE immutable chain snapshot for everything that follows. UIDs,
            # permits, the burn target and coldkey ownership must all describe
            # the same block: a refresh partway through would leave the weight
            # vector addressing UIDs from one view of the chain and ownership
            # from another, and a UID that changed hands in between would be
            # paid to the wrong hotkey.
            snapshot = await self._chain_snapshot(
                need_owners=_reward_normalization_enabled(network_cfg)
            )

            if len(snapshot["hotkeys"]) <= burn_uid:
                bt.logging.error(
                    f"Burn UID {burn_uid} unavailable in metagraph — skipping "
                    "weight submission to avoid renormalizing miner weights"
                )
                return False

            burn_hotkey = snapshot["hotkeys"][burn_uid]

            # Build current chain recipient map before ranking. ScoreTracker can
            # contain current-round hotkeys that have since deregistered or become
            # validators; those must not be eligible for winner/dust selection.
            # Burn hotkey is always included so any unallocated remainder can be
            # submitted explicitly instead of relying on SDK normalization.
            hotkey_to_uid = {}
            for uid in range(len(snapshot["hotkeys"])):
                hk = snapshot["hotkeys"][uid]
                if hk == burn_hotkey:
                    hotkey_to_uid[hk] = uid
                    continue
                if uid == self.my_subnet_uid:
                    continue
                if snapshot["permits"][uid]:
                    continue
                hotkey_to_uid[hk] = uid

            chain_eligible_tracked_miners = [
                hk
                for hk in tracked_miners
                if hk in hotkey_to_uid and hk != burn_hotkey
            ]
            dropped_tracked = [
                hk
                for hk in tracked_miners
                if hk not in chain_eligible_tracked_miners and hk != burn_hotkey
            ]
            positive_dropped = [
                hk
                for hk in dropped_tracked
                if self.score_tracker.round_scores.get(hk, 0.0) > 0
            ]
            if positive_dropped:
                sample = ", ".join(hk[:16] for hk in positive_dropped[:5])
                bt.logging.warning(
                    f"Excluding {len(positive_dropped)} tracked hotkey(s) from "
                    f"round ranking because they are not current chain miner "
                    f"recipients (sample: {sample})"
                )

            reward_candidates = list(chain_eligible_tracked_miners)
            reward_submission_times = dict(submission_times or {})
            reward_ranking_scores = None
            represented_by: Dict[str, str] = {}

            # One reward-eligible representative per coldkey. Ownership comes
            # from the metagraph this validator already syncs, or the platform's
            # cached map when it cannot read one -- the mapping is stable, so
            # either is correct.
            if _reward_normalization_enabled(network_cfg):
                _ranks = self.score_tracker.get_rankings(
                    reward_candidates, reward_submission_times, reward_ranking_scores
                )
                # Only hotkeys that can occupy a rank slot compete for the one
                # place; the rest are still reported, they simply earn nothing.
                _ranked = [hk for hk, r in sorted(
                    ((hk, r) for hk, r in _ranks.items() if r is not None),
                    key=lambda kv: kv[1],
                )]
                _unranked = [hk for hk, r in _ranks.items() if r is None]
                # From the SAME snapshot the UID map came from. Empty when the
                # sync failed, in which case nobody is dropped.
                _owners = snapshot["owners"]
                if _owners:
                    _kept, represented_by = reward_normalization.one_per_owner(
                        _ranked, _owners
                    )
                    if represented_by:
                        bt.logging.info(
                            f"One reward per coldkey: {len(_kept)} of "
                            f"{len(_ranked)} ranked hotkeys keep a slot; "
                            f"{len(represented_by)} share a coldkey with "
                            f"a better-ranked hotkey"
                        )
                    reward_candidates = _kept + _unranked
                else:
                    bt.logging.error(
                        "One-reward-per-coldkey is enabled but the chain "
                        "snapshot carried no ownership; ranking every hotkey "
                        "rather than dropping any on a view we could not refresh"
                    )
            canonical_ranking = None
            canonical_needed = self.score_tracker.needs_canonical_tiebreak(
                reward_candidates,
                reward_submission_times,
                ranking_scores=reward_ranking_scores,
            )
            if canonical_needed:
                # Fetch a round-pinned canonical ranking for close-call winner
                # selection. If the ranking is unavailable or below quorum,
                # skip this weight update rather than submitting a local-only
                # close-call winner. Passing round_id avoids sampling different
                # "latest completed" rounds during the scheduler's
                # status-promotion interval.
                canonical_response = await self.platform_client.get_canonical_ranking(
                    round_id=round_id,
                    # Platform caps this at 50 (CanonicalRankingRequest);
                    # anything higher is a 422 and the ranking is lost.
                    top_n=min(50, max(10, len(chain_eligible_tracked_miners))),
                )
                canonical_ranking = []
                canonical_parse_failed = False
                canonical_low_coverage = False
                if canonical_response is None:
                    # Transport errors and unavailable responses are handled
                    # below by skipping this weight update.
                    pass
                elif not isinstance(canonical_response, dict):
                    canonical_parse_failed = True
                else:
                    # No scale check: a ranking built for this round was built
                    # on the version the round pins.
                    ranking = canonical_response.get("ranking")
                    if not isinstance(ranking, list):
                        canonical_parse_failed = True
                    elif not ranking:
                        canonical_low_coverage = True
                    else:
                        v_count = canonical_response.get("validator_count", 0)
                        stake_total = canonical_response.get(
                            "total_stake_considered", 0.0
                        )
                        min_total_stake = (
                            canonical_min_validator_count
                            * canonical_min_validator_stake
                        )
                        if not isinstance(v_count, int) or v_count < canonical_min_validator_count:
                            canonical_low_coverage = True
                        elif not isinstance(stake_total, (int, float)) or stake_total < min_total_stake:
                            canonical_low_coverage = True
                        else:
                            for entry in ranking:
                                if not isinstance(entry, dict):
                                    canonical_parse_failed = True
                                    break
                                raw = entry.get("miner_hotkey")
                                if not isinstance(raw, str):
                                    canonical_parse_failed = True
                                    break
                                # Trim accidental whitespace without changing
                                # ss58 casing.
                                candidate = raw.strip()
                                if not candidate:
                                    canonical_parse_failed = True
                                    break

                                # Keep a validator-side quorum check for
                                # rolling upgrades and skip only the affected
                                # entry.
                                entry_count = entry.get("validator_count", 0)
                                if (
                                    not isinstance(entry_count, int)
                                    or entry_count < canonical_min_validator_count
                                ):
                                    continue
                                canonical_ranking.append(candidate)

                            if not canonical_parse_failed and not canonical_ranking:
                                # No ranked miner met the validator-side quorum.
                                canonical_low_coverage = True

                # A tie is a legitimate outcome: two miners can genuinely
                # produce the same score, and that is exactly when this path
                # runs. Refusing to submit weights would mean nobody is paid for
                # the round at all -- the miners did the work, and the emission
                # for that round is simply lost.
                #
                # So an unusable canonical DEGRADES to the local ordering rather
                # than voiding the round. The local rule is deterministic and
                # identical on every validator: score, then earliest submission
                # time, then hotkey as a unique last resort. Two validators can
                # still disagree if their subsets scored differently, and Yuma
                # resolves that -- which it cannot do when nobody submits
                # anything.
                canonical_unusable_reason = None
                if canonical_parse_failed:
                    canonical_unusable_reason = (
                        f"malformed response "
                        f"(shape={type(canonical_response).__name__})"
                    )
                elif canonical_low_coverage:
                    canonical_unusable_reason = (
                        f"insufficient coverage "
                        f"(validators="
                        f"{(canonical_response or {}).get('validator_count')}, "
                        f"stake="
                        f"{(canonical_response or {}).get('total_stake_considered')}; "
                        f"min={canonical_min_validator_count} validators / "
                        f"{canonical_min_validator_stake} TAO each)"
                    )

                if canonical_unusable_reason:
                    canonical_ranking = None
                    bt.logging.warning(
                        f"Round {round_id}: canonical tiebreak unusable "
                        f"({canonical_unusable_reason}). Breaking the tie "
                        f"locally on score, submission time and hotkey instead "
                        f"of skipping the round -- a tie is a real outcome and "
                        f"someone still has to be paid."
                    )
                elif canonical_ranking:
                    bt.logging.info(
                        f"Canonical ranking top={canonical_ranking[0][:16]}... "
                        f"({len(canonical_ranking)} candidates) for "
                        f"round {round_id} "
                        f"(coverage: {canonical_response.get('validator_count')} "
                        f"validators, "
                        f"{canonical_response.get('total_stake_considered'):.0f} TAO)"
                    )
                    local_eligible_positive = {
                        hk
                        for hk in reward_candidates
                        if self.score_tracker.is_eligible(hk)
                        and (
                            reward_ranking_scores.get(hk, 0.0)
                            if reward_ranking_scores is not None
                            else self.score_tracker.round_scores.get(hk, 0.0)
                        ) > 0
                    }
                    if not any(hk in local_eligible_positive for hk in canonical_ranking):
                        # The canonical names nobody this validator scored
                        # positively. Its ordering cannot be applied, but the
                        # local candidates are still real and still tied, so
                        # they are ranked locally rather than left unpaid.
                        canonical_ranking = None
                        bt.logging.warning(
                            f"Round {round_id}: canonical ranking names no "
                            f"candidate this validator scored positively; "
                            f"breaking the tie locally rather than skipping "
                            f"the round."
                        )
                else:
                    # Unreachable platform, empty ranking, or nothing that met
                    # quorum. The tie is still real and the miners still did
                    # the work; a round that pays nobody is a worse answer than
                    # a round where validators may order a close call slightly
                    # differently and Yuma reconciles it.
                    canonical_ranking = None
                    bt.logging.warning(
                        f"Round {round_id}: no usable canonical ranking. "
                        f"Breaking the tie locally on score, submission time "
                        f"and hotkey."
                    )

            candidate_weights = self.score_tracker.get_winner_heavy_pruning_dust_weights(
                reward_candidates,
                reward_submission_times,
                burn_rate=burn_rate,
                winner_weight=winner_weight,
                dust_top_n=dust_top_n,
                dust_decay=dust_decay,
                canonical_ranking=canonical_ranking or None,
                ranking_scores=reward_ranking_scores,
            )
            # Keep every chain-eligible tracked miner in telemetry with an
            # explicit zero.  Only normalized candidates may receive reward.
            weights = {
                hk: candidate_weights.get(hk, 0.0)
                for hk in chain_eligible_tracked_miners
            }

            burn_weight = max(0.0, 1.0 - sum(weights.values()))
            weights[burn_hotkey] = weights.get(burn_hotkey, 0.0) + burn_weight
            bt.logging.info(
                f"burn {burn_weight * 100:.2f}% -> uid {burn_uid} "
                f"({burn_hotkey[:12]}...), winner={winner_weight:.4f}, "
                f"dust_top_n={dust_top_n}, dust_decay={dust_decay:.2f}"
            )

            # Log weight distribution (mode-aware)
            stats = self.score_tracker.get_stats()
            recipients = [hk for hk, w in weights.items() if w > 0]
            mode_label = "round-only winner-heavy + pruning dust"
            if represented_by:
                mode_label += " + one reward per coldkey"
            print(f"\n   Weight distribution ({mode_label}):", flush=True)
            print(f"   Eligible current-round miners: {stats['eligible_count']}/{len(tracked_miners)}", flush=True)
            if recipients:
                for r_hk in recipients:
                    r_w = weights[r_hk]
                    r_score = (
                        reward_ranking_scores.get(r_hk, 0.0)
                        if reward_ranking_scores is not None
                        else self.score_tracker.round_scores.get(r_hk, 0.0)
                    )
                    print(f"   {r_hk[:16]}... score={r_score:.4f} weight={r_w:.6f}", flush=True)
            else:
                print(f"   No recipients — weights submission skipped (fail-closed)", flush=True)

            # POST weight history to platform (always — telemetry for the dashboard)
            try:
                validator_hotkey = self.wallet.hotkey.ss58_address
                # Same population and tiebreak order the weights were computed
                # from, or the reported ranks contradict the weights set on chain.
                entries = self.score_tracker.build_weight_history(
                    round_id, validator_hotkey, chain_eligible_tracked_miners, weights,
                    submission_times=reward_submission_times,
                    ranking_hotkeys=reward_candidates,
                    ranking_scores=reward_ranking_scores,
                )
                await self.platform_client.submit_weight_history(
                    round_id=round_id,
                    validator_hotkey=validator_hotkey,
                    entries=entries,
                )
                bt.logging.info(f"Weight history submitted to platform for round {round_id}")
            except Exception as e:
                # Telemetry only — a failed dashboard POST must never prevent the
                # on-chain weight submission below.
                bt.logging.error(
                    f"Failed to POST weight history (telemetry only, continuing "
                    f"to on-chain weight submission): {e}"
                )

            # Set weights on chain — only if this validator is registered. Skip in
            # preprod/demo mode but still keep the platform submission above.
            if not self.is_registered:
                bt.logging.info("Skipping on-chain set_weights — not registered (demo mode)")
                return True

            chain_weights = {hk: w for hk, w in weights.items() if hk in hotkey_to_uid}
            if not chain_weights:
                bt.logging.warning("No tracked miners on chain — skipping chain set_weights")
                return False

            chain_total = sum(chain_weights.values())
            missing_weight = 1.0 - chain_total
            if missing_weight > 1e-12:
                chain_weights[burn_hotkey] = (
                    chain_weights.get(burn_hotkey, 0.0) + missing_weight
                )
                bt.logging.warning(
                    f"Added post-filter remainder {missing_weight:.8f} to burn "
                    f"uid {burn_uid} before chain submission"
                )
            elif missing_weight < -1e-6:
                bt.logging.error(
                    f"Chain weight vector exceeds 1.0 by {-missing_weight:.8f} "
                    "— skipping weight submission"
                )
                return False

            loop = asyncio.get_running_loop()
            chain_success = await loop.run_in_executor(
                None,
                self.set_weights,
                chain_weights,
                hotkey_to_uid,
            )
            if not chain_success:
                bt.logging.error(f"Round {round_id}: chain set_weights failed")
                return False
            return True

        except Exception as e:
            bt.logging.error(f"Error in _set_weights_after_round: {e}")
            bt.logging.error(traceback.format_exc())
            return False

    async def _set_im2_weights(self, round_id: str) -> bool:
        """Set the IM2 (mechanism 1) vector: 100% to the app miners' treasury.

        The treasury and burn UID come from ``im2_weights.resolve_im2_target``
        on this round's network config: the platform's
        ``incentive_mechanisms`` block when it publishes one (authoritative,
        including when it says burn), else the pre-IM2 top-level
        ``app_miners_treasury_hotkey``, else the code default. The treasury is
        the UID currently holding that hotkey. When none is resolved, it is not
        registered on the subnet, or it is this validator, the whole vector
        goes to the UID holding the subnet owner's hotkey, taken from the same
        metagraph sync as the UID list; a configured burn UID is never trusted,
        because weight on any UID the owner does not control would pay that
        account. One submission attempt per round: a retry could reuse a UID
        that changed hands. See
        utils.im2_weights for the rules.

        Only mechanisms 0 (IM1, elsewhere) and 1 (here) are handled. A chain
        running more logs a warning and gets nothing for the others.

        Independent of IM1 by construction: it reads no scores, posts no
        telemetry (the platform has no IM2 history API), and submits on its own
        mechanism with its own rate-limit slot. Returns whether the vector was
        submitted; never raises, so the caller's IM1 outcome cannot be changed
        by anything here.

        Skips, returning False, when:

        * this validator is not registered (demo mode);
        * the chain does not run mechanism 1 yet (the count is below 2 or
          unreadable: submitting to a mechanism that does not exist is
          rejected, and the pool reports it as a rate limit);
        * mechanism 1 was set less than the weights rate limit ago, or reading
          that raised or timed out (a value the SDK cannot provide, None, is
          left to the chain instead). The vector does not depend on the round,
          so the one set then stands; _set_weights_direct would instead sleep
          up to 2 min per retry inside this round's finalization, and a
          100-block limit outlasts every retry anyway;
        * the metagraph sync failed. A UID taken from the last good view may
          have changed hands since -- SN107 is full, so a deregistered
          treasury's UID goes straight to a new miner -- and paying it is the
          opposite of the burn asked for. Skipping keeps the previous vector,
          which the chain masks for any UID registered after it was set;
        * a burn is needed but the synced metagraph carries no subnet owner
          hotkey, or it is not among the UIDs (paying a registered treasury does not need it).
        """
        try:
            if not getattr(self, "is_registered", False):
                bt.logging.info("IM2: skipping on-chain set_weights — not registered (demo mode)")
                return False

            netuid = self.config.netuid
            try:
                mechanism_count = await asyncio.wait_for(
                    asyncio.to_thread(bt_compat.get_mechanism_count, self.subtensor, netuid),
                    timeout=OWNER_SYNC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                bt.logging.warning(
                    f"IM2: mechanism count read timed out after "
                    f"{OWNER_SYNC_TIMEOUT_SECONDS}s — skipping IM2"
                )
                return False
            if mechanism_count is None:
                bt.logging.info(
                    "IM2 not live on chain: this SDK cannot read the mechanism "
                    "count — skipping IM2"
                )
                return False
            if int(mechanism_count) <= im2_weights.IM2_MECHID:
                bt.logging.info(
                    f"IM2 not live on chain: netuid {netuid} runs "
                    f"{mechanism_count} mechanism(s) — skipping IM2"
                )
                return False
            if int(mechanism_count) > im2_weights.IM2_MECHID + 1:
                # Logged, never acted on: there is no policy for them, and
                # nothing is submitted for any mechanism id above 1.
                bt.logging.warning(
                    f"netuid {netuid} runs {mechanism_count} mechanisms; "
                    f"mechanisms >= {im2_weights.IM2_MECHID + 1} are not handled "
                    f"by this validator and get no weights from it"
                )

            # Mechanism 1's own rate limit, checked here so a recent IM2 is a
            # quick skip rather than _set_weights_direct's sleeping retries
            # (see the docstring). Both reads are per mechanism / subnet-wide
            # exactly as _set_weights_direct makes them; None (unknown) leaves
            # the limit to the chain, as it does there.
            def _read_mechanism_rate_limit():
                return (
                    bt_compat.blocks_since_last_update(
                        self.subtensor,
                        netuid=netuid,
                        uid=self.my_subnet_uid,
                        mechid=im2_weights.IM2_MECHID,
                    ),
                    bt_compat.weights_rate_limit(self.subtensor, netuid=netuid),
                )

            try:
                blocks_since_last, rate_limit = await asyncio.wait_for(
                    asyncio.to_thread(_read_mechanism_rate_limit),
                    timeout=OWNER_SYNC_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                bt.logging.warning(
                    f"IM2: mechanism-1 rate-limit read timed out after "
                    f"{OWNER_SYNC_TIMEOUT_SECONDS}s — skipping IM2"
                )
                return False
            except Exception as exc:  # noqa: BLE001 - skip rather than sleep on it
                bt.logging.warning(
                    f"IM2: could not read the mechanism-1 rate limit "
                    f"({type(exc).__name__}: {exc}) — skipping IM2"
                )
                return False
            if (
                blocks_since_last is not None
                and rate_limit is not None
                and blocks_since_last < rate_limit
            ):
                bt.logging.info(
                    f"IM2: mechanism 1 was set {blocks_since_last} blocks ago "
                    f"(rate limit {rate_limit}); the vector set then stands this round"
                )
                return False

            # This round's config: finalization tags the cache with the round
            # it fetched it for, so a cache from an earlier round is never
            # used. get_network_config returns None while the platform is down,
            # and a treasury cached rounds ago may since have been rotated or
            # cleared to force a burn. With no config this round, the code
            # default applies.
            network_cfg = getattr(self, "_last_network_config", None)
            if not (
                isinstance(network_cfg, dict)
                and getattr(self, "_network_config_round", None) == round_id
            ):
                network_cfg = None
                fetched = None
                platform_client = getattr(self, "platform_client", None)
                if platform_client is not None:
                    try:
                        fetched = await platform_client.get_network_config()
                    except Exception as exc:  # noqa: BLE001 - default applies
                        bt.logging.debug(f"IM2: network config fetch raised: {exc}")
                if isinstance(fetched, dict):
                    network_cfg = fetched
                    self._last_network_config = fetched
                    self._network_config_round = round_id
                else:
                    bt.logging.warning(
                        "IM2: network config unavailable this round; using the "
                        "code default treasury hotkey"
                    )
            # An incentive_mechanisms block is authoritative, burns included;
            # the code default only stands in for a pre-IM2 platform or no
            # config this round. The default is read here, at call time.
            target = im2_weights.resolve_im2_target(
                network_cfg, default=im2_weights.DEFAULT_APP_MINERS_TREASURY_HOTKEY
            )

            # Fresh hotkeys: the treasury may have deregistered or re-registered
            # at another UID since the last sync, and the UID must index the
            # same view the vector is submitted against. A failed sync leaves
            # only the last good view, so nothing is resolved from it.
            snapshot = await self._chain_snapshot(need_owners=False)
            if not snapshot.get("synced"):
                bt.logging.warning(
                    "IM2: metagraph sync failed — skipping IM2 this round rather "
                    "than resolve the treasury UID from a stale view"
                )
                return False
            hotkeys = list(snapshot.get("hotkeys") or [])
            own_hotkey = getattr(getattr(self, "wallet", None), "hotkey", None)
            own_hotkey = getattr(own_hotkey, "ss58_address", None)
            own_uid = (
                hotkeys.index(own_hotkey)
                if own_hotkey is not None and own_hotkey in hotkeys
                else getattr(self, "my_subnet_uid", None)
            )

            # A burn must go to the subnet owner's hotkey: the chain burns
            # incentive only on keys the owner controls, so weight on any other
            # UID would pay that account. The owner hotkey comes from the same
            # metagraph sync as the UID list -- a separate read would leave a
            # window in which the UIDs could change hands -- and is never taken
            # from config; a platform burn_uid that points elsewhere is ignored.
            # Paying the treasury does not need it, so its absence only blocks
            # a burn.
            owner_hotkey = snapshot.get("owner_hotkey")
            burn_uid = im2_weights.resolve_burn_uid(hotkeys, owner_hotkey)

            plan = im2_weights.build_im2_plan(
                hotkeys,
                target.treasury_hotkey,
                own_uid=own_uid,
                burn_uid=burn_uid if burn_uid is not None else im2_weights.IM2_BURN_UID,
            )
            if plan is None or (plan.target == "burn" and burn_uid is None):
                bt.logging.error(
                    "IM2: no verified burn recipient (subnet owner hotkey not "
                    "found in the metagraph) — skipping IM2 this round rather "
                    "than weight an unverified UID"
                )
                return False
            if plan.target == "burn" and target.burn_uid != burn_uid:
                bt.logging.warning(
                    f"IM2: ignoring burn uid {target.burn_uid} from {target.source}: "
                    f"not the subnet owner's UID; burning to uid {burn_uid}"
                )
            if plan.target == "treasury":
                bt.logging.info(
                    f"IM2: 100% -> uid {plan.uids[0]} "
                    f"(treasury {plan.treasury_hotkey[:12]}...) [{target.source}]"
                )
            else:
                # A warning: a burn withholds this validator's whole IM2 share.
                # The source says whether the platform asked for it or the
                # treasury could not be found.
                named = (
                    f", treasury {plan.treasury_hotkey[:12]}..."
                    if plan.treasury_hotkey
                    else ""
                )
                bt.logging.warning(
                    f"IM2: burn 100% -> uid {plan.uids[0]} ({plan.reason}{named}) "
                    f"[{target.source}]"
                )

            loop = asyncio.get_running_loop()
            submitted = await loop.run_in_executor(
                None,
                self._set_weights_direct,
                np.array(plan.uids, dtype=np.int64),
                np.array(plan.weights, dtype=np.float32),
                0,
                # One attempt per round. The UID was resolved once above, and a
                # retry after backoff could weight a UID that changed hands in
                # between; the next round resolves the recipient afresh.
                0,
                im2_weights.IM2_MECHID,
            )
            if not submitted:
                bt.logging.error(f"Round {round_id}: IM2 chain set_weights failed")
                return False
            bt.logging.info(f"Round {round_id}: IM2 weights submitted")
            return True

        except Exception as e:  # noqa: BLE001 - IM2 must never raise into IM1
            bt.logging.error(f"Error in _set_im2_weights: {type(e).__name__}: {e}")
            bt.logging.debug(traceback.format_exc())
            return False

    def set_weights(self, weights_by_hotkey: dict = None, hotkey_to_uid: dict = None, retry_count: int = 0):
        """Set weights on the blockchain.

        Args:
            weights_by_hotkey: Dict of {hotkey: weight} from the validator
                              weight policy. Required.
            hotkey_to_uid: Dict of {hotkey: uid} mapping.
                          If None, builds from metagraph.
            retry_count: Number of retry attempts.
        """
        try:
            # Build mappings if not provided
            if hotkey_to_uid is None:
                hotkey_to_uid = {}
                miner_hotkeys = []
                for uid in range(len(self.metagraph.hotkeys)):
                    if uid == self.my_subnet_uid:
                        continue
                    if self.metagraph.validator_permit[uid]:
                        continue
                    hk = self.metagraph.hotkeys[uid]
                    hotkey_to_uid[hk] = uid
                    miner_hotkeys.append(hk)
            else:
                miner_hotkeys = list(hotkey_to_uid.keys())

            if weights_by_hotkey is None:
                bt.logging.error(
                    "No explicit weights supplied to set_weights — skipping "
                    "rather than computing a legacy policy"
                )
                return False

            if not miner_hotkeys:
                bt.logging.warning("No miners found to set weights on")
                return False

            # Convert to UID-indexed arrays for Bittensor SDK
            miner_uids = []
            miner_weights = []
            for hk in miner_hotkeys:
                uid = hotkey_to_uid[hk]
                miner_uids.append(uid)
                miner_weights.append(weights_by_hotkey.get(hk, 0.0))

            # Validate exact policy vector. Do not silently renormalize a
            # partial vector because that changes burn/winner/dust ratios.
            total = sum(miner_weights)
            if total <= 0:
                # Fail closed — never silently distribute equal weights.
                # Zero-sum weights indicate a scoring failure or no current-round
                # miners with positive scores. Submitting equal weights would leak emissions.
                bt.logging.error(
                    "WEIGHT SAFETY: all computed weights are zero — skipping "
                    "weight submission to prevent unintended equal distribution. "
                    "This may indicate a scoring failure or all miners having zero round scores."
                )
                return False
            if abs(total - 1.0) > 1e-6:
                bt.logging.error(
                    f"WEIGHT SAFETY: explicit weights sum to {total:.8f}, "
                    "expected 1.0 — skipping rather than renormalizing"
                )
                return False
            miner_weights = [w / total for w in miner_weights]

            # Pass numpy arrays here, not torch tensors.
            uids_array = np.array(miner_uids, dtype=np.int64)
            weights_array = np.array(miner_weights, dtype=np.float32)

            # Log weight distribution
            bt.logging.info(f"Submitting weights to chain...")
            bt.logging.info(f"  Network: {self.config.subtensor.network}, Netuid: {self.config.netuid}")
            bt.logging.info(f"  Miners: {len(miner_uids)}, Non-zero: {np.sum(weights_array > 0)}")
            bt.logging.info(f"  Weight stats: min={weights_array.min():.4f}, max={weights_array.max():.4f}, mean={weights_array.mean():.4f}")

            for i, (uid, weight) in enumerate(zip(miner_uids, miner_weights)):
                if i < 10:
                    bt.logging.info(f"    UID {uid}: {weight:.4f}")
            if len(miner_uids) > 10:
                bt.logging.info(f"    ... and {len(miner_uids) - 10} more")

            # Check commit-reveal status (for logging only)
            try:
                commit_reveal_enabled = bt_compat.commit_reveal_enabled(self.subtensor, self.config.netuid)
                print(f"   Commit-reveal enabled: {commit_reveal_enabled}", flush=True)
                if commit_reveal_enabled:
                    print(f"   Note: SDK handles commit-reveal automatically via set_weights", flush=True)
            except Exception as e:
                bt.logging.debug(f"Could not check commit-reveal: {e}")

            return self._set_weights_direct(uids_array, weights_array, retry_count)

        except Exception as e:
            error_str = str(e).lower()
            if "already" in error_str and "import" in error_str:
                bt.logging.info("Transaction already in mempool - will be processed")
                print(f"   Transaction in mempool, will be processed", flush=True)
                return True
            bt.logging.error(f"Failed to set weights: {e}")
            print(f"   Weight submission error: {e}", flush=True)
            return False

    def _set_weights_direct(
        self, uids, weights, retry_count: int = 0, max_retries: int = 3, mechid: int = 0
    ):
        """Set weights directly with exponential-backoff retry.

        Args:
            uids: numpy array of miner UIDs.
            weights: numpy array of weight values.
            retry_count: Current attempt number (0 = first try).
            max_retries: Maximum number of retry attempts.
            mechid: Incentive mechanism the vector is for. 0 (IM1) makes
                exactly the calls this always made; any other value is passed
                to both the rate-limit read and the submission, because each
                mechanism has its own LastUpdate and its own weights.
        """
        # mechid is only passed when it is not 0, so the IM1 calls stay exactly
        # what they were.
        mech_kwargs = {"mechid": mechid} if mechid else {}
        mech_label = f" (mechanism {mechid})" if mechid else ""
        print(f"\n   [Direct Mode] Submitting weights{mech_label} (attempt {retry_count + 1}/{max_retries + 1})...", flush=True)

        # Get current block for version_key
        try:
            current_block = bt_compat.current_block(self.subtensor)
            print(f"   Current block: {current_block}", flush=True)
        except Exception as e:
            bt.logging.debug(f"Could not get block: {e}")
            current_block = int(time.time())

        # Check rate limit
        try:
            # Per mechanism: mechanism 0's LastUpdate must never gate another
            # mechanism. For mechid > 0, None (slot unreadable) skips this
            # pre-check and leaves the limit to the chain. The limit itself is
            # one subnet-wide hyperparameter.
            blocks_since_last = bt_compat.blocks_since_last_update(
                self.subtensor,
                netuid=self.config.netuid,
                uid=self.my_subnet_uid,
                **mech_kwargs,
            )
            weights_rate_limit = bt_compat.weights_rate_limit(self.subtensor, netuid=self.config.netuid)
            print(f"   Blocks since last: {blocks_since_last}, Rate limit: {weights_rate_limit}", flush=True)

            # Both are Optional: bt_compat returns None when the SDK lacks the
            # method or the call fails. Guarding only the left operand raises
            # TypeError comparing int < None, which would take the validator
            # down in its weight-setting path.
            if (
                blocks_since_last is not None
                and weights_rate_limit is not None
                and blocks_since_last < weights_rate_limit
            ):
                wait_blocks = weights_rate_limit - blocks_since_last
                wait_seconds = wait_blocks * BITTENSOR_BLOCK_TIME_SECONDS
                print(f"   Rate limited: wait {wait_blocks} blocks (~{wait_seconds}s)", flush=True)
                # If we have retries left, sleep and retry after the rate limit window
                if retry_count < max_retries:
                    sleep_time = min(wait_seconds + 5, MAX_SLEEP_SECONDS)  # cap at 2 min
                    print(f"   Sleeping {sleep_time}s before retry...", flush=True)
                    time.sleep(sleep_time)
                    return self._set_weights_direct(uids, weights, retry_count + 1, max_retries, mechid)
                return False
        except Exception as e:
            print(f"   Rate limit check failed: {e}", flush=True)

        # Ensure numpy arrays
        if not isinstance(uids, np.ndarray):
            uids = np.array(uids, dtype=np.int64)
        if not isinstance(weights, np.ndarray):
            weights = np.array(weights, dtype=np.float32)

        print(f"   Calling set_weights{mech_label} for {len(uids)} miners...", flush=True)
        try:
            success, msg = bt_compat.set_weights(
                self.subtensor,
                wallet=self.wallet,
                netuid=self.config.netuid,
                uids=uids,
                weights=weights,
                wait_for_finalization=False,
                wait_for_inclusion=True,
                version_key=__SPEC_VERSION__,
                **mech_kwargs,
            )
        except Exception as e:
            error_str = str(e)
            if "Already Imported" in error_str:
                print(f"   Transaction already in mempool (will be processed)", flush=True)
                return True
            bt.logging.error(f"set_weights exception: {e}")
            print(f"   Exception: {e}", flush=True)
            # Retry on transient errors
            if retry_count < max_retries:
                delay = min(2 ** retry_count * 5, 60)  # 5s, 10s, 20s (cap 60s)
                print(f"   Retrying in {delay}s (attempt {retry_count + 2}/{max_retries + 1})...", flush=True)
                time.sleep(delay)
                return self._set_weights_direct(uids, weights, retry_count + 1, max_retries, mechid)
            return False

        if success:
            print(f"   Weights submitted successfully", flush=True)
            if msg:
                print(f"   Message: {msg}", flush=True)
            return True
        else:
            error_msg = str(msg) if msg else "Unknown error"
            if "Already Imported" in error_msg:
                print(f"   Transaction already in mempool", flush=True)
                return True
            else:
                print(f"   Failed: {error_msg}", flush=True)
                # Retry on non-permanent failures
                if retry_count < max_retries:
                    delay = min(2 ** retry_count * 5, 60)
                    print(f"   Retrying in {delay}s (attempt {retry_count + 2}/{max_retries + 1})...", flush=True)
                    time.sleep(delay)
                    return self._set_weights_direct(uids, weights, retry_count + 1, max_retries, mechid)
                return False

    async def run(self):
        """Main validator loop."""
        task_interval_mins = GENOMICS_CONFIG["task_interval"] // 60

        bt.logging.info(f"Validator running - Network: {self.config.subtensor.network}, "
                       f"Netuid: {self.config.netuid}")
        bt.logging.info(f"Task interval: {task_interval_mins} min, Miner timeout: {GENOMICS_CONFIG['variant_calling_timeout']//60} min, "
                       f"Docker: {is_docker_available()}")
        bt.logging.info(f"Platform URL: {os.getenv('PLATFORM_URL', 'Not set')}, Platform mode: {self.use_platform}")

        # Platform mode: verify platform is reachable
        if self.use_platform and self.platform_client:
            print(f"\n   Checking platform connection...", flush=True)
            try:
                if await self.platform_client.health_check():
                    print(f"   Platform is healthy - round-based scoring enabled", flush=True)
                else:
                    print(f"   Platform health check failed - falling back to standalone mode", flush=True)
                    self.use_platform = False
            except Exception as e:
                print(f"   Platform connection error: {e} - falling back to standalone mode", flush=True)
                self.use_platform = False

        # Restart recovery: platform may return legacy score/history payloads,
        # but the round-only tracker starts fresh by design.
        if self.use_platform and self.platform_client:
            try:
                print(f"   Recovering state from platform...", flush=True)
                state = await self.platform_client.get_validator_state()

                self.score_tracker.recover_from_platform_state(
                    legacy_score_entries=state.get("ema_scores", []),
                    round_history=state.get("round_history", []),
                )
                self.scored_rounds = set(state.get("scored_round_ids", []))

                print(
                    f"   State recovered: {len(self.scored_rounds)} scored rounds",
                    flush=True,
                )
            except Exception as e:
                bt.logging.warning(f"State recovery failed (starting fresh): {e}")
                print(f"   State recovery failed: {e} (starting fresh)", flush=True)

        step = 0
        next_scoring_window = None  # Smart scheduling - when next scoring window starts

        try:
            while True:
                round_start = time.time()
                try:
                    bt.logging.info(f"Round {step} started at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

                    # use_platform must not latch off: re-probe so a validator that
                    # started during a platform outage resumes scoring on its own.
                    if self.platform_client and not self.use_platform:
                        healthy, reason = await self.platform_client.health_check_detail()
                        if healthy:
                            bt.logging.warning("Platform reachable again; resuming scoring")
                            self.use_platform = True
                        else:
                            bt.logging.warning(f"Platform still unreachable ({reason}); degraded")

                    if self.use_platform:
                        result = await self.score_platform_rounds()
                        next_scoring_window = result.get("next_scoring_window_start")

                    if step % VALIDATOR_CONFIG["scoring_interval"] == 0:
                        stats = self.score_tracker.get_stats()
                        bt.logging.info(f"Performance stats - Top round score: {stats['top_round_score']:.4f}, "
                                       f"Eligible current-round miners: {stats['eligible_count']}/{stats['total_miners_tracked']}, "
                                       f"Rounds tracked: {stats['rounds_tracked']}")

                    # Sync metagraph every round to catch new/removed miners quickly
                    bt_compat.sync_metagraph(self.metagraph, self.subtensor)
                    bt.logging.debug(f"Metagraph synced - {len(self.metagraph.hotkeys)} neurons")

                    # Cleanup old files every 2 rounds (5h keeps files for full round lifecycle)
                    if step % 2 == 0:
                        self._cleanup_old_files()

                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    bt.logging.error(f"Error in main loop: {e}")
                    bt.logging.debug(traceback.format_exc())

                # Outside the try on purpose: a throw anywhere above must still take
                # the full inter-round wait rather than the handler's short retry,
                # or an outage turns into a tight poll loop that never cleans up.
                round_elapsed = time.time() - round_start
                step += 1

                next_round = datetime.now().timestamp() + GENOMICS_CONFIG["task_interval"]
                next_round_str = datetime.fromtimestamp(next_round).strftime('%H:%M:%S')

                bt.logging.info(f"Round {step-1} complete in {round_elapsed:.1f}s. "
                               f"Next round at {next_round_str} (in {task_interval_mins} min)")

                # Smart scheduling: if platform provided next scoring window, wait until then
                # Otherwise fall back to fixed interval
                if self.use_platform and next_scoring_window:
                    bt.logging.info(f"Smart scheduling: next_scoring_window={next_scoring_window}")
                    total_wait = self._calculate_wait_until_scoring(next_scoring_window)
                    if total_wait <= 0:
                        # Scoring window is now or in the past, use minimum wait
                        total_wait = MIN_WAIT_SECONDS
                    wait_reason = "scoring window"
                    bt.logging.info(f"Waiting {total_wait}s until next scoring window")
                else:
                    bt.logging.debug(f"No smart scheduling: use_platform={self.use_platform}, next_scoring_window={next_scoring_window}")
                    total_wait = GENOMICS_CONFIG["task_interval"]
                    wait_reason = "task interval"

                countdown_interval = 300  # 5 minutes
                elapsed_wait = 0

                next_check_time = datetime.now() + timedelta(seconds=total_wait)
                next_check_str = next_check_time.strftime('%H:%M:%S')
                wait_mins = total_wait // 60

                print(f"\n   Waiting for next {wait_reason}...", flush=True)
                print(f"   Next check at: {next_check_str}", flush=True)
                print(f"   Time remaining: {wait_mins} minutes\n", flush=True)

                while elapsed_wait < total_wait:
                    sleep_chunk = min(countdown_interval, total_wait - elapsed_wait)
                    await asyncio.sleep(sleep_chunk)
                    elapsed_wait += sleep_chunk

                    remaining = total_wait - elapsed_wait
                    if remaining > 0:
                        remaining_mins = remaining // 60
                        print(f"   Waiting... {remaining_mins} minutes until next {wait_reason}", flush=True)

        except KeyboardInterrupt:
            bt.logging.info(f"Validator shutting down - Completed {step} rounds")


def main():
    """Main entry point."""
    validator = Validator()
    asyncio.run(validator.run())


if __name__ == "__main__":
    main()
