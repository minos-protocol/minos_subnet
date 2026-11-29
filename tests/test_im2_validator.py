"""Validator IM2 (mechanism 1): 100% to the app-miners treasury, else burn.

Pins, at the validator level:

* ``_set_im2_weights`` submits exactly one mechanism-1 vector -- the treasury's
  UID at weight 1.0, or UID 0 when the treasury is unset, deregistered or is
  this validator -- and skips (returns False, never raises) when the validator
  is unregistered, mechanism 1 is not live on chain, mechanism 1 was set
  within the rate limit (without sleeping), the metagraph sync failed, or the
  burn UID is absent; it reads the treasury only from this round's config;
* ``_set_weights_direct`` carries ``mechid`` into the rate-limit read and the
  submission, and makes exactly today's calls for IM1;
* round finalization runs IM2 after IM1 whatever IM1 returned, and the round's
  result depends ONLY on IM1: an IM2 failure or exception never fails a round
  or triggers a retry.

The validator is imported with the runtime stubs the other validator tests use,
except numpy, which stays real because the weight vectors are numpy arrays.
Every chain call goes through patched ``bt_compat`` functions; nothing here
constructs a Subtensor or touches the network.
"""

import asyncio
import importlib
import sys
import types

import numpy as np
import pytest


ROUND_ID = "2026-11-28T12:00:00+00:00"
NETUID = 107

OWNER = "5OwnerHotkeyBurnUid0"
VALIDATOR_HK = "5ThisValidatorHotkey"
TREASURY = "5TreasuryAppMinersHotkey"
HOTKEYS = [OWNER, "hk_live", VALIDATOR_HK, "hk_other", TREASURY]
PERMITS = [False, False, True, False, False]
OWN_UID = 2
TREASURY_UID = 4

_MISSING = object()


class _Log:
    """bt.logging stand-in that records every line by level."""

    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        def record(msg="", *args, **kwargs):
            self.lines.append((level, str(msg)))

        return record

    def at(self, level):
        return [msg for lvl, msg in self.lines if lvl == level]


def _noop(*args, **kwargs):
    return None


@pytest.fixture
def env(monkeypatch):
    log = _Log()
    stub = types.ModuleType("bittensor")
    stub.__version__ = "10.3.1"
    stub.logging = log
    # Shaped like a supported SDK so utils.bt_compat loads against it if it is
    # not already imported.
    stub.Subtensor = type(
        "Subtensor", (), {"set_weights": lambda self: None, "metagraph": lambda self: None}
    )
    stub.Wallet = object
    stub.Config = object
    stub.subtensor = stub.Subtensor
    stub.wallet = object
    stub.config = lambda parser=None: types.SimpleNamespace()

    # Only bittensor (to record logging and stay off the chain stack) and dotenv
    # (so importing the validator never reads a local .env) are stubbed. httpx
    # and bittensor_wallet stay real: utils.platform_client reads attributes of
    # both at import, and a copy of it bound to stubs must not leak into later
    # tests if this is the first module to import it.
    import neurons as neurons_pkg
    import utils as utils_pkg

    saved = {
        "shim_module": sys.modules.get("utils.bt_compat", _MISSING),
        "shim_attr": utils_pkg.__dict__.get("bt_compat", _MISSING),
        "validator_attr": neurons_pkg.__dict__.get("validator", _MISSING),
    }

    monkeypatch.setitem(sys.modules, "bittensor", stub)
    monkeypatch.setitem(sys.modules, "dotenv", types.SimpleNamespace(load_dotenv=_noop))
    sys.modules.pop("neurons.validator", None)
    module = importlib.import_module("neurons.validator")
    # Nothing in these tests may sleep for real.
    monkeypatch.setattr(module.time, "sleep", lambda *_: None)

    yield types.SimpleNamespace(module=module, log=log, monkeypatch=monkeypatch)

    sys.modules.pop("neurons.validator", None)
    # Leave the shim exactly as found: a copy bound to the stub SDK must not
    # leak into later test modules.
    for key, owner, attr in (
        ("shim_attr", utils_pkg, "bt_compat"),
        ("validator_attr", neurons_pkg, "validator"),
    ):
        if saved[key] is _MISSING:
            owner.__dict__.pop(attr, None)
        else:
            setattr(owner, attr, saved[key])
    if saved["shim_module"] is _MISSING:
        sys.modules.pop("utils.bt_compat", None)
    else:
        sys.modules["utils.bt_compat"] = saved["shim_module"]


def _patch_shim(env, **fns):
    for name, fn in fns.items():
        env.monkeypatch.setattr(env.module.bt_compat, name, fn, raising=False)


def _mechanism_count(count, seen=None):
    def get_mechanism_count(subtensor, netuid=None, *args, **kwargs):
        if seen is not None:
            seen.append(netuid)
        if isinstance(count, BaseException):
            raise count
        return count

    return get_mechanism_count


# --------------------------------------------------------------------------
# _set_im2_weights
# --------------------------------------------------------------------------


