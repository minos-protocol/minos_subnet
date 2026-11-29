"""bt_compat support for a second incentive mechanism (IM2 = mechid 1).

The danger these pin: ``_call_accepted`` drops any kwarg the target does not
declare. If ``mechid`` were silently dropped, an IM2 vector would be submitted
as mechanism 0 and OVERWRITE this validator's IM1 weights. So a non-zero mechid
must either reach the SDK or fail loudly, and mechid 0 must stay exactly the
call IM1 makes today.

The first half runs against stub SDKs (like tests/test_bt_compat.py), so it can
present an SDK that does and one that does not know about mechanisms. The
second half pins the installed bittensor 10.3.1 (like
tests/test_bt_compat_real_sdk.py) and is skipped when it is absent. No test
here constructs a connected Subtensor or touches the network.
"""

import importlib
import inspect
import sys
import types

import pytest


NETUID = 107
MECH1_STORAGE_INDEX = 1 * 4096 + NETUID  # 4203

# What bt_compat.set_weights passes to subtensor.set_weights today (IM1).
TODAY_KWARGS = {
    "wallet": "W",
    "netuid": NETUID,
    "uids": [3, 7],
    "weights": [0.25, 0.75],
    "wait_for_inclusion": True,
    "wait_for_finalization": False,
    "version_key": 42,
}


def _call_kwargs(**overrides):
    kwargs = dict(TODAY_KWARGS)
    kwargs.update(overrides)
    return kwargs


