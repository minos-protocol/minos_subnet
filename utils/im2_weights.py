"""Weights for the second incentive mechanism (IM2, mechanism id 1).

SN107 runs two incentive mechanisms side by side. They share the subnet's
registrations -- one UID table, one set of hotkeys -- but each keeps its own
weights, so a validator submits one vector per mechanism:

  * IM1 (mechanism 0) is the round reward: winner-heavy + pruning dust + burn,
    computed in ``Validator._set_weights_after_round``. Nothing here touches it.
  * IM2 (mechanism 1) pays the app miners' treasury. The whole vector goes to
    the UID currently holding the treasury hotkey.

WHERE THE TREASURY HOTKEY COMES FROM
------------------------------------
``resolve_im2_target`` reads this round's ``/scoring/network-config``:

  * When it carries an ``incentive_mechanisms`` list, that list is
    authoritative. The first entry whose ``mechid`` is the int 1 describes
    IM2. With no such entry, or a ``policy`` other than ``"treasury"``, IM2
    burns. Otherwise the entry's ``treasury_hotkey`` is paid; an entry without
    one burns -- neither the top-level field nor the code default stands in
    for a treasury the platform chose not to name. The entry's ``burn_uid``
    is reported, but never trusted as the burn recipient (see below).
  * A config without that list comes from a platform older than IM2: its
    top-level ``app_miners_treasury_hotkey`` is used, else
    ``DEFAULT_APP_MINERS_TREASURY_HOTKEY``.
  * No config at all this round (platform unreachable): the code default.

WHEN IT BURNS
-------------
Every case that cannot name a payable treasury UID puts 100% on the UID that
currently holds the subnet owner's hotkey (``resolve_burn_uid``). The chain
burns incentive only on keys the owner controls, so any other UID would be
paid, not burned; that is why the recipient is the owner's hotkey read from
chain, never a configured UID. When the owner's hotkey cannot be found, the
caller skips IM2 rather than burn to an unverified UID. A burn happens when:

  * no treasury hotkey resolved (including the platform saying so);
  * the treasury hotkey is not registered on the subnet (e.g. deregistered);
  * the treasury hotkey is this validator's own UID. The chain masks a
    non-owner validator's self-weight out of consensus, so that vector would
    pay nobody while looking like it paid the treasury.

The lookup is an exact string match against the hotkey list the vector is
submitted against. A UID is an index into that list, so it has to come from the
same view of the chain -- a cached hotkey-to-UID map from an earlier block
could name a slot that has since changed hands.

Pure by design: no bittensor import, no chain or platform calls. The caller
supplies the hotkeys and the config; this decides the vector.
"""
from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence, Tuple

IM2_MECHID = 1
IM2_BURN_UID = 0
TREASURY_CONFIG_KEY = "app_miners_treasury_hotkey"
MECHANISMS_CONFIG_KEY = "incentive_mechanisms"
TREASURY_POLICY = "treasury"
# On chain a UID is a u16; a platform burn_uid outside this range is ignored.
MAX_UID = 65535
# The confirmed IM2 payout treasury (SN107 UID 21 when this was set). It is
# still looked up by hotkey every round, so a re-registration at another UID
# needs no change here. Used only when the platform publishes no
# incentive_mechanisms list (a pre-IM2 platform) or cannot be reached.
DEFAULT_APP_MINERS_TREASURY_HOTKEY = "5HNbdVqdpaNLnN8ee7btMR1dgvUSPN8nTTMAPLUZVEQwJY7c"

SOURCE_PLATFORM = "platform"
SOURCE_PLATFORM_TOP_LEVEL = "platform (top-level field)"
SOURCE_PLATFORM_NO_IM2 = "platform: IM2 not defined"
SOURCE_DEFAULT_PRE_IM2 = "code default (platform has no incentive_mechanisms)"
SOURCE_DEFAULT_NO_CONFIG = "code default (network config unavailable)"


@dataclass(frozen=True)
class Im2Target:
    """Who IM2 pays this round, where a burn goes, and where that came from.

    ``treasury_hotkey`` None means burn. ``source`` is for the log line.
    """

    treasury_hotkey: Optional[str]
    burn_uid: int
    source: str


@dataclass(frozen=True)
class Im2Plan:
    """The IM2 vector to submit, and why."""

    uids: Tuple[int, ...]
    weights: Tuple[float, ...]
    target: str  # "treasury" | "burn"
    treasury_hotkey: Optional[str]
    reason: str


