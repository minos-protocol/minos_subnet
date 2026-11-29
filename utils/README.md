# Minos Utils

This folder contains all the genomics processing tools used by miners and validators.

## Overview

The utils folder's main modules are:

```text
utils/
├── scoring.py            # Validates and scores VCF results
├── weight_tracking.py    # Tracks miner performance over time
├── file_utils.py         # Downloads and manages data files
├── platform_client.py    # Platform API client for miners/validators
├── subset_scoring.py     # Subset scoring helpers (assignments, deadlines)
├── config_loader.py      # Config file loading for miner templates
├── path_utils.py         # Safe filesystem paths for round directories
├── bt_compat.py          # Bittensor SDK compatibility shim
├── config_commit.py      # Miner-side config commitments and ledger
├── reward_normalization.py # One reward-eligible hotkey per coldkey
├── scoring_version.py    # Resolves which scoring version applies
└── submission_payment.py # Paid resubmission policy, ledger and ceilings
```

## Module Details

### 1. Scoring (scoring.py)

**Purpose:** Validates miner VCF files against ground truth using hap.py.

**Main Classes:** `HappyScorer`, `AdvancedScorer`

```python
from utils import HappyScorer, AdvancedScorer

scorer = HappyScorer()

# Run hap.py validation
results = scorer.score_vcf(
    truth_vcf="merged_truth.vcf.gz",
    query_vcf="miner_output.vcf",
    reference_fasta="datasets/reference/chr20/chr20.fa",
    confident_bed="confident_regions.bed"
)
# Returns:
# {
#   'f1_snp': 0.95,
#   'f1_indel': 0.88,
#   'precision_snp': 0.96,
#   'recall_snp': 0.94,
#   'weighted_f1': 0.933
# }

# Compute advanced score
score = AdvancedScorer.compute_advanced_score(results)
# Returns: 87.5 (on 0-100 scale)
```

### 2. Weight Tracking (weight_tracking.py)

**Purpose:** Tracks current-round miner scores, recent-window participation eligibility, and winner-heavy pruning dust weights.

**Main Class:** `ScoreTracker`

```python
from utils import ScoreTracker

tracker = ScoreTracker()

# Update a miner's score
tracker.update(hotkey="5xxx...", raw_score=0.92)

# Get absolute miner weights before the validator adds burn.
# Reward params are read live from /scoring/network-config (values below are the
# current policy — check network-config for the latest).
weights = tracker.get_winner_heavy_pruning_dust_weights(
    miner_hotkeys=["5xxx...", "5yyy..."],
    burn_rate=0.0,
    winner_weight=0.9,
    dust_top_n=20,
    dust_decay=0.8,
)
# Returns: {hotkey: weight} mapping
```

**Algorithm:**

1. **Round Score:** current-round AdvancedScorer `combined_final` only.
2. **Participation Gating:** 5 valid scored rounds in the last 20 required; the current round counts.
3. **Winner-Heavy Pruning Dust:** eligible rank #1 gets winner weight, ranks #2-#`dust_top_n` (currently #20) split dust.
4. **Burn Remainder:** validator sends unallocated weight to the burn UID.

This is IM1 (mechanism 0). IM2 (mechanism 1) is decided separately by `im2_weights.py`.

### IM2 Weights (im2_weights.py)

**Purpose:** Decides the IM2 (mechanism 1) vector: 100% to the UID holding the app miners' treasury hotkey, else 100% to the UID holding the subnet owner's hotkey (a burn). Pure: no chain or platform calls.

```python
from utils.im2_weights import resolve_im2_target, resolve_burn_uid, build_im2_plan

target = resolve_im2_target(network_cfg)                     # treasury hotkey from /scoring/network-config
burn_uid = resolve_burn_uid(metagraph_hotkeys, metagraph_owner_hotkey)  # owner's UID, same sync as the hotkeys
plan = build_im2_plan(metagraph_hotkeys, target.treasury_hotkey,
                      own_uid=my_uid, burn_uid=burn_uid)
# plan.uids == (21,), plan.weights == (1.0,), plan.target == "treasury"   (or "burn" -> owner's UID)
```

The platform's `incentive_mechanisms` block is authoritative; `DEFAULT_APP_MINERS_TREASURY_HOTKEY` is used only when the platform does not publish one or is unreachable. `bt_compat.set_weights(..., mechid=1)` submits it on mechanism 1 and never lets the `mechid` be dropped.

### 3. File Utils (file_utils.py)

**Purpose:** Downloads and manages genomic data files.

**Main Functions:**

```python
from utils import download_file
from utils.file_utils import download_file_verified, download_file_with_fallback

# Download a file with caching
download_file(
    url="https://example.com/data.bam",
    local_path="datasets/bams/data.bam",
    use_cache=True
)

# Download with SHA256 verification
download_file_verified(
    url="https://example.com/data.bam",
    local_path="datasets/bams/data.bam",
    expected_sha256="abc123..."
)

# Download with automatic fallback to a backup URL
download_file_with_fallback(
    primary_url="https://hippius.example.com/data.bam",  # tried first
    local_path="datasets/bams/data.bam",
    backup_url="https://s3.amazonaws.com/.../data.bam",  # fallback if primary fails
    expected_sha256="abc123..."
)
```

