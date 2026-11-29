"""IM2 (mechanism 1) weight plan: 100% to the app-miners treasury, else burn.

``utils.im2_weights`` is pure: it turns a metagraph hotkey list and a
configured treasury hotkey into a one-UID weight vector. These tests pin the
three outcomes the validator relies on:

* the treasury is registered -> its UID gets weight 1.0;
* the treasury is unset, deregistered, or is this validator -> UID 0 (burn);
* the burn UID itself is missing -> no plan, and the caller skips IM2.

The vector is always exactly one entry summing to exactly 1.0, so there is no
renormalisation step for an off-by-epsilon sum to hide behind.
"""

import dataclasses
import types

import pytest

from utils.im2_weights import (
    DEFAULT_APP_MINERS_TREASURY_HOTKEY,
    IM2_BURN_UID,
    IM2_MECHID,
    TREASURY_CONFIG_KEY,
    Im2Plan,
    build_im2_plan,
    resolve_treasury_hotkey,
)


OWNER = "5OwnerHotkeyBurnUid0"
TREASURY = "5TreasuryAppMinersHotkey"
VALIDATOR = "5ThisValidatorHotkey"

# UID 0 is the subnet owner (burn); the treasury sits at UID 3.
HOTKEYS = [OWNER, "5MinerA", "5MinerB", TREASURY, VALIDATOR, "5MinerC"]
TREASURY_UID = 3
VALIDATOR_UID = 4


class TestConstants:
    def test_mechanism_and_burn_ids(self):
        assert IM2_MECHID == 1
        assert IM2_BURN_UID == 0

    def test_config_key_is_the_platform_field_name(self):
        assert TREASURY_CONFIG_KEY == "app_miners_treasury_hotkey"

    def test_code_default_is_a_string(self):
        """Empty means unset; the owner fills an ss58 before release."""
        assert isinstance(DEFAULT_APP_MINERS_TREASURY_HOTKEY, str)


class TestResolveTreasuryHotkey:
    def test_platform_value_wins_over_the_default(self):
        cfg = {TREASURY_CONFIG_KEY: "5PlatformTreasury"}
        assert resolve_treasury_hotkey(cfg, default="5CodeDefault") == "5PlatformTreasury"

    def test_platform_value_is_stripped(self):
        cfg = {TREASURY_CONFIG_KEY: "  5PlatformTreasury\n\t"}
        assert resolve_treasury_hotkey(cfg, default="5CodeDefault") == "5PlatformTreasury"

    def test_case_is_preserved(self):
        """ss58 is case-sensitive; lower-casing would name a different key."""
        cfg = {TREASURY_CONFIG_KEY: "5AbCdEfGh"}
        assert resolve_treasury_hotkey(cfg, default=None) == "5AbCdEfGh"

    @pytest.mark.parametrize("bad", [123, 1.5, True, None, ["5List"], {"k": "v"}, b"5Bytes"])
    def test_non_str_platform_value_is_ignored(self, bad):
        cfg = {TREASURY_CONFIG_KEY: bad}
        assert resolve_treasury_hotkey(cfg, default="5CodeDefault") == "5CodeDefault"

    @pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
    def test_blank_platform_value_falls_back_to_the_default(self, blank):
        cfg = {TREASURY_CONFIG_KEY: blank}
        assert resolve_treasury_hotkey(cfg, default="5CodeDefault") == "5CodeDefault"

    def test_missing_field_falls_back_to_the_default(self):
        cfg = {"burn_uid": 0, "burn_rate": 0.5}
        assert resolve_treasury_hotkey(cfg, default="5CodeDefault") == "5CodeDefault"

    def test_no_network_config_falls_back_to_the_default(self):
        assert resolve_treasury_hotkey(None, default="5CodeDefault") == "5CodeDefault"

    def test_accepts_any_mapping(self):
        cfg = types.MappingProxyType({TREASURY_CONFIG_KEY: "5PlatformTreasury"})
        assert resolve_treasury_hotkey(cfg, default=None) == "5PlatformTreasury"

    @pytest.mark.parametrize("cfg", [None, {}, {TREASURY_CONFIG_KEY: ""}, {TREASURY_CONFIG_KEY: 7}])
    @pytest.mark.parametrize("default", ["", None])
    def test_nothing_configured_anywhere_is_none(self, cfg, default):
        assert resolve_treasury_hotkey(cfg, default=default) is None

    def test_default_argument_is_the_code_constant(self):
        expected = DEFAULT_APP_MINERS_TREASURY_HOTKEY or None
        assert resolve_treasury_hotkey({}) == expected
        assert resolve_treasury_hotkey(None) == expected

    def test_platform_value_wins_over_the_code_constant(self):
        cfg = {TREASURY_CONFIG_KEY: "5PlatformTreasury"}
        assert resolve_treasury_hotkey(cfg) == "5PlatformTreasury"


def _assert_single_full_weight(plan, uid):
    assert isinstance(plan, Im2Plan)
    assert plan.uids == (uid,)
    assert plan.weights == (1.0,)
    # Exactly, not approximately: there is nothing to renormalise.
    assert sum(plan.weights) == 1.0
    assert all(type(u) is int for u in plan.uids)