class _Im2Harness:
    """A validator stand-in for driving the real _set_im2_weights."""

    def __init__(
        self,
        env,
        *,
        hotkeys=HOTKEYS,
        metagraph_hotkeys=None,
        own_uid=OWN_UID,
        registered=True,
        last_cfg=_MISSING,
        cfg_round=ROUND_ID,
        platform_cfg=None,
        platform_raises=None,
        snapshot_raises=None,
        synced=True,
        mech_bslu=lambda mechid: 500,
        rate_limit=100,
        rate_read_raises=None,
        direct_result=True,
        direct_raises=None,
        owner_hotkey=OWNER,
    ):
        self.env = env
        self.direct_calls = []
        self.snapshot_calls = []
        self.platform_calls = []
        self.history_posts = []
        self.bslu_calls = []

        if last_cfg is _MISSING:
            last_cfg = {"app_miners_treasury_hotkey": TREASURY}

        def blocks_since_last_update(subtensor, *args, **kwargs):
            self.bslu_calls.append(dict(kwargs))
            if rate_read_raises is not None:
                raise rate_read_raises
            return mech_bslu(kwargs.get("mechid", 0))

        # The per-mechanism rate-limit reads; mechanism 1 last set long ago
        # unless a test says otherwise.
        _patch_shim(
            env,
            blocks_since_last_update=blocks_since_last_update,
            weights_rate_limit=lambda subtensor, *a, **k: rate_limit,
        )

        def _set_weights_direct(*args, **kwargs):
            self.direct_calls.append((args, kwargs))
            if direct_raises is not None:
                raise direct_raises
            return direct_result

        async def _chain_snapshot(need_owners=True):
            self.snapshot_calls.append(need_owners)
            if snapshot_raises is not None:
                raise snapshot_raises
            return {
                "hotkeys": list(hotkeys),
                "permits": [False] * len(hotkeys),
                "owners": {},
                "synced": synced,
                "owner_hotkey": owner_hotkey,
            }

        async def get_network_config():
            self.platform_calls.append(True)
            if platform_raises is not None:
                raise platform_raises
            return platform_cfg

        async def submit_weight_history(**kwargs):
            self.history_posts.append(kwargs)

        mg_hotkeys = list(hotkeys if metagraph_hotkeys is None else metagraph_hotkeys)
        self.validator = types.SimpleNamespace(
            is_registered=registered,
            my_subnet_uid=own_uid if registered else None,
            config=types.SimpleNamespace(
                netuid=NETUID, subtensor=types.SimpleNamespace(network="test")
            ),
            subtensor=types.SimpleNamespace(),
            wallet=types.SimpleNamespace(
                hotkey=types.SimpleNamespace(ss58_address=VALIDATOR_HK)
            ),
            metagraph=types.SimpleNamespace(
                hotkeys=mg_hotkeys, validator_permit=[False] * len(mg_hotkeys)
            ),
            platform_client=types.SimpleNamespace(
                get_network_config=get_network_config,
                submit_weight_history=submit_weight_history,
            ),
            _last_network_config=last_cfg,
            _network_config_round=cfg_round,
            _chain_snapshot=_chain_snapshot,
            _set_weights_direct=_set_weights_direct,
        )

    def use_real_set_weights_direct(self):
        """Route the submission through the real _set_weights_direct, with the
        harness's rate-limit reads and a recording bt_compat.set_weights."""
        self.set_calls = []
        self.sleeps = []

        def set_weights(subtensor, **kwargs):
            self.set_calls.append(dict(kwargs))
            return (True, "ok")

        _patch_shim(
            self.env, current_block=lambda subtensor: 10_000, set_weights=set_weights
        )
        self.env.monkeypatch.setattr(
            self.env.module.time, "sleep", lambda s: self.sleeps.append(s)
        )
        self.validator._set_weights_direct = types.MethodType(
            self.env.module.Validator._set_weights_direct, self.validator
        )

    def run(self):
        return asyncio.run(
            self.env.module.Validator._set_im2_weights(self.validator, ROUND_ID)
        )

    def only_submission(self):
        """The single IM2 submission as (uids, weights, retry, max_retries, mechid)."""
        assert len(self.direct_calls) == 1, self.direct_calls
        args, kwargs = self.direct_calls[0]
        names = ("uids", "weights", "retry_count", "max_retries", "mechid")
        bound = dict(zip(names, args))
        bound.update(kwargs)
        return bound


def _assert_mech1_vector(sub, uid):
    assert sub["mechid"] == 1
    uids, weights = sub["uids"], sub["weights"]
    assert isinstance(uids, np.ndarray) and uids.dtype == np.int64
    assert isinstance(weights, np.ndarray) and weights.dtype == np.float32
    assert uids.tolist() == [uid]
    assert weights.tolist() == [1.0]


class TestSetIm2WeightsSkips:
    @pytest.mark.parametrize("count", [1, 0])
    def test_mechanism_1_not_live_submits_nothing(self, env, count):
        _patch_shim(env, get_mechanism_count=_mechanism_count(count))
        h = _Im2Harness(env)
        assert h.run() is False
        assert h.direct_calls == []
        assert any("IM2" in line for line in env.log.at("info")), env.log.lines

    def test_mechanism_count_unavailable_submits_nothing(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(None))
        h = _Im2Harness(env)
        assert h.run() is False
        assert h.direct_calls == []

    def test_mechanism_count_read_failing_submits_nothing_and_does_not_raise(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(ConnectionError("rpc down")))
        h = _Im2Harness(env)
        assert h.run() is False
        assert h.direct_calls == []

    def test_unregistered_demo_mode_submits_nothing(self, env):
        seen = []
        _patch_shim(env, get_mechanism_count=_mechanism_count(2, seen))
        h = _Im2Harness(env, registered=False)
        assert h.run() is False
        assert h.direct_calls == []

    def test_burn_uid_missing_from_the_metagraph_submits_nothing(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, hotkeys=[])
        assert h.run() is False
        assert h.direct_calls == []

    def test_snapshot_failure_does_not_raise(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, snapshot_raises=RuntimeError("sync blew up"))
        assert h.run() is False
        assert h.direct_calls == []


