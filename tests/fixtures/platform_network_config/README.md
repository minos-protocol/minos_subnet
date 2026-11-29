# `/scoring/network-config` fixtures

Response bodies of the public `GET /scoring/network-config` endpoint, used by
`tests/test_im2_platform_contract.py` to check that each shape the platform can
serve gives the IM2 (mechanism 1) vector the validator expects, and that the
IM1 reward fields are still present. `updated_at` is removed so the files are
stable; values other than the IM2 fields are illustrative, not live settings.

| File | IM2 in the response | Expected IM2 vector |
|---|---|---|
| `default.json` | `incentive_mechanisms` with IM2 `policy: treasury`, `burn_uid: 0` and a `treasury_hotkey` | 100% to the treasury's UID |
| `mechanism_count_1.json` | `incentive_mechanisms` lists IM1 only | burn to the subnet owner's UID |
| `treasury_blank.json` | IM2 entry with no `treasury_hotkey` | burn to the subnet owner's UID |
| `treasury_bad_checksum.json` | IM2 entry with no `treasury_hotkey` (the platform rejected an invalid address) | burn to the subnet owner's UID |
| `im2_burn_uid_7_treasury_blank.json` | IM2 entry with `burn_uid: 7` and no `treasury_hotkey` | burn to the subnet owner's UID; `burn_uid: 7` is ignored |
| `pre_im2.json` | no `incentive_mechanisms` (a platform from before IM2) | the validator's default treasury |

If the endpoint's IM2 fields change, update these files to match what it serves.
