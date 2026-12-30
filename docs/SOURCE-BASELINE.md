# Source exposure and syndication baseline

30 December 2026 · M1-321 · [Preregistered questions and analysis](SOURCE-ALPHA.md)

Of 406 resolved forecasts selected by the A0 specification, **387 passed** the replay
checks. The other 19 questions opened before the model entered service. This is a
read-only census of the original forecasts. No replay results were generated or examined.

## How much evidence repeats?

| Measure | Count |
|---|---:|
| Documents supplied | 5,499 |
| Distinct clusters within packets, summed | 5,307 |
| Packets with an exact content hash repeat | 45 |
| Packets with a multi-document cluster, eligible for A4 | 94 |
| Multi-document clusters | 133 |
| Cited documents | 1,626 |
| Cited clusters | 1,609 |
| Clusters cited via multiple copies | 13 |
| Unsupplied citations | 0 |

The title rule makes 49 packets eligible that no exact hash does. Review those title-only
links for false matches before pricing A4. A repeated headline could be an updated report or
a recurring series. Conversely, a rewrite can escape both matching rules.

**76** groups share a joining headline within a packet and hold at least two distinct
content digests. All members had publication times. In 12 groups the earliest and latest were
over 24 hours apart, including nine over 72 hours apart. One group mixed providers. Audit the
nine first. Time gaps alone cannot distinguish later syndication from a material revision.

The named resolution host appeared in 286 packets and was cited in 171. The other 101
packets had named hosts but lacked a matching document. A host match says nothing about
whether the correct page or release was found.

## How many questions expose each publisher class?

| Class | Supplied | Cited |
|---|---:|---:|
| Unlabelled | 345 | 223 |
| National news | 316 | 196 |
| Specialist | 207 | 133 |
| Official | 147 | 101 |
| Aggregator | 119 | 68 |
| Wire | 109 | 52 |
| Local news | 103 | 47 |
| Social | 48 | 20 |
| Forecasting platform | 32 | 0 |
| Reference | 28 | 15 |

Count each class once per question in each column. Classes overlap. Reference currently
falls below the preregistered 30-question threshold for RQ2. These are exposure and declared
use only. Even a perfectly accurate bank forecast may add no value if the model already
knows the same facts from other sources. Keep Polyberg's direct BoC forecast errors separate
from the paired score differences here.

## Reproduce

From this worktree with its own environment, point at the original ledger and its
matching configuration so the artifact paths resolve. The working directory must
contain experiments/arms/a0-control.json and the matching prompt archive.

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -m whiskeyjack_bot.experiment.source_baseline \
  --config ../whiskeyjack-bot/config/tournament.yaml \
  --ledger ../whiskeyjack-bot/data/whiskeyjack_bot.sqlite3
```

The command uses one read transaction and prints aggregates only. It opens no experiment
store. The population grows and publisher labels may change. The eligible fingerprint
hashes the ordered, concatenated ASCII forecast digests, independent of later labels.

- A0 spec SHA-256 `ff4fdbb66f8d65aea73c698cbcd15a7343de91959c9711da8f55e3a8e7851669`
- Eligible forecast fingerprint `c18a4c298e377e970475d94d72d5f77b115cd921f1856ca732cc33cc2a1c18ca`

## Rule for the replay harness

Use `"labeller": "syndication-v1"` for cluster subsets, cluster removal and
syndication collapse. Within one packet, join documents sharing a SHA-256 digest
or an equal headline of at least 40 characters after case folding and whitespace
collapse. Take connected components, including singletons. The minimum original
source ID in numeric order names each component and is the representative for A4.
The length threshold is a heuristic chosen to avoid merging generic short titles.
Use a new labeller name if the rule changes. No stored document, packet hash,
live model input, approval or study amendment changes.