class TestSetIm2WeightsSubmits:
    @pytest.mark.parametrize("count", [2, 3])
    def test_registered_treasury_gets_100_percent_on_mechanism_1(self, env, count):
        seen = []
        _patch_shim(env, get_mechanism_count=_mechanism_count(count, seen))
        h = _Im2Harness(env)
        assert h.run() is True
        sub = h.only_submission()
        _assert_mech1_vector(sub, TREASURY_UID)
        assert sub.get("retry_count", 0) == 0
        # One attempt per round: no retry can reuse a UID resolved earlier.
        assert sub.get("max_retries") == 0
        assert seen == [NETUID]
        assert any(
            "IM2" in line and f"uid {TREASURY_UID}" in line for line in env.log.at("info")
        ), env.log.lines

    def test_deregistered_treasury_burns_to_uid_0(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        hotkeys = [hk if hk != TREASURY else "5NewMinerInTheSlot" for hk in HOTKEYS]
        h = _Im2Harness(env, hotkeys=hotkeys)
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 0)
        # A warning, naming the hotkey that could not be found.
        assert any(
            "IM2" in line and "burn" in line.lower() and "uid 0" in line
            and "not registered" in line and TREASURY[:12] in line
            for line in env.log.at("warning")
        ), env.log.lines

    def test_unset_treasury_burns_to_uid_0(self, env):
        """No platform field. Whatever the code default is, it is not one of
        these hotkeys, so the outcome is a burn either way."""
        from utils.im2_weights import DEFAULT_APP_MINERS_TREASURY_HOTKEY

        assert DEFAULT_APP_MINERS_TREASURY_HOTKEY not in HOTKEYS
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg={"burn_uid": 0}, platform_cfg={"burn_uid": 0})
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 0)

    def test_treasury_that_is_this_validator_burns_instead(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        hotkeys = list(HOTKEYS)
        hotkeys[OWN_UID] = TREASURY
        hotkeys[TREASURY_UID] = "hk_someone"
        h = _Im2Harness(env, hotkeys=hotkeys)
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 0)

    def test_network_config_is_fetched_when_none_is_cached(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(
            env, last_cfg=None, platform_cfg={"app_miners_treasury_hotkey": TREASURY}
        )
        assert h.run() is True
        assert h.platform_calls, "expected a network-config fetch"
        _assert_mech1_vector(h.only_submission(), TREASURY_UID)

    def test_cached_network_config_names_the_treasury(self, env):
        """Fetched for this round by finalization: used without a refetch."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        cfg = {"app_miners_treasury_hotkey": TREASURY}
        h = _Im2Harness(env, last_cfg=cfg, cfg_round=ROUND_ID, platform_cfg=None)
        assert h.run() is True
        assert h.platform_calls == []
        _assert_mech1_vector(h.only_submission(), TREASURY_UID)

    def test_no_network_config_at_all_falls_back_to_the_default(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg=None, platform_cfg=None)
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 0)

    def test_network_config_fetch_failure_does_not_raise(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg=None, platform_raises=ConnectionError("platform down"))
        result = h.run()
        assert result in (True, False)
        if h.direct_calls:
            # Without a config the default applies; it is not registered here.
            _assert_mech1_vector(h.only_submission(), 0)

    def test_uids_come_from_the_fresh_snapshot_not_the_cached_metagraph(self, env):
        """The treasury registered after the cached metagraph was taken."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        stale = [hk if hk != TREASURY else "hk_previous_owner" for hk in HOTKEYS]
        h = _Im2Harness(env, metagraph_hotkeys=stale)
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), TREASURY_UID)
        assert h.snapshot_calls == [False], "expected _chain_snapshot(need_owners=False)"

    def test_im2_posts_no_weight_history(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env)
        assert h.run() is True
        assert h.history_posts == []

    def test_failed_submission_returns_false(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, direct_result=False)
        assert h.run() is False
        assert len(h.direct_calls) == 1

    def test_raising_submission_returns_false_and_does_not_raise(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, direct_raises=RuntimeError("SDK refused mechid"))
        assert h.run() is False


class TestSetIm2WeightsStaleChainView:
    """A failed metagraph sync leaves only the last good view, in which a
    deregistered treasury's UID may already belong to a new miner."""

    def test_failed_sync_submits_nothing(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, synced=False)
        assert h.run() is False
        assert h.direct_calls == []
        assert any(
            "IM2" in line and "sync" in line for line in env.log.at("warning")
        ), env.log.lines

    def test_failed_sync_never_pays_the_stale_treasury_uid(self, env):
        """The treasury is still at uid 4 in the stale view; nothing is paid."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, synced=False)
        h.run()
        assert all(
            args[0].tolist() != [TREASURY_UID] for args, _ in h.direct_calls
        )

    def test_failed_sync_through_the_real_chain_snapshot(self, env):
        """The real _chain_snapshot swallows the sync error and reports
        synced=False; IM2 must act on that, not on the hotkeys it returns."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))

        def sync_metagraph(metagraph, subtensor):
            raise ConnectionError("rpc down")

        _patch_shim(env, sync_metagraph=sync_metagraph)
        h = _Im2Harness(env)
        h.validator._chain_snapshot = types.MethodType(
            env.module.Validator._chain_snapshot, h.validator
        )
        assert h.run() is False
        assert h.direct_calls == []