class TestBuildIm2Plan:
    def test_registered_treasury_gets_full_weight(self):
        plan = build_im2_plan(HOTKEYS, TREASURY, own_uid=VALIDATOR_UID)
        _assert_single_full_weight(plan, TREASURY_UID)
        assert plan.target == "treasury"
        assert plan.treasury_hotkey == TREASURY

    def test_registered_treasury_without_own_uid(self):
        plan = build_im2_plan(HOTKEYS, TREASURY)
        _assert_single_full_weight(plan, TREASURY_UID)
        assert plan.target == "treasury"

    def test_tuple_hotkeys_are_accepted(self):
        plan = build_im2_plan(tuple(HOTKEYS), TREASURY)
        _assert_single_full_weight(plan, TREASURY_UID)

    def test_deregistered_treasury_burns_to_uid_0(self):
        plan = build_im2_plan(HOTKEYS, "5DeregisteredTreasury", own_uid=VALIDATOR_UID)
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"
        assert "not registered" in plan.reason.lower()

    @pytest.mark.parametrize("unset", [None, ""])
    def test_unset_treasury_burns_to_uid_0(self, unset):
        plan = build_im2_plan(HOTKEYS, unset, own_uid=VALIDATOR_UID)
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"
        assert "unset" in plan.reason.lower()

    def test_unset_treasury_carries_no_treasury_hotkey(self):
        plan = build_im2_plan(HOTKEYS, None)
        assert plan.treasury_hotkey is None

    def test_treasury_that_is_this_validator_burns_instead(self):
        """Never self-weight: the chain masks a non-owner self-weight, so it
        would pay nobody while looking like a treasury payment."""
        hotkeys = list(HOTKEYS)
        hotkeys[VALIDATOR_UID] = TREASURY
        hotkeys[TREASURY_UID] = "5SomeoneElse"
        plan = build_im2_plan(hotkeys, TREASURY, own_uid=VALIDATOR_UID)
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"
        assert "this validator" in plan.reason.lower()

    def test_owner_validator_at_uid_0_still_pays_a_registered_treasury(self):
        plan = build_im2_plan(HOTKEYS, TREASURY, own_uid=0)
        _assert_single_full_weight(plan, TREASURY_UID)
        assert plan.target == "treasury"

    def test_owner_validator_at_uid_0_may_burn_to_itself(self):
        """The owner's self-weight on UID 0 is the burn; it is not refused."""
        plan = build_im2_plan(HOTKEYS, None, own_uid=0)
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"

    def test_match_is_exact_not_prefix(self):
        hotkeys = [OWNER, "5TreasuryAppMinersHotkeyButLonger", "5Treasury"]
        plan = build_im2_plan(hotkeys, "5TreasuryAppMiners")
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"

    def test_match_is_exact_not_a_suffix_or_substring(self):
        hotkeys = [OWNER, "x" + TREASURY, TREASURY + "x"]
        plan = build_im2_plan(hotkeys, TREASURY)
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"

    def test_match_is_case_sensitive(self):
        plan = build_im2_plan(HOTKEYS, TREASURY.lower())
        _assert_single_full_weight(plan, 0)
        assert plan.target == "burn"

    def test_custom_burn_uid_is_used_for_the_burn(self):
        plan = build_im2_plan(HOTKEYS, None, burn_uid=2)
        _assert_single_full_weight(plan, 2)
        assert plan.target == "burn"

    def test_empty_metagraph_yields_no_plan(self):
        assert build_im2_plan([], TREASURY) is None
        assert build_im2_plan([], None) is None

    @pytest.mark.parametrize("burn_uid", [len(HOTKEYS), len(HOTKEYS) + 10, -1])
    def test_burn_uid_outside_the_metagraph_yields_no_plan(self, burn_uid):
        """Even a registered treasury: the caller skips IM2 rather than submit
        a vector whose fallback target does not exist."""
        assert build_im2_plan(HOTKEYS, TREASURY, burn_uid=burn_uid) is None
        assert build_im2_plan(HOTKEYS, None, burn_uid=burn_uid) is None

    @pytest.mark.parametrize(
        "treasury, own_uid",
        [
            (TREASURY, None),
            (TREASURY, VALIDATOR_UID),
            ("5Gone", VALIDATOR_UID),
            (None, VALIDATOR_UID),
            ("", None),
            (VALIDATOR, VALIDATOR_UID),
        ],
    )
    def test_every_plan_is_one_uid_summing_to_exactly_one(self, treasury, own_uid):
        plan = build_im2_plan(HOTKEYS, treasury, own_uid=own_uid)
        assert plan is not None
        assert len(plan.uids) == len(plan.weights) == 1
        assert sum(plan.weights) == 1.0
        assert plan.target in ("treasury", "burn")
        assert 0 <= plan.uids[0] < len(HOTKEYS)
        assert isinstance(plan.reason, str)

    def test_plan_is_immutable(self):
        plan = build_im2_plan(HOTKEYS, TREASURY)
        assert isinstance(plan.uids, tuple) and isinstance(plan.weights, tuple)
        with pytest.raises(dataclasses.FrozenInstanceError):
            plan.uids = (0,)

    def test_does_not_mutate_the_hotkey_list(self):
        hotkeys = list(HOTKEYS)
        build_im2_plan(hotkeys, TREASURY, own_uid=VALIDATOR_UID)
        assert hotkeys == HOTKEYS


class TestResolveBurnUid:
    def test_owner_hotkey_index_is_the_burn_uid(self):
        from utils.im2_weights import resolve_burn_uid
        assert resolve_burn_uid(["a", "owner", "b"], "owner") == 1

    @pytest.mark.parametrize("owner", [None, "", "  ", "missing"])
    def test_unknown_owner_gives_none(self, owner):
        from utils.im2_weights import resolve_burn_uid
        assert resolve_burn_uid(["a", "b"], owner) is None