def _load_bt_compat(**bt_attrs):
    """Install a stub ``bittensor`` module and (re)import the shim against it."""
    stub = types.ModuleType("bittensor")
    stub.logging = types.SimpleNamespace(
        warning=lambda *a, **k: None,
        info=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    stub.__version__ = "10.3.0"
    stub.Subtensor = type(
        "Subtensor", (), {"set_weights": lambda self: None, "metagraph": lambda self: None}
    )
    for name, value in bt_attrs.items():
        setattr(stub, name, value)
    sys.modules["bittensor"] = stub
    return _exec_shim()


def _exec_shim():
    sys.modules.pop("utils.bt_compat", None)
    spec = importlib.util.spec_from_file_location("utils.bt_compat", "utils/bt_compat.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _restore_bittensor():
    saved = sys.modules.get("bittensor")
    yield
    if saved is not None:
        sys.modules["bittensor"] = saved
    else:
        sys.modules.pop("bittensor", None)
    sys.modules.pop("utils.bt_compat", None)


class _Recorder:
    def __init__(self, result=(True, "ok")):
        self.calls = []
        self.result = result


def _sdk_with_mechid(rec):
    """A 10.3-shaped set_weights that declares mechid."""

    def set_weights(wallet, netuid, uids, weights, mechid=0, version_key=0,
                    wait_for_inclusion=True, wait_for_finalization=False):
        rec.calls.append(dict(
            wallet=wallet, netuid=netuid, uids=uids, weights=weights, mechid=mechid,
            version_key=version_key, wait_for_inclusion=wait_for_inclusion,
            wait_for_finalization=wait_for_finalization,
        ))
        return rec.result

    return types.SimpleNamespace(set_weights=set_weights)


def _sdk_without_mechid(rec):
    """A pre-mechanism set_weights: a mechid kwarg would be filtered away."""

    def set_weights(wallet, netuid, uids, weights, version_key=0,
                    wait_for_inclusion=True, wait_for_finalization=False):
        rec.calls.append(dict(
            wallet=wallet, netuid=netuid, uids=uids, weights=weights,
            version_key=version_key, wait_for_inclusion=wait_for_inclusion,
            wait_for_finalization=wait_for_finalization,
        ))
        return rec.result

    return types.SimpleNamespace(set_weights=set_weights)


def _sdk_kwargs_only(rec):
    def set_weights(**kwargs):
        rec.calls.append(dict(kwargs))
        return rec.result

    return types.SimpleNamespace(set_weights=set_weights)


class TestSetWeightsForwardsMechid:
    def test_mechid_1_reaches_an_sdk_that_declares_it(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        ok, msg = bt_compat.set_weights(_sdk_with_mechid(rec), **_call_kwargs(), mechid=1)
        assert (ok, msg) == (True, "ok")
        assert len(rec.calls) == 1
        assert rec.calls[0]["mechid"] == 1
        assert rec.calls[0]["netuid"] == NETUID, "netuid must stay the plain subnet id"

    def test_mechid_1_reaches_an_sdk_that_takes_kwargs(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        bt_compat.set_weights(_sdk_kwargs_only(rec), **_call_kwargs(), mechid=1)
        assert len(rec.calls) == 1
        assert rec.calls[0]["mechid"] == 1

    @pytest.mark.parametrize("mechid", [1, 2, 7])
    def test_nonzero_mechid_on_an_sdk_without_it_raises_and_sends_nothing(self, mechid):
        """Dropping it would submit IM2 as mechanism 0 and overwrite IM1."""
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        with pytest.raises(RuntimeError):
            bt_compat.set_weights(_sdk_without_mechid(rec), **_call_kwargs(), mechid=mechid)
        assert rec.calls == [], "must refuse before calling the SDK"

    def test_result_normalisation_still_applies_for_mechid_1(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder(result=types.SimpleNamespace(success=False, message="too soon"))
        ok, msg = bt_compat.set_weights(_sdk_with_mechid(rec), **_call_kwargs(), mechid=1)
        assert (ok, msg) == (False, "too soon")

    def test_real_failure_for_mechid_1_propagates(self):
        bt_compat = _load_bt_compat()

        def set_weights(wallet, netuid, uids, weights, mechid=0, **kw):
            raise ConnectionError("subtensor down")

        with pytest.raises(ConnectionError):
            bt_compat.set_weights(
                types.SimpleNamespace(set_weights=set_weights), **_call_kwargs(), mechid=1
            )


class TestMechid0IsTodaysCall:
    def test_sdk_without_mechid_gets_exactly_todays_kwargs(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        ok, _ = bt_compat.set_weights(_sdk_without_mechid(rec), **_call_kwargs(), mechid=0)
        assert ok is True
        assert rec.calls == [TODAY_KWARGS]

    def test_sdk_with_mechid_gets_todays_kwargs_and_mechanism_0(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        bt_compat.set_weights(_sdk_with_mechid(rec), **_call_kwargs(), mechid=0)
        assert len(rec.calls) == 1
        call = dict(rec.calls[0])
        assert call.pop("mechid") == 0
        assert call == TODAY_KWARGS

    def test_kwargs_sdk_gets_todays_kwargs_and_at_most_mechid_0(self):
        bt_compat = _load_bt_compat()
        rec = _Recorder()
        bt_compat.set_weights(_sdk_kwargs_only(rec), **_call_kwargs())
        call = dict(rec.calls[0])
        assert call.pop("mechid", 0) == 0
        assert call == TODAY_KWARGS

    @pytest.mark.parametrize("make_sdk", [_sdk_with_mechid, _sdk_without_mechid, _sdk_kwargs_only])
    def test_omitting_mechid_is_identical_to_mechid_0(self, make_sdk):
        bt_compat = _load_bt_compat()
        omitted, explicit = _Recorder(), _Recorder()
        bt_compat.set_weights(make_sdk(omitted), **_call_kwargs())
        bt_compat.set_weights(make_sdk(explicit), **_call_kwargs(), mechid=0)
        assert omitted.calls == explicit.calls
        assert len(omitted.calls) == 1

    def test_mechid_defaults_to_0_in_the_signature(self):
        bt_compat = _load_bt_compat()
        param = inspect.signature(bt_compat.set_weights).parameters["mechid"]
        assert param.default == 0


class TestGetMechanismCount:
    def test_none_when_the_sdk_lacks_the_method(self):
        bt_compat = _load_bt_compat()
        assert bt_compat.get_mechanism_count(types.SimpleNamespace(), NETUID) is None

    @pytest.mark.parametrize("count", [1, 2, 8])
    def test_returns_the_sdk_count_for_this_netuid(self, count):
        bt_compat = _load_bt_compat()
        seen = []

        def get_mechanism_count(netuid, block=None):
            seen.append(netuid)
            return count

        sub = types.SimpleNamespace(get_mechanism_count=get_mechanism_count)
        assert bt_compat.get_mechanism_count(sub, NETUID) == count
        assert seen == [NETUID]


class TestBlocksSinceLastUpdateMechid:
    def _mech0_only_subtensor(self, seen, value=37):
        def blocks_since_last_update(netuid, uid):
            seen.append((netuid, uid))
            if netuid != NETUID:
                # What the real SDK does for a storage index: subnet_exists
                # is False and it trips `assert call is not None`.
                raise AssertionError("not a subnet")
            return value

        return types.SimpleNamespace(blocks_since_last_update=blocks_since_last_update)

    def test_mechid_0_is_todays_read(self):
        bt_compat = _load_bt_compat()
        seen = []
        sub = self._mech0_only_subtensor(seen)
        assert bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=0) == 37
        assert seen == [(NETUID, 5)]

    def test_omitting_mechid_is_todays_read(self):
        bt_compat = _load_bt_compat()
        seen = []
        sub = self._mech0_only_subtensor(seen)
        assert bt_compat.blocks_since_last_update(sub, NETUID, 5) == 37
        assert seen == [(NETUID, 5)]

    def test_mechid_0_without_the_method_is_still_none(self):
        bt_compat = _load_bt_compat()
        assert bt_compat.blocks_since_last_update(types.SimpleNamespace(), NETUID, 5, mechid=0) is None

    def test_mechid_1_never_reports_mechanism_0s_value(self):
        """subtensor.blocks_since_last_update only reads mechanism 0's
        LastUpdate. Returning it for mechanism 1 would rate-limit (or fail to
        rate-limit) IM2 on IM1's clock. With no per-mechanism read available
        the answer is unknown: None."""
        bt_compat = _load_bt_compat()
        seen = []
        sub = self._mech0_only_subtensor(seen)
        result = bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=1)
        assert result is None
        assert (MECH1_STORAGE_INDEX, 5) not in seen


# --------------------------------------------------------------------------
# Pinned against the installed SDK
# --------------------------------------------------------------------------


@pytest.fixture
def real_bittensor():
    current = sys.modules.get("bittensor")
    if current is not None and getattr(current, "__file__", None) is None:
        sys.modules.pop("bittensor", None)  # a stub; the autouse fixture restores it
    return pytest.importorskip("bittensor", reason="pinned bittensor SDK not installed")


@pytest.fixture
def real_bt_compat(real_bittensor):
    return _exec_shim()


def _extrinsic_response(success=True, message="Success"):
    from bittensor.core.types import ExtrinsicResponse

    fields = {
        n: None for n in inspect.signature(ExtrinsicResponse.__init__).parameters
        if n != "self"
    }
    fields.update(success=success, message=message)
    return ExtrinsicResponse(**fields)


class TestRealSdkMechanismSurface:
    def test_sdk_version_is_the_pin(self, real_bittensor):
        assert real_bittensor.__version__.startswith("10.3.")

    def test_set_weights_declares_mechid_defaulting_to_0(self, real_bittensor):
        """If this fails, _call_accepted would drop mechid and IM2 would land
        on mechanism 0 -- bt_compat must raise instead (tested above)."""
        params = inspect.signature(real_bittensor.Subtensor.set_weights).parameters
        assert "mechid" in params
        assert params["mechid"].default == 0

    def test_get_mechanism_count_exists_and_takes_netuid(self, real_bittensor):
        fn = getattr(real_bittensor.Subtensor, "get_mechanism_count", None)
        assert callable(fn)
        assert "netuid" in inspect.signature(fn).parameters

    def test_blocks_since_last_update_has_no_mechid(self, real_bittensor):
        """Why bt_compat cannot forward mechid here: the SDK method reads
        mechanism 0's LastUpdate only. If a future SDK adds mechid, revisit
        bt_compat.blocks_since_last_update rather than relax this."""
        params = inspect.signature(real_bittensor.Subtensor.blocks_since_last_update).parameters
        assert "mechid" not in params

    def test_mechanism_storage_index_formula(self, real_bittensor):
        from bittensor.utils import get_mechid_storage_index

        assert get_mechid_storage_index(NETUID, 0) == NETUID
        assert get_mechid_storage_index(NETUID, 1) == MECH1_STORAGE_INDEX


class TestRealSdkSignatureThroughTheShim:
    """bt_compat.set_weights against a stand-in carrying the REAL
    Subtensor.set_weights signature, so _call_accepted filters exactly as it
    would in production."""

    def _sdk_shaped(self, real_bittensor, seen):
        sig = inspect.signature(real_bittensor.Subtensor.set_weights)
        params = [p for name, p in sig.parameters.items() if name != "self"]

        def set_weights(*args, **kwargs):
            seen.append(dict(kwargs))
            return _extrinsic_response()

        set_weights.__signature__ = sig.replace(parameters=params)
        return types.SimpleNamespace(set_weights=set_weights)

    def test_mechid_0_keeps_todays_kwargs_on_the_real_signature(self, real_bittensor, real_bt_compat):
        """The SDK defaults wait_for_finalization to True; IM1 must still send
        False, and nothing new beyond mechanism 0."""
        seen = []
        ok, _ = real_bt_compat.set_weights(self._sdk_shaped(real_bittensor, seen), **_call_kwargs())
        assert ok is True
        call = dict(seen[0])
        assert call.pop("mechid", 0) == 0
        assert call == TODAY_KWARGS

    def test_mechid_1_survives_the_real_signature_filter(self, real_bittensor, real_bt_compat):
        seen = []
        real_bt_compat.set_weights(self._sdk_shaped(real_bittensor, seen), **_call_kwargs(), mechid=1)
        assert len(seen) == 1
        assert seen[0]["mechid"] == 1
        assert seen[0]["netuid"] == NETUID


class TestRealSdkPerMechanismLastUpdate:
    """mechid 1 reads LastUpdate at storage index mechid*4096+netuid (4203)."""

    def _subtensor(self, last_update, current=10_000, mech0=2):
        reads = []

        def query_subtensor(name, params=None, block=None):
            reads.append((name, list(params or [])))
            if name == "LastUpdate" and list(params or []) == [MECH1_STORAGE_INDEX]:
                return types.SimpleNamespace(value=list(last_update))
            return types.SimpleNamespace(value=[])

        def blocks_since_last_update(netuid, uid, block=None):
            if netuid != NETUID:
                raise AssertionError("SDK cannot read a storage index as a netuid")
            return mech0

        sub = types.SimpleNamespace(
            query_subtensor=query_subtensor,
            get_current_block=lambda: current,
            block=current,
            blocks_since_last_update=blocks_since_last_update,
        )
        return sub, reads

    def test_reads_mechanism_1_not_mechanism_0(self, real_bt_compat):
        last_update = [0] * 5 + [9_400]
        sub, reads = self._subtensor(last_update)
        result = real_bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=1)
        assert result == 600, "expected current_block - LastUpdate[4203][uid]"
        assert result != 2, "returned mechanism 0's value"

    def test_mechid_0_still_uses_the_sdk_method(self, real_bt_compat):
        sub, reads = self._subtensor([0] * 6)
        assert real_bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=0) == 2
        assert real_bt_compat.blocks_since_last_update(sub, NETUID, 5) == 2

    @pytest.mark.parametrize("last_update", [[], [9_400], [0] * 6])
    def test_never_set_does_not_look_recent(self, real_bt_compat, last_update):
        """Empty list, uid past the end, or 0 all mean "never set" on chain,
        which passes its rate limit. It must not read as a recent update."""
        sub, _ = self._subtensor(last_update)
        result = real_bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=1)
        assert result is None or result >= 10_000

    def test_unreadable_is_none_not_raised(self, real_bt_compat):
        def query_subtensor(*a, **k):
            raise ConnectionError("rpc down")

        sub = types.SimpleNamespace(
            query_subtensor=query_subtensor, get_current_block=lambda: 10_000
        )
        assert real_bt_compat.blocks_since_last_update(sub, NETUID, 5, mechid=1) is None


class TestRealSdkIm2IsNotSkippedRightAfterIm1:
    """The outcome IM2 depends on, end to end through the real SDK code path.

    Subtensor.set_weights in 10.3.1 pre-checks the rate limit with
    blocks_since_last_update(netuid, uid), i.e. MECHANISM 0's LastUpdate. Right
    after IM1 commits that is ~2 blocks, so a mechid=1 call returns
    success=False without sending anything, every round -- even though the
    chain rate-limits each mechanism separately and mechanism 1 was last set
    long ago. Whatever bt_compat does for mechid != 0, an extrinsic for
    mechanism 1 must actually be attempted here.

    Offline: the Subtensor is built without __init__ (no substrate), and both
    weight extrinsics are replaced with recorders.
    """

    def test_mechid_1_commit_is_attempted_when_only_mechanism_0_is_recent(
        self, real_bittensor, real_bt_compat, monkeypatch
    ):
        import bittensor.core.extrinsics.weights as weights_ext
        import bittensor.core.subtensor as subtensor_mod

        sent = []

        def fake_extrinsic(*args, **kwargs):
            sent.append(dict(kwargs))
            return _extrinsic_response(True, "Success")

        for module in (weights_ext, subtensor_mod, real_bt_compat):
            for name in ("commit_timelocked_weights_extrinsic", "set_weights_extrinsic"):
                if hasattr(module, name):
                    monkeypatch.setattr(module, name, fake_extrinsic)

        sub = object.__new__(real_bittensor.Subtensor)  # never connects
        own_uid = 5

        def query_subtensor(name, params=None, block=None):
            if name == "LastUpdate" and list(params or []) == [MECH1_STORAGE_INDEX]:
                return types.SimpleNamespace(value=[0] * own_uid + [9_000])
            if name == "LastUpdate" and list(params or []) == [NETUID]:
                return types.SimpleNamespace(value=[0] * own_uid + [9_998])
            return types.SimpleNamespace(value=None)

        # Mechanism 0 (IM1) was set 2 blocks ago; mechanism 1 1000 blocks ago.
        sub.blocks_since_last_update = lambda netuid, uid, block=None: 2
        sub.weights_rate_limit = lambda netuid, block=None: 100
        sub.get_uid_for_hotkey_on_subnet = lambda hotkey_ss58, netuid, block=None: own_uid
        sub.commit_reveal_enabled = lambda netuid, block=None: True
        sub.get_current_block = lambda: 10_000
        sub.query_subtensor = query_subtensor
        sub.get_mechanism_count = lambda netuid, block=None: 2

        wallet = types.SimpleNamespace(
            hotkey=types.SimpleNamespace(ss58_address="5ValidatorHotkey"),
            coldkeypub=types.SimpleNamespace(ss58_address="5ValidatorColdkey"),
        )
        ok, msg = real_bt_compat.set_weights(
            sub, wallet=wallet, netuid=NETUID, uids=[0], weights=[1.0],
            wait_for_inclusion=True, wait_for_finalization=False,
            version_key=42, mechid=1,
        )

        assert sent, (
            "no extrinsic was sent for mechanism 1: the SDK's mechanism-0 "
            f"rate-limit pre-check skipped it (returned ok={ok}, msg={msg!r})"
        )
        assert len(sent) == 1
        assert sent[0].get("mechid") == 1
        assert sent[0].get("netuid") == NETUID
        assert list(sent[0].get("uids")) == [0]
        assert [float(w) for w in sent[0].get("weights")] == [1.0]
        assert ok is True


class TestRealSdkMechanismExtrinsicChoice:
    """Which SDK extrinsic mechanism 1 goes through, and with what.

    SN107 has commit-reveal on, so a plain set_mechanism_weights there would be
    rejected by the chain every round. Each extrinsic gets its own recorder
    carrying the REAL signature, so _call_accepted filters exactly as in
    production and a kwarg the real extrinsic does not take would be visibly
    dropped.
    """

    OWN_UID = 5

    def _record(self, monkeypatch, real_bt_compat):
        import bittensor.core.extrinsics.weights as weights_ext

        sent = {}
        for name in ("commit_timelocked_weights_extrinsic", "set_weights_extrinsic"):
            real = getattr(weights_ext, name)
            calls = sent.setdefault(name, [])

            def recorder(*args, _calls=calls, **kwargs):
                _calls.append(dict(kwargs, _args=args))
                return _extrinsic_response(True, "Success")

            recorder.__signature__ = inspect.signature(real)
            monkeypatch.setattr(weights_ext, name, recorder)
        return sent

    def _subtensor(self, real_bittensor, commit_reveal):
        sub = object.__new__(real_bittensor.Subtensor)  # never connects
        sub.commit_reveal_enabled = lambda netuid, block=None: commit_reveal
        # Mechanism 0 set 2 blocks ago: the SDK's own pre-check would skip.
        sub.blocks_since_last_update = lambda netuid, uid, block=None: 2
        sub.weights_rate_limit = lambda netuid, block=None: 100
        sub.get_uid_for_hotkey_on_subnet = lambda hotkey_ss58, netuid, block=None: self.OWN_UID
        sub.get_current_block = lambda: 10_000
        return sub

    def _set(self, real_bt_compat, sub):
        wallet = types.SimpleNamespace(
            hotkey=types.SimpleNamespace(ss58_address="5ValidatorHotkey"),
            coldkeypub=types.SimpleNamespace(ss58_address="5ValidatorColdkey"),
        )
        result = real_bt_compat.set_weights(
            sub, wallet=wallet, netuid=NETUID, uids=[0], weights=[1.0],
            wait_for_inclusion=True, wait_for_finalization=False,
            version_key=42, mechid=1,
        )
        return result, wallet

    def _assert_common(self, call, sub, wallet):
        from bittensor.core.settings import DEFAULT_PERIOD

        assert call["_args"] == ()
        assert call["subtensor"] is sub
        assert call["wallet"] is wallet
        assert call["netuid"] == NETUID, "netuid stays the plain subnet id"
        assert call["mechid"] == 1
        assert list(call["uids"]) == [0]
        assert [float(w) for w in call["weights"]] == [1.0]
        assert call["version_key"] == 42
        assert call["period"] == DEFAULT_PERIOD == 128
        assert call["wait_for_inclusion"] is True
        assert call["wait_for_finalization"] is False

    def test_commit_reveal_on_uses_only_the_timelocked_commit(
        self, real_bittensor, real_bt_compat, monkeypatch
    ):
        sent = self._record(monkeypatch, real_bt_compat)
        sub = self._subtensor(real_bittensor, commit_reveal=True)
        (ok, _), wallet = self._set(real_bt_compat, sub)
        assert ok is True
        assert sent["set_weights_extrinsic"] == []
        (call,) = sent["commit_timelocked_weights_extrinsic"]
        self._assert_common(call, sub, wallet)
        # Subtensor.set_weights' own values for these two.
        assert call["block_time"] == 12.0
        assert call["commit_reveal_version"] == 4

    def test_commit_reveal_off_uses_only_the_plain_set(
        self, real_bittensor, real_bt_compat, monkeypatch
    ):
        sent = self._record(monkeypatch, real_bt_compat)
        sub = self._subtensor(real_bittensor, commit_reveal=False)
        (ok, _), wallet = self._set(real_bt_compat, sub)
        assert ok is True
        assert sent["commit_timelocked_weights_extrinsic"] == []
        (call,) = sent["set_weights_extrinsic"]
        self._assert_common(call, sub, wallet)
        assert "block_time" not in call and "commit_reveal_version" not in call

    def test_unknown_commit_reveal_mode_raises_and_sends_nothing(
        self, real_bittensor, real_bt_compat, monkeypatch
    ):
        sent = self._record(monkeypatch, real_bt_compat)
        sub = self._subtensor(real_bittensor, commit_reveal=None)
        with pytest.raises(RuntimeError, match="commit-reveal"):
            self._set(real_bt_compat, sub)
        assert sent == {
            "commit_timelocked_weights_extrinsic": [],
            "set_weights_extrinsic": [],
        }