class TestSetIm2WeightsRateLimit:
    """Mechanism 1 set less than the rate limit ago: skip at once, without
    entering _set_weights_direct's sleeping retries."""

    def test_recent_mechanism_1_update_is_a_quick_skip(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, mech_bslu=lambda mechid: 10, rate_limit=100)
        assert h.run() is False
        assert h.direct_calls == []
        assert h.snapshot_calls == [], "no metagraph sync needed to skip"
        assert h.bslu_calls == [
            {"netuid": NETUID, "uid": OWN_UID, "mechid": 1}
        ]
        assert any(
            "IM2" in line and "10 blocks ago" in line for line in env.log.at("info")
        ), env.log.lines
        assert env.log.at("error") == [], "a standing vector is not a failure"

    def test_recent_mechanism_1_update_never_sleeps_in_set_weights_direct(self, env):
        """Through the real _set_weights_direct: before this check it slept
        120 s three times and still sent nothing."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, mech_bslu=lambda mechid: 5, rate_limit=100)
        h.use_real_set_weights_direct()
        assert h.run() is False
        assert h.sleeps == []
        assert h.set_calls == []

    def test_only_mechanism_0_recent_still_submits(self, env):
        """Right after IM1, mechanism 0 is ~2 blocks old. IM2 is gated on
        mechanism 1's own slot only."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, mech_bslu=lambda mechid: 2 if mechid == 0 else 500)
        h.use_real_set_weights_direct()
        assert h.run() is True
        assert h.sleeps == []
        assert [c.get("mechid") for c in h.set_calls] == [1]
        assert all(c.get("mechid") == 1 for c in h.bslu_calls)

    @pytest.mark.parametrize("bslu, limit", [(None, 100), (10, None), (100, 100)])
    def test_unknown_or_elapsed_limit_submits(self, env, bslu, limit):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, mech_bslu=lambda mechid: bslu, rate_limit=limit)
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), TREASURY_UID)

    def test_rate_limit_read_failing_skips_without_raising(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, rate_read_raises=ConnectionError("rpc down"))
        assert h.run() is False
        assert h.direct_calls == []
        assert any("ConnectionError" in line for line in env.log.at("warning"))


