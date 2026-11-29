"""Endpoint contract: /scoring/network-config response bodies -> IM2 vector.

The fixtures in tests/fixtures/platform_network_config/ are bodies the endpoint
serves (see that folder's README.md). If its IM2 fields change, update them; these
tests then show what the validator would do with each shape.
"""
import json
from pathlib import Path

import pytest

from utils.im2_weights import build_im2_plan, resolve_burn_uid, resolve_im2_target

FIXTURES = Path(__file__).parent / "fixtures" / "platform_network_config"
TREASURY = "5HNbdVqdpaNLnN8ee7btMR1dgvUSPN8nTTMAPLUZVEQwJY7c"
# UID 0 = owner (burn), treasury at UID 21 as on SN107 today, 30 UIDs total.
HOTKEYS = [f"5Owner{'x' * 42}"] + [f"5Miner{i:02d}{'y' * 40}" for i in range(1, 30)]
HOTKEYS[21] = TREASURY
IM1_FIELDS = {"burn_rate", "burn_uid", "winner_weight", "dust_top_n", "dust_decay"}


def _load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _plan(cfg, hotkeys=HOTKEYS):
    # As the validator does: the burn recipient is the owner's current UID,
    # never the response's burn_uid.
    target = resolve_im2_target(cfg)
    burn_uid = resolve_burn_uid(hotkeys, hotkeys[0])
    return target, build_im2_plan(hotkeys, target.treasury_hotkey, burn_uid=burn_uid)


@pytest.mark.parametrize(
    "case, uid, kind",
    [
        ("default", 21, "treasury"),
        ("mechanism_count_1", 0, "burn"),
        ("treasury_blank", 0, "burn"),
        ("treasury_bad_checksum", 0, "burn"),
        ("im2_burn_uid_7_treasury_blank", 0, "burn"),  # burn_uid 7 is not trusted
        ("pre_im2", 21, "treasury"),  # old platform: code default treasury
    ],
)
def test_platform_bodies_give_the_intended_im2_vector(case, uid, kind):
    target, plan = _plan(_load(case))
    assert plan is not None
    assert plan.uids == (uid,)
    assert plan.weights == (1.0,)
    assert plan.target == kind


def test_default_body_is_authoritative_platform_source():
    target, _ = _plan(_load("default"))
    assert target.source == "platform"
    assert target.treasury_hotkey == TREASURY


def test_no_config_uses_code_default_treasury():
    target, plan = _plan(None)
    assert target.treasury_hotkey == TREASURY
    assert plan.uids == (21,)


def test_treasury_deregistered_burns_to_uid_0():
    hotkeys = list(HOTKEYS)
    hotkeys[21] = "5SomeoneElse" + "z" * 36
    _, plan = _plan(_load("default"), hotkeys)
    assert plan.uids == (0,) and plan.target == "burn"


@pytest.mark.parametrize("case", sorted(p.stem for p in FIXTURES.glob("*.json")))
def test_every_platform_body_still_carries_the_im1_fields(case):
    assert IM1_FIELDS <= set(_load(case))