**Features:**

- Automatic caching
- SHA256 verification: every file with a published digest is checked. A
  mismatching cache is discarded and re-fetched; on a fresh download the backup
  URL is tried before anything is accepted, and a mismatch that survives that is
  logged. Set MINOS_ENFORCE_DOWNLOAD_SHA256 to reject it outright instead
- HTTP and presigned URL support
- `MINOS_DOWNLOAD_SOCKET_TIMEOUT` (default 60): per-socket-operation timeout for
  every round-data download. A stall longer than this aborts the download and
  the round fails for that neuron — raise it on a high-latency link
- Primary/backup URL fallback. The order is chosen by the caller from
  `STORAGE_PRIMARY_BACKEND` (`hippius` by default, or `aws_s3`); file_utils
  receives the two URLs already ordered

### 4. Platform Client (platform_client.py)

**Purpose:** API client for communicating with the Minos Platform.

**Main Classes:** `MinerPlatformClient`, `ValidatorPlatformClient`

#### Miner Client

```python
from utils import MinerPlatformClient, PlatformConfig

config = PlatformConfig(base_url="http://localhost:8000")
client = MinerPlatformClient(keypair=my_keypair, config=config)

# Poll for active round (returns presigned BAM URL when round is open)
round_status = await client.get_round_status()

# Submit variant calling config (no VCF — validators re-run the config)
await client.submit_config(round_id="uuid", tool_name="gatk", tool_config=my_config)
```

#### Validator Client

```python
from utils import ValidatorPlatformClient, PlatformConfig

config = PlatformConfig(base_url="http://localhost:8000")
client = ValidatorPlatformClient(keypair=my_keypair, config=config)

# Get rounds ready for scoring
rounds = await client.get_scoring_rounds()

# Get all miner submissions for a round (includes presigned truth VCF URL)
submissions = await client.get_round_submissions(round_id="uuid")

# Submit score after hap.py validation
await client.submit_score(
    round_id="uuid",
    miner_hotkey="5xxx",
    snp_f1=0.95,
    snp_precision=0.96,
    snp_recall=0.94,
    indel_f1=0.88,
)
```

**Features:**

- Canonical request signing (each request includes `signature` over `METHOD|PATH|BODY_HASH|TIMESTAMP|NONCE`, plus a unique `nonce`)
- Round-based scoring API

## How They Work Together

### Validator Workflow

```text
1. ValidatorPlatformClient.get_scoring_rounds()
   |
2. ValidatorPlatformClient.get_assignment()
   ValidatorPlatformClient.get_round_submissions()
   download_file_with_fallback() -> fetch BAM, truth VCF, mutations VCF
   |
3. load_template() -> template.variant_call()
   (Run assigned miner's variant calling config)
   |
4. HappyScorer.score_vcf()
   AdvancedScorer.compute_advanced_score()
   |
5. ValidatorPlatformClient.submit_score()
   upload audit VCFs + optional variant-results pointer
   |
6. ScoreTracker.update()
   |
7. After scoring deadline:
   ValidatorPlatformClient.get_backfill_scores()
   ScoreTracker.record_round(personal + backfilled hotkeys)
   |
8. ScoreTracker.get_winner_heavy_pruning_dust_weights()
   ValidatorPlatformClient.submit_weight_history()
   set_weights() on Bittensor if validator is registered
```

### Miner Workflow

```text
1. MinerPlatformClient.get_round_status() -> poll for active round + presigned BAM URL
   |
2. download_file_with_fallback() -> fetch BAM
   |
3. execute_template() (GATK/DeepVariant/BCFtools via Docker)
   |
4. MinerPlatformClient.submit_config()
```

## Dependencies

| Module | Requires |
|--------|----------|
| scoring.py | Docker (hap.py, bcftools) |
| weight_tracking.py | (standard library only) |
| file_utils.py | urllib (stdlib), boto3 (optional, for authenticated S3), tqdm (optional, for progress bars) |
| platform_client.py | httpx, bittensor_wallet |
| path_utils.py | (standard library only) |

## Import Guide

```python
# Scoring
from utils import HappyScorer, AdvancedScorer

# Weight tracking
from utils import ScoreTracker

# File utilities
from utils import download_file

# Path utilities
from utils import safe_round_dir_name

# Platform client
from utils import (
    PlatformConfig,
    MinerPlatformClient,
    ValidatorPlatformClient,
    PlatformClientError,
    AuthenticationError,
)
```

## Troubleshooting

### hap.py Issues

| Symptom | Fix |
|---------|-----|
| No summary CSV created | Verify VCF files are valid - a simple check is to run bcftools index {file_name}.vcf.gz |
| SDF not found | Create SDF with `rtg format` |
| Return code 1 | Often just warnings, check if CSV exists |

### Platform Client Issues

| Symptom | Fix |
|---------|-----|
| 401 Unauthorized | Invalid signature or hotkey not registered on metagraph |
| 409 Conflict | Round not open for submission (already scored or closed) |
| Connection refused | Check PLATFORM_URL |

## Learn More

- See `neurons/` for how these modules are used
- See `base/` for configuration options
- Check [main README](../README.md) for full documentation