class TestSetIm2WeightsNetworkConfigIsThisRounds:
    STALE = {"app_miners_treasury_hotkey": TREASURY}

    def test_earlier_rounds_cache_is_not_used_when_the_platform_is_down(self, env):
        """IM1 fails closed without a config; IM2 must not keep paying a
        treasury cached rounds ago. The code default applies (empty: burn)."""
        from utils.im2_weights import DEFAULT_APP_MINERS_TREASURY_HOTKEY

        assert DEFAULT_APP_MINERS_TREASURY_HOTKEY not in HOTKEYS
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(
            env, last_cfg=self.STALE, cfg_round="an-earlier-round", platform_cfg=None
        )
        assert h.run() is True
        assert h.platform_calls, "expected a fetch for this round"
        _assert_mech1_vector(h.only_submission(), 0)
        assert any(
            "IM2" in line and "network config unavailable" in line
            for line in env.log.at("warning")
        ), env.log.lines

    def test_untagged_cache_is_refetched(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg=self.STALE, cfg_round=None, platform_cfg=None)
        assert h.run() is True
        assert h.platform_calls
        _assert_mech1_vector(h.only_submission(), 0)

    def test_earlier_rounds_cache_gives_way_to_a_fresh_fetch(self, env):
        """The platform rotated the treasury since the cached round."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        fresh = {"app_miners_treasury_hotkey": "hk_other"}
        h = _Im2Harness(
            env, last_cfg=self.STALE, cfg_round="an-earlier-round", platform_cfg=fresh
        )
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 3)
        assert h.validator._last_network_config == fresh
        assert h.validator._network_config_round == ROUND_ID


class TestSetIm2WeightsLogging:
    def test_mechanism_count_timeout_is_named_not_an_empty_error(self, env):
        import threading

        env.monkeypatch.setattr(env.module, "OWNER_SYNC_TIMEOUT_SECONDS", 0.01)

        def get_mechanism_count(subtensor, netuid=None, *a, **k):
            threading.Event().wait(0.2)  # outlasts the timeout
            return 2

        _patch_shim(env, get_mechanism_count=get_mechanism_count)
        h = _Im2Harness(env)
        assert h.run() is False
        assert h.direct_calls == []
        assert any(
            "IM2" in line and "timed out" in line for line in env.log.at("warning")
        ), env.log.lines
        assert not any(line.rstrip().endswith(":") for line in env.log.at("error"))

    def test_unexpected_error_names_its_type(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, direct_raises=TimeoutError())
        assert h.run() is False
        assert any("TimeoutError" in line for line in env.log.at("error")), env.log.lines

    def test_unset_treasury_burn_is_a_warning(self, env):
        # Nothing configured anywhere: the code default is no longer empty, so
        # blank it to reach "unset" through a config without the field.
        env.monkeypatch.setattr(
            env.module.im2_weights, "DEFAULT_APP_MINERS_TREASURY_HOTKEY", ""
        )
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg={"burn_uid": 0})
        assert h.run() is True
        _assert_mech1_vector(h.only_submission(), 0)
        assert any(
            "IM2: burn 100% -> uid 0" in line and "unset" in line
            for line in env.log.at("warning")
        ), env.log.lines

    def test_treasury_payment_is_info(self, env):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env)
        assert h.run() is True
        assert any(
            f"IM2: 100% -> uid {TREASURY_UID}" in line and TREASURY[:12] in line
            for line in env.log.at("info")
        ), env.log.lines
        assert not any("burn" in line for line in env.log.at("warning"))


# --------------------------------------------------------------------------
# _set_weights_direct
# --------------------------------------------------------------------------


class _DirectHarness:
    """Drives the real _set_weights_direct with a recording bt_compat."""

    TODAY_SET_WEIGHTS_KEYS = {
        "wallet", "netuid", "uids", "weights",
        "wait_for_finalization", "wait_for_inclusion", "version_key",
    }

    def __init__(self, env, *, bslu=lambda mechid: 500, results=None):
        self.env = env
        self.bslu_calls = []
        self.set_calls = []
        self.sleeps = []
        results = list(results or [(True, "ok")])

        def blocks_since_last_update(subtensor, *args, **kwargs):
            self.bslu_calls.append(dict(kwargs))
            return bslu(kwargs.get("mechid", 0))

        def set_weights(subtensor, **kwargs):
            self.set_calls.append(dict(kwargs))
            return results.pop(0) if len(results) > 1 else results[0]

        _patch_shim(
            env,
            current_block=lambda subtensor: 10_000,
            blocks_since_last_update=blocks_since_last_update,
            weights_rate_limit=lambda subtensor, *a, **k: 100,
            set_weights=set_weights,
        )
        env.monkeypatch.setattr(env.module.time, "sleep", lambda s: self.sleeps.append(s))

        self.wallet = types.SimpleNamespace(
            hotkey=types.SimpleNamespace(ss58_address=VALIDATOR_HK)
        )
        self.validator = types.SimpleNamespace(
            subtensor=types.SimpleNamespace(),
            config=types.SimpleNamespace(
                netuid=NETUID, subtensor=types.SimpleNamespace(network="test")
            ),
            my_subnet_uid=OWN_UID,
            wallet=self.wallet,
        )
        self.validator._set_weights_direct = types.MethodType(
            env.module.Validator._set_weights_direct, self.validator
        )

    def run(self, *args, **kwargs):
        uids = np.array([0, 1, 3], dtype=np.int64)
        weights = np.array([0.5, 0.3, 0.2], dtype=np.float32)
        return self.validator._set_weights_direct(uids, weights, *args, **kwargs)


class TestSetWeightsDirectMechid:
    def test_im1_makes_exactly_todays_calls(self, env):
        h = _DirectHarness(env)
        assert h.run() is True
        assert len(h.set_calls) == 1
        call = dict(h.set_calls[0])
        assert call.pop("mechid", 0) == 0
        assert set(call) == h.TODAY_SET_WEIGHTS_KEYS
        assert call["netuid"] == NETUID
        assert call["wallet"] is h.wallet
        assert call["wait_for_finalization"] is False
        assert call["wait_for_inclusion"] is True
        assert call["version_key"] == env.module.__SPEC_VERSION__
        assert call["uids"].tolist() == [0, 1, 3]
        assert h.bslu_calls and all(c.get("mechid", 0) == 0 for c in h.bslu_calls)
        assert h.bslu_calls[0].get("uid") == OWN_UID

    def test_explicit_mechid_0_is_the_same_as_omitting_it(self, env):
        omitted = _DirectHarness(env)
        omitted.run()
        explicit = _DirectHarness(env)
        explicit.run(0, 3, 0)
        strip = lambda c: {k: v for k, v in c.items() if k not in ("uids", "weights")}
        assert [strip(c) for c in omitted.set_calls] == [strip(c) for c in explicit.set_calls]
        assert omitted.bslu_calls == explicit.bslu_calls

    def test_mechid_1_reaches_the_rate_limit_read_and_the_submission(self, env):
        h = _DirectHarness(env)
        assert h.run(0, 3, 1) is True
        assert [c.get("mechid") for c in h.bslu_calls] == [1]
        assert len(h.set_calls) == 1
        call = dict(h.set_calls[0])
        assert call.pop("mechid") == 1
        assert set(call) == h.TODAY_SET_WEIGHTS_KEYS
        assert call["netuid"] == NETUID, "netuid stays the plain subnet id"

    def test_mechanism_0s_recent_update_does_not_gate_mechanism_1(self, env):
        """Right after IM1 commits, mechanism 0 is ~2 blocks old. IM2 must not
        wait on that clock."""
        h = _DirectHarness(env, bslu=lambda mechid: 2 if mechid == 0 else 500)
        assert h.run(0, 3, 1) is True
        assert h.sleeps == []
        assert [c.get("mechid") for c in h.set_calls] == [1]

    def test_unknown_mechanism_1_last_update_does_not_block(self, env):
        h = _DirectHarness(env, bslu=lambda mechid: None if mechid == 1 else 2)
        assert h.run(0, 3, 1) is True
        assert h.sleeps == []
        assert len(h.set_calls) == 1

    def test_rate_limited_mechanism_1_without_retries_sends_nothing(self, env):
        h = _DirectHarness(env, bslu=lambda mechid: 10)
        assert h.run(0, 0, 1) is False
        assert h.set_calls == []

    def test_rate_limit_retry_keeps_mechid(self, env):
        answers = iter([10, 500])
        h = _DirectHarness(env, bslu=lambda mechid: next(answers))
        assert h.run(0, 1, 1) is True
        assert len(h.sleeps) == 1
        assert [c.get("mechid") for c in h.bslu_calls] == [1, 1]
        assert [c.get("mechid") for c in h.set_calls] == [1]

    def test_failure_retry_keeps_mechid(self, env):
        h = _DirectHarness(env, results=[(False, "transient"), (True, "ok")])
        assert h.run(0, 1, 1) is True
        assert [c.get("mechid") for c in h.set_calls] == [1, 1]

    def test_exception_retry_keeps_mechid(self, env):
        h = _DirectHarness(env)
        calls = []

        def set_weights(subtensor, **kwargs):
            calls.append(kwargs.get("mechid"))
            if len(calls) == 1:
                raise ConnectionError("blip")
            return (True, "ok")

        _patch_shim(env, set_weights=set_weights)
        assert h.run(0, 1, 1) is True
        assert calls == [1, 1]


# --------------------------------------------------------------------------
# Round finalization (Step 5)
# --------------------------------------------------------------------------


class _FinalizeHarness:
    """_finalize_round_scores with IM1 and IM2 replaced by recorders."""

    def __init__(self, env, *, im1_result=True, im2_result=True, im2_raises=None):
        self.env = env
        self.order = []
        self.im2_args = []
        tracker = env.module.ScoreTracker()
        tracker.update("hk_live", 0.9)

        async def _set_weights_after_round(round_id, submission_times=None):
            self.order.append("im1")
            return im1_result

        async def _set_im2_weights(*args, **kwargs):
            self.order.append("im2")
            self.im2_args.append((args, kwargs))
            if im2_raises is not None:
                raise im2_raises
            return im2_result

        self.validator = types.SimpleNamespace(
            platform_client=None,
            score_tracker=tracker,
            _set_weights_after_round=_set_weights_after_round,
            _set_im2_weights=_set_im2_weights,
        )

    def run(self):
        return asyncio.run(
            self.env.module.Validator._finalize_round_scores(
                self.validator,
                round_id=ROUND_ID,
                scored_hotkeys=["hk_live"],
                submission_times={},
                scoring_deadline=None,
            )
        )


class TestFinalizationRunsIm2AfterIm1:
    @pytest.mark.parametrize("im2_result", [True, False])
    def test_round_succeeds_on_im1_whatever_im2_returns(self, env, im2_result):
        h = _FinalizeHarness(env, im1_result=True, im2_result=im2_result)
        assert h.run() is True
        assert h.order == ["im1", "im2"]

    @pytest.mark.parametrize(
        "exc", [RuntimeError("IM2 blew up"), ConnectionError("rpc down"), ValueError("bad")]
    )
    def test_im2_exception_never_fails_the_round(self, env, exc):
        h = _FinalizeHarness(env, im1_result=True, im2_raises=exc)
        assert h.run() is True
        assert h.order == ["im1", "im2"]

    @pytest.mark.parametrize("im2_result", [True, False])
    def test_im1_failure_still_fails_the_round_and_im2_still_runs(self, env, im2_result):
        h = _FinalizeHarness(env, im1_result=False, im2_result=im2_result)
        assert h.run() is False
        assert h.order == ["im1", "im2"]

    def test_im1_failure_with_im2_exception_is_still_a_plain_failure(self, env):
        h = _FinalizeHarness(env, im1_result=False, im2_raises=RuntimeError("x"))
        assert h.run() is False
        assert h.order == ["im1", "im2"]

    def test_im2_is_given_the_round_id(self, env):
        h = _FinalizeHarness(env)
        h.run()
        (args, kwargs), = h.im2_args
        assert ROUND_ID in args or kwargs.get("round_id") == ROUND_ID

    def test_rounds_with_no_scores_set_no_weights_at_all(self, env):
        """Step 4's early exit is unchanged: neither mechanism runs."""
        h = _FinalizeHarness(env)
        h.validator.score_tracker = env.module.ScoreTracker()
        result = asyncio.run(
            env.module.Validator._finalize_round_scores(
                h.validator, round_id=ROUND_ID, scored_hotkeys=[],
                submission_times={}, scoring_deadline=None,
            )
        )
        assert result is False
        assert h.order == []