def _non_empty_str(value: Any) -> Optional[str]:
    """``value`` stripped, or None when it is not a non-empty string.

    Case is kept: ss58 addresses are case-sensitive.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _is_int(value: Any) -> bool:
    """A real int: bool is an int subclass, and True must not read as mechid 1."""
    return isinstance(value, int) and not isinstance(value, bool)


def resolve_treasury_hotkey(
    network_cfg: Optional[Mapping[str, Any]],
    default: Optional[str] = DEFAULT_APP_MINERS_TREASURY_HOTKEY,
) -> Optional[str]:
    """The treasury hotkey to pay, or None when none is configured.

    The platform's value wins when it is a non-empty string. Anything else
    there -- absent, empty, null, a number -- is treated as not published, and
    the code default applies.

    Kept for backward compatibility. It reads only the top-level field, so it
    does not honour an ``incentive_mechanisms`` block; the validator uses
    ``resolve_im2_target``.
    """
    published = None
    if isinstance(network_cfg, Mapping):
        published = _non_empty_str(network_cfg.get(TREASURY_CONFIG_KEY))
    if published is not None:
        return published
    return _non_empty_str(default)


def resolve_im2_target(
    network_cfg: Optional[Mapping[str, Any]],
    default: Optional[str] = DEFAULT_APP_MINERS_TREASURY_HOTKEY,
) -> Im2Target:
    """IM2's treasury and burn UID from this round's network config.

    See the module docstring for the rules. In short: a list under
    ``incentive_mechanisms`` is authoritative, and anything short of an IM2
    entry with policy ``"treasury"`` and a ``treasury_hotkey`` is a burn; a
    config without that list (a pre-IM2 platform) and no config at all keep
    the earlier behaviour, top-level field then ``default``.
    """
    if not isinstance(network_cfg, Mapping):
        return Im2Target(
            _non_empty_str(default), IM2_BURN_UID, SOURCE_DEFAULT_NO_CONFIG
        )

    mechanisms = network_cfg.get(MECHANISMS_CONFIG_KEY)
    if not isinstance(mechanisms, list):
        published = _non_empty_str(network_cfg.get(TREASURY_CONFIG_KEY))
        if published is not None:
            return Im2Target(published, IM2_BURN_UID, SOURCE_PLATFORM_TOP_LEVEL)
        return Im2Target(_non_empty_str(default), IM2_BURN_UID, SOURCE_DEFAULT_PRE_IM2)

    entry = next(
        (
            m
            for m in mechanisms
            if isinstance(m, Mapping)
            and _is_int(m.get("mechid"))
            and m.get("mechid") == IM2_MECHID
        ),
        None,
    )
    if entry is None:
        return Im2Target(None, IM2_BURN_UID, SOURCE_PLATFORM_NO_IM2)

    burn_uid = entry.get("burn_uid")
    if not (_is_int(burn_uid) and 0 <= burn_uid <= MAX_UID):
        burn_uid = IM2_BURN_UID

    policy = entry.get("policy")
    if policy != TREASURY_POLICY:
        return Im2Target(None, burn_uid, f"platform: policy {policy!r}")

    # Deliberately no fallback to the top-level field or the code default: the
    # platform omits treasury_hotkey exactly when it wants IM2 burned.
    return Im2Target(
        _non_empty_str(entry.get("treasury_hotkey")), burn_uid, SOURCE_PLATFORM
    )


def resolve_burn_uid(
    hotkeys: Sequence[str], owner_hotkey: Optional[str]
) -> Optional[int]:
    """The UID currently holding the subnet owner's hotkey, or None.

    This is the only burn recipient IM2 uses. None when the owner hotkey is
    unknown or not in ``hotkeys``; the caller must then not burn.
    """
    owner = _non_empty_str(owner_hotkey)
    if owner is None:
        return None
    try:
        return list(hotkeys).index(owner)
    except ValueError:
        return None


def _burn(burn_uid: int, treasury_hotkey: Optional[str], reason: str) -> Im2Plan:
    return Im2Plan(
        uids=(burn_uid,),
        weights=(1.0,),
        target="burn",
        treasury_hotkey=treasury_hotkey,
        reason=reason,
    )


def build_im2_plan(
    hotkeys: Sequence[str],
    treasury_hotkey: Optional[str],
    *,
    own_uid: Optional[int] = None,
    burn_uid: int = IM2_BURN_UID,
) -> Optional[Im2Plan]:
    """Decide the IM2 vector against ``hotkeys`` (indexed by UID).

    Returns None only when ``burn_uid`` is not a UID in ``hotkeys``: there is
    then no valid fallback target, and the caller skips IM2 rather than submit
    a vector the chain would reject. Every other case yields a single-UID
    vector with weight 1.0.
    """
    hotkeys = list(hotkeys)
    if isinstance(burn_uid, bool):
        return None
    try:
        burn_uid = operator.index(burn_uid)  # accepts numpy integers too
    except TypeError:
        return None
    if not 0 <= burn_uid < len(hotkeys):
        return None

    treasury = _non_empty_str(treasury_hotkey)
    if treasury is None:
        return _burn(burn_uid, None, "treasury hotkey unset")

    try:
        uid = hotkeys.index(treasury)
    except ValueError:
        return _burn(
            burn_uid, treasury, "treasury hotkey not registered on the subnet"
        )

    if own_uid is not None and uid == own_uid:
        return _burn(burn_uid, treasury, "treasury hotkey is this validator")

    return Im2Plan(
        uids=(uid,),
        weights=(1.0,),
        target="treasury",
        treasury_hotkey=treasury,
        reason=f"treasury hotkey registered at uid {uid}",
    )
