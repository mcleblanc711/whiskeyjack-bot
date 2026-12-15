# Source exposure and syndication baseline

15 December 2026 · M1-321 · [Preregistered questions and analysis](SOURCE-ALPHA.md)

Of 347 resolved forecasts selected by the A0 specification, **328 passed** the replay
checks. The other 19 questions opened before the model entered service. This is a
read-only census of the original forecasts. No replay results were generated or examined.

## How much evidence repeats?

| Measure | Count |
|---|---:|
| Documents supplied | 4,591 |
| Distinct clusters within packets, summed | 4,424 |
| Packets with an exact content hash repeat | 35 |
| Packets with a multi-document cluster, eligible for A4 | 80 |
| Multi-document clusters | 113 |
| Cited documents | 1,402 |
| Cited clusters | 1,385 |
| Clusters cited via multiple copies | 13 |
| Unsupplied citations | 0 |

The broader title rule flags 45 additional packets. Review those title-only links for
false matches before pricing A4. A repeated headline could be an updated report or a
recurring series. Conversely, a rewrite can escape both matching rules.

An additional check on the same eligible fingerprint found **70** groups with a
matching long headline and at least two distinct content digests. Group by packet
and normalized headline before transitive closure for this check. All members had
publication times. In 11 groups the earliest and latest were over 24 hours apart,
including nine over 72 hours apart. None mixed providers. Audit the nine first.
Time gaps alone cannot distinguish later syndication from a material revision.

The named resolution host appeared in 238 packets and was cited in 143. The other 90
packets had named hosts but lacked a matching document. A host match says nothing about
whether the correct page or release was found.

## How many questions expose each publisher class?

| Class | Supplied | Cited |
|---|---:|---:|
| Unlabelled | 287 | 172 |
| National news | 272 | 177 |
| Specialist | 189 | 123 |
| Official | 139 | 95 |
| Aggregator | 105 | 62 |
| Wire | 100 | 47 |
| Local news | 98 | 46 |
| Social | 37 | 14 |
| Reference | 26 | 14 |
| Forecasting platform | 16 | 0 |

Count each class once per question in each column. Classes overlap. Reference and
forecasting platforms currently fall below the preregistered 30-question threshold for
RQ2. These are exposure and declared use only. Even a perfectly accurate bank forecast
may add no value if the model already knows the same facts from other sources. Keep
Polyberg's direct BoC forecast errors separate from the paired score differences here.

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
- Eligible forecast fingerprint `3236ce72d6ee70c3c30a9551f46e084e3404825f7d765cf62a9aac96cd03ae38`

## Rule for the replay harness

Use `"labeller": "syndication-v1"` for cluster subsets, cluster removal and
syndication collapse. Within one packet, join documents sharing a SHA-256 digest
or an equal headline of at least 40 characters after case folding and whitespace
collapse. Take connected components, including singletons. The minimum original
source ID in numeric order names each component and is the representative for A4.
The length threshold is a heuristic chosen to avoid merging generic short titles.
Use a new labeller name if the rule changes. No stored document, packet hash,
live model input, approval or study amendment changes.