# --------------------------------------------------------------------------
# End to end through the real IM1 and IM2 paths
# --------------------------------------------------------------------------


class _RoundHarness:
    """The real _finalize_round_scores -> _set_weights_after_round ->
    set_weights and _set_im2_weights, down to a recording _set_weights_direct."""

    NETWORK_CFG = {
        "burn_rate": 0.5,
        "burn_uid": 0,
        "winner_weight": 0.3,
        "dust_top_n": 3,
        "dust_decay": 0.5,
        "app_miners_treasury_hotkey": TREASURY,
    }

    def __init__(self, env, *, mechanism_count=2, direct_results=None, platform_down=False):
        from utils.weight_tracking import MIN_PARTICIPATION_ROUNDS

        self.env = env
        self.direct_calls = []
        self.history_posts = []
        self.config_fetches = 0
        results = dict(direct_results or {})

        _patch_shim(
            env,
            get_mechanism_count=_mechanism_count(mechanism_count),
            commit_reveal_enabled=lambda *a, **k: False,
            blocks_since_last_update=lambda *a, **k: 500,
            weights_rate_limit=lambda *a, **k: 100,
        )

        tracker = env.module.ScoreTracker()
        tracker.recover_from_platform_state(
            legacy_score_entries=[],
            round_history=[
                {"round_id": f"seed_{i}", "scored_hotkeys": ["hk_live"]}
                for i in range(MIN_PARTICIPATION_ROUNDS)
            ],
        )
        tracker.update("hk_live", 0.9)

        async def get_network_config():
            self.config_fetches += 1
            # get_network_config returns None on any platform error.
            return None if platform_down else dict(self.NETWORK_CFG)

        async def get_backfill_scores(round_id, scored_miner_hotkeys):
            return {"backfill_scores": [], "overlap_deltas": [], "unscored_miner_hotkeys": []}

        async def get_validator_state():
            return {"round_history": []}

        async def submit_weight_history(**kwargs):
            self.history_posts.append(kwargs)

        async def get_canonical_ranking(**kwargs):
            return None

        async def _chain_snapshot(need_owners=True):
            return {"hotkeys": list(HOTKEYS), "permits": list(PERMITS),
                    "owners": {}, "synced": True, "owner_hotkey": OWNER}

        def _set_weights_direct(*args, **kwargs):
            self.direct_calls.append((args, kwargs))
            mechid = kwargs.get("mechid", args[4] if len(args) > 4 else 0)
            return results.get(mechid, True)

        v = types.SimpleNamespace(
            is_registered=True,
            my_subnet_uid=OWN_UID,
            config=types.SimpleNamespace(
                netuid=NETUID, subtensor=types.SimpleNamespace(network="test")
            ),
            subtensor=types.SimpleNamespace(),
            wallet=types.SimpleNamespace(
                hotkey=types.SimpleNamespace(ss58_address=VALIDATOR_HK)
            ),
            metagraph=types.SimpleNamespace(
                hotkeys=list(HOTKEYS), validator_permit=list(PERMITS), owner_hotkey=OWNER
            ),
            platform_client=types.SimpleNamespace(
                get_network_config=get_network_config,
                get_backfill_scores=get_backfill_scores,
                get_validator_state=get_validator_state,
                submit_weight_history=submit_weight_history,
                get_canonical_ranking=get_canonical_ranking,
            ),
            score_tracker=tracker,
            _chain_snapshot=_chain_snapshot,
            _set_weights_direct=_set_weights_direct,
        )
        cls = env.module.Validator
        for name in ("_set_weights_after_round", "set_weights", "_set_im2_weights"):
            setattr(v, name, types.MethodType(getattr(cls, name), v))
        self.validator = v

    def run(self):
        return asyncio.run(
            self.env.module.Validator._finalize_round_scores(
                self.validator,
                round_id=ROUND_ID,
                scored_hotkeys=["hk_live"],
                submission_times={},
                scoring_deadline=None,
            )
        )

    @staticmethod
    def mechid_of(call):
        args, kwargs = call
        return kwargs.get("mechid", args[4] if len(args) > 4 else 0)


class TestRoundEndToEnd:
    def test_im1_first_on_mechanism_0_with_todays_arguments_then_im2(self, env):
        h = _RoundHarness(env, mechanism_count=2)
        assert h.run() is True
        assert len(h.direct_calls) == 2, h.direct_calls

        (im1_args, im1_kwargs), (im2_args, im2_kwargs) = h.direct_calls
        # IM1: exactly the call set_weights always made --
        # _set_weights_direct(uids, weights, retry_count) and nothing else.
        assert len(im1_args) == 3 and im1_kwargs == {}
        assert im1_args[2] == 0
        im1_uids, im1_weights = im1_args[0], im1_args[1]
        assert im1_uids.dtype == np.int64 and im1_weights.dtype == np.float32
        # Non-permit, non-self UIDs (the treasury is an ordinary miner here).
        assert im1_uids.tolist() == [0, 1, 3, 4]
        assert float(im1_weights.sum()) == pytest.approx(1.0, abs=1e-6)
        # burn_rate 0.5 is a floor for UID 0; the miner budget goes to hk_live.
        assert float(im1_weights[0]) >= 0.5 - 1e-6
        assert float(im1_weights[1]) > 0

        # IM2 second, on mechanism 1, 100% to the treasury.
        assert h.mechid_of(h.direct_calls[1]) == 1
        assert im2_args[0].tolist() == [TREASURY_UID]
        assert im2_args[1].tolist() == [1.0]

        assert len(h.history_posts) == 1, "IM2 must not POST weight history"

    def test_im1_vector_is_identical_whether_or_not_im2_is_live(self, env):
        live = _RoundHarness(env, mechanism_count=2)
        assert live.run() is True
        dormant = _RoundHarness(env, mechanism_count=1)
        assert dormant.run() is True

        assert len(dormant.direct_calls) == 1, "mechanism 1 is not live; IM1 only"
        (a_args, a_kwargs), (b_args, b_kwargs) = live.direct_calls[0], dormant.direct_calls[0]
        assert a_args[0].tolist() == b_args[0].tolist()
        assert a_args[1].tolist() == b_args[1].tolist()
        assert a_args[2:] == b_args[2:] and a_kwargs == b_kwargs == {}

    def test_im2_chain_failure_does_not_fail_the_round(self, env):
        h = _RoundHarness(env, direct_results={1: False})
        assert h.run() is True
        assert [h.mechid_of(c) for c in h.direct_calls] == [0, 1]

    def test_im1_chain_failure_fails_the_round_and_im2_is_still_attempted(self, env):
        h = _RoundHarness(env, direct_results={0: False})
        assert h.run() is False
        assert [h.mechid_of(c) for c in h.direct_calls] == [0, 1]

    def test_im2_uses_the_config_finalization_fetched_for_this_round(self, env):
        """Step 1 and IM1 each fetch the config; IM2 reuses this round's copy
        rather than making a third request."""
        h = _RoundHarness(env)
        assert h.run() is True
        assert h.config_fetches == 2
        assert h.validator._network_config_round == ROUND_ID
        assert h.direct_calls[1][0][0].tolist() == [TREASURY_UID]

    def test_platform_down_this_round_burns_im2_instead_of_paying_a_stale_treasury(self, env):
        """A treasury cached by an earlier round is not this round's config:
        IM1 fails closed as before, and IM2 falls back to the code default
        (empty: burn to UID 0)."""
        h = _RoundHarness(env, platform_down=True)
        h.validator._last_network_config = dict(_RoundHarness.NETWORK_CFG)
        h.validator._network_config_round = "an-earlier-round"
        assert h.run() is False, "IM1 still fails closed without a config"
        assert [h.mechid_of(c) for c in h.direct_calls] == [1]
        assert h.direct_calls[0][0][0].tolist() == [0]


# --------------------------------------------------------------------------
# Burn recipient = the subnet owner's hotkey, verified on chain every round


def _im2_cfg(treasury=None, burn_uid=0):
    entry = {"mechid": 1, "key": "im2", "policy": "treasury", "burn_uid": burn_uid}
    if treasury:
        entry["treasury_hotkey"] = treasury
    return {"incentive_mechanisms": [{"mechid": 0, "policy": "round_rewards", "burn_uid": 0}, entry]}


class TestIm2BurnRecipientIsTheSubnetOwner:
    def _run(self, env, **kw):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, **kw)
        return h, h.run()

    def test_platform_burn_uid_pointing_at_a_miner_is_ignored(self, env):
        """burn_uid 7 is somebody else's UID on chain: weight there would pay
        that account. The burn goes to the owner's UID and a warning is logged."""
        hotkeys = list(HOTKEYS) + ["hk_5", "hk_6", "hk_7_not_owner"]
        h, ok = self._run(env, hotkeys=hotkeys, last_cfg=_im2_cfg(burn_uid=7))
        assert ok is True
        (args, _kw), = h.direct_calls
        assert args[0].tolist() == [0]
        assert any(
            lvl == "warning" and "ignoring burn uid 7" in msg for lvl, msg in env.log.lines
        )

    def test_burn_follows_the_owner_hotkey_to_its_current_uid(self, env):
        hotkeys = ["hk_a", "hk_live", VALIDATOR_HK, OWNER, "hk_b"]
        h, ok = self._run(env, hotkeys=hotkeys, last_cfg=_im2_cfg())
        assert ok is True
        assert h.direct_calls[0][0][0].tolist() == [3]

    @pytest.mark.parametrize(
        "owner_kw",
        [{"owner_hotkey": None}, {"owner_hotkey": ""}, {"owner_hotkey": "5NotInTheMetagraph"}],
    )
    def test_no_verified_owner_means_no_burn_is_submitted(self, env, owner_kw):
        h, ok = self._run(env, last_cfg=_im2_cfg(), **owner_kw)
        assert ok is False
        assert h.direct_calls == []

    def test_unverified_owner_still_pays_a_registered_treasury(self, env):
        h, ok = self._run(env, last_cfg=_im2_cfg(treasury=TREASURY), owner_hotkey=None)
        assert ok is True
        assert h.direct_calls[0][0][0].tolist() == [TREASURY_UID]


class TestIm2SingleAttemptPerRound:
    def _harness(self, env, result):
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        h = _Im2Harness(env, last_cfg=_im2_cfg(treasury=TREASURY))
        h.use_real_set_weights_direct()
        calls = h.set_calls

        def set_weights(subtensor, **kwargs):
            calls.append(dict(kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        _patch_shim(env, set_weights=set_weights)
        return h

    @pytest.mark.parametrize("result", [(False, "rejected"), ConnectionError("timeout")])
    def test_a_failed_submission_is_not_retried_this_round(self, env, result):
        h = self._harness(env, result)
        assert h.run() is False
        assert len(h.set_calls) == 1
        assert h.sleeps == []
        assert h.set_calls[0]["mechid"] == 1

    def test_rate_limited_inside_submission_does_not_sleep(self, env):
        h = self._harness(env, (True, "ok"))
        # The pre-check in _set_im2_weights passes; the one inside the
        # submission sees a fresh update and must give up, not sleep.
        reads = iter([500, 3])
        _patch_shim(env, blocks_since_last_update=lambda *a, **k: next(reads))
        assert h.run() is False
        assert h.set_calls == []
        assert h.sleeps == []


class TestIm2OwnerHotkeyComesFromTheSameSnapshot:
    def test_no_separate_owner_lookup_and_snapshot_owner_is_used(self, env):
        """The UID list and the burn recipient come from one metagraph sync.
        A separate chain read would leave a window in which UIDs change hands;
        here the 'live' answer differs from the snapshot and must be ignored."""
        _patch_shim(env, get_mechanism_count=_mechanism_count(2))
        hotkeys = ["hk_a", "hk_live", VALIDATOR_HK, OWNER, "hk_b"]
        h = _Im2Harness(env, hotkeys=hotkeys, owner_hotkey=OWNER, last_cfg=_im2_cfg())
        lookups = []
        h.validator.subtensor = types.SimpleNamespace(
            get_subnet_owner_hotkey=lambda *a, **k: lookups.append(a) or "hk_b"
        )
        assert h.run() is True
        assert lookups == []
        assert h.direct_calls[0][0][0].tolist() == [3]
        assert len(h.snapshot_calls) == 1

    def test_real_chain_snapshot_carries_the_metagraph_owner_hotkey(self, env):
        validator = types.SimpleNamespace(
            metagraph=types.SimpleNamespace(
                hotkeys=list(HOTKEYS), validator_permit=list(PERMITS), owner_hotkey=OWNER,
                coldkeys=["ck"] * len(HOTKEYS),
            ),
            subtensor=types.SimpleNamespace(),
        )
        _patch_shim(env, sync_metagraph=lambda metagraph, subtensor: None)
        snap = asyncio.run(env.module.Validator._chain_snapshot(validator, need_owners=False))
        assert snap["owner_hotkey"] == OWNER
        assert snap["hotkeys"] == list(HOTKEYS)
        assert snap["synced"] is True
