# Milestone 5 implementation notes: experiments and attribution analysis

Running record of the experiment track's decisions and deviations, in the spirit of
`docs/M1-NOTES.md` and `docs/M4-NOTES.md`. M5-804's attribution report predates this file and its
notes stay in `docs/M4-NOTES.md`. This file starts with M5-806 because the experiment track
(M5-805 paired report, M5-806 replay harness, M5-807 source census, and the source-alpha arms of
D63) will accumulate here, and `docs/M4-NOTES.md` is about resolution and scoring.

## M5-806 — Replay experiment harness: never-submittable forecasts from stored packets

Wave 27 (owner decisions 2026-11-15; D62, D63). The ledger holds the exact research packet behind
every resolved forecast, retrieved before the outcome existed. This item adds the instrument that
asks what the forecast would have been under one controlled change, and records the answer where
it can never be submitted. Arm A0 (three control samples) decides sample aggregation (M1-410) and
the calibration fit (M1-515); A1 to A6 are the source-alpha study (`docs/SOURCE-ALPHA.md`); A9
tests the prompt 1.6.0 candidate (M1-411).

### Delivered

- `src/whiskeyjack_bot/experiment/`:
  - `spec.py`: `ArmSpec`, `load_arm_spec`, `arm_sha256`, `MAX_EXPERIMENT_CEILING_USD`.
  - `transforms.py`: `apply_transform`, `ArmDocument`, the labeller interfaces.
  - `fidelity.py`: `check_record`, the AC3 gate and the AC6 leakage guard.
  - `arm_store.py`: the store, its schema, `append_arm_sample`, `read_arm_samples`.
  - `runner.py`: `prepare_arm`, `run_arm`, `check_arm`.
  - `store_schema_001.sql`.
- `whiskeyjack-bot experiment run --spec --ledger --store --config --ceiling-usd [--dry-run]`.
- Arm specs: `experiments/arms/smoke.json` (8 records, one sample) and
  `experiments/arms/a0-control.json` (A0: every record, three samples). Nothing on this branch
  runs either.
- `prompts/archive/forecaster-tournament-1.2.0.md` and `-1.4.0.md`: byte-identical copies of
  the tournament prompts the live records were made under, recovered from `dc3c729` and
  `c3b0260`. Their sha256s are the ledger's `f72a6818…` and `00efd302…`.
- Additive seams in live modules. Each one's default is pinned against bytes captured before the
  change (`tests/unit/test_experiment_seams.py`):
  - `forecast/priced.py`: `ReasoningEffort`, a `reasoning_effort` keyword on `build_request`
    and `PricedClient`, and `MODEL_IN_SERVICE`;
  - `forecast/generate.py`: a `model_input_transform` keyword;
  - `forecast/inputs.py`: `require_transformed_input`;
  - `tournament_state.py`: `BudgetExhausted`.
- No migration, no dependency, no `AppConfig` field (AC9).

### What was established by execution before designing

Measured read-only on the live ledger (`mode=ro`), 2026-11-17.

- **Population.** 229 records: the attribution report's rule (latest posted version per
  question, test tournaments excluded) restricted to a real resolution. By model and prompt, 19
  are Sol on 1.2.0 (33122), 152 Astra on 1.2.0, and 58 Astra on 1.4.0. All 229 ran at medium
  effort.
- **The full request rebuilds.** For all 291 non-test records, D56's recipe rebuilds the stored
  user message byte for byte. The full OpenRouter body also digests to a live `model_started`
  journal scope: the system message is the prompt by sha256, the effort is medium for 1.2.0 and
  1.4.0 and high for 1.5.0. So the strict reading of AC3 is achievable.
- **The gate on the population.** `experiment run --dry-run` against the live ledger, on this
  branch: 229 selected, 19 `model_not_in_service`, **210 passed, every one at medium effort**. The
  live database and WAL were byte-identical afterwards and no store was created.
- **Open times.** Every 33122 question opened between 2026-09-07 and 09-10, and every Astra
  question on or after 09-21. The in-service guard therefore turns away exactly the Sol era, and
  no record sits near the cutoff: the guard's verdict is the same anywhere from 09-11 to 09-20.
- **What the stored request is.** `forecast_records.raw_output_path`'s `request` is only the user
  message (`render_model_input`). The system message is identified by `prompt_sha256` alone. The
  effort is in no record field and in `model_response` only from M1-367 (schema 1.1.0) on.

### Decision — the strict fidelity gate: the full body, not only the user message, and why

AC3 says the record's request is rebuilt "under the record's own prompt and settings" and
compared with "the stored live request". The artifact's `request` is the user message, which
does not depend on the prompt or the effort, so a gate on it alone would check the packet and
never the prompt or the settings the AC names. Under the stricter-reading rule the gate checks
four things, each with its own reason code:

1. The `research_checkpoint` run ids reproduce `research_packet_sha256` under the worker's
   freshness filter at the record's instant.
2. The rebuilt user message, redacted as the artifact writer redacts, equals the artifact's
   `request`.
3. The prompt bytes the record's `prompt_sha256` names are available.
4. `build_request` over that system message, the rebuilt user message and some member of the
   effort vocabulary digests to a live `model_started` scope under the record's own project.

The effort that matches is the record's measured control effort. It is cross-checked against
`model_response.reasoning_effort` where that field exists. Measured, all 210 Astra-era records
pass at medium, which is the fact the plan's "controls are re-run" rule rests on.

The prompt bytes come from the configured prompt directory, the arm's prompt directory, and each
one's `archive/`. Two old tournament prompts are committed there, byte-identical from git.
Recovering them at run time with `git show` would make the gate depend on the checkout being a
repository with that history.

### Decision — one store file with its own journal (owner decision on AC7, 2026-11-17)

AC5 requires spend through the priced client. The priced client reserves through
`tournament_state.Budget`, which journals into a table named `tournament_events`, hard-coded in
`tournament_state`. The posting path reads a table of that name in the live ledger. AC7 says
the store holds no table those paths read. The owner chose this reading:

- The store carries its own copy of migration 012's table, index and two append-only triggers.
  012's `submission_reserve_whole_question` trigger is left out, because it references
  `forecast_records`.
- An insert trigger admits only the eight spend and model-call kinds, so no activation, intent
  or confirmation can be written there.
- The posting path never opens the store, which holds no `forecast_records`, approval or
  submission table.

`test_the_store_holds_no_table_the_posting_path_reads` asserts the intersection with the live
schema is exactly `{"tournament_events"}`. `test_the_store_journal_table_is_migration_012s`
compares the DDL.

Alternatives offered and declined: two files (an arm store and a sibling spend journal); making
the journal's table name a parameter throughout `tournament_state`, the money-critical live
module.

### Decision — the ceiling is cumulative per arm, at most USD 400 (owner decision, 2026-11-17)

Every (arm, record, sample) has its own budget scope, because the priced client's replay cache
is keyed `scope:digest`. One scope for two samples of one request would be one purchase served
twice. Every scope of an arm reserves under one series whose id is the arm's sha256 and whose
ceiling is `--ceiling-usd`, so the ceiling is the arm's total over every run.

A rerun after a ceiling stop, or after a crash, spends only what remains. A later run may raise
the ceiling explicitly. `MAX_EXPERIMENT_CEILING_USD = 400` is a code constant, for the reason
`MAX_ACTIVATION_BUDGET_USD` is one: the limit must not live in a file the operator edits to
authorize the spend. A2, the six-subset arm, is about USD 340.

The reservation is the existing `Budget.reserve`, unchanged. Its threshold alerts go through
`notify.emit`, which is a no-op with no notifier installed, and the harness installs none.

### Decision — the store may not sit beside the live ledger, and why

`Budget.reserve` writes each reservation's witness twice: under the budget root, and under
`guard_root(conn)`, which is the store file's directory plus `.posting-guard`. The live worker's
`check_storage` looks up every file in *its* guard directory in its own journal and stops the
worker on one it lacks ("storage restore detected").

So a store at `data/arms.sqlite3` would stop the worker on its next poll. `require_store_location`
refuses three placements:

- a store whose directory is the live ledger's;
- a store that is the ledger file itself;
- a store whose directory, or its `-files` directory, is the live artifact root.

`test_the_live_ledger_is_never_opened_for_writing` runs the live `check_storage` after a full run
and requires it to pass. The default location is `data/experiments/`. Found by the plan-stage
design check, before any code.

### Decision — the arm binds to its generation settings and to a frozen selection

`arms` records two things at an arm's first run beside its spec:

- **Settings.** A digest of everything `generate_forecast` reads from configuration that the spec
  does not name: the model call's bounds, the forecast bounds and rules, the numeric
  calibration, and the freshness window the gate rebuilds with. A later run under other settings
  is refused, because its rows would not be one arm's.
- **Selection.** The ordered list of control record ids, so a resumed arm never admits a question
  resolved after it started. SOURCE-ALPHA: "each arm runs once over the population as it stands
  when the arm starts". Extending an arm at 450 resolved questions is Deferred.

### Decision — the transform is applied at the spending site and held to one rule there

`generate_forecast` builds the reasoning packet itself, numbering the documents over the whole
packet. A transform receives that numbered packet and returns the one the model is shown.
`inputs.require_transformed_input` holds the result to a structural rule before any spend:

- same plain type, re-validated;
- every non-document field unchanged, the cutoff included;
- `sources` a subsequence of the base in base order;
- the rendered documents exactly those `sources` names, each a base document with at most
  `publisher` and `url` changed.

Because `sources` is what the attribution check reads, a citation of a dropped document is
refused (`test_a_dropped_documents_citation_is_refused_by_the_attribution_check`). An empty
subset turns the must-cite rules off rather than failing every reply. The property
`test_the_spending_site_accepts_every_transforms_output` makes the two layers agree.

The runner builds the transformed input before the call, to hash it and to apply the post-cutoff
guard. It passes it in as a function of the base, so the spending site also confirms the gate's
base and its own are one packet.

### Decision — randomness is a hash, not a generator

A draw is the first 64 bits of `sha256(canonical([seed, question_id, sample_index, key]))` over
2**64. `random.Random`'s algorithms are not a documented compatibility promise across Python
versions, and a hash keyed on the document makes the subset independent of the order documents
arrive in. The sample index is A2's subset index. The shuffle sorts by the same draw.

### Decision — smaller choices, stated so they are not proposed as findings

- **Spec format: JSON.** PyYAML's construction stage raises outside its own hierarchy (M1-308,
  M0-007), and a spec is short. NaN, Infinity and overflowing numbers are refused.
- **Spec hash: the whole validated spec**, its label and prompt path included; any edit is a new
  arm. Sets must be written sorted and without repeats, so one arm has one spelling. Effort is not
  in `RecordedModelSettings`, so a record's `forecast_sha256` does not cover it; the arm sha256 on
  every row is what binds it.
- **Effort is a keyword** on `build_request` and `PricedClient`, defaulting to the constant. The
  worker passes nothing, so its bodies and every live cache scope are unchanged; the pinned
  digests prove it. The vocabulary is closed (`low`, `medium`, `high`).
- **`BudgetExhausted(TournamentError)`** at the round and series refusals, so a run stops cleanly
  on exactly the ceiling and fatally on every other journal refusal. This follows the
  `AskNewsSubcapReached` precedent; every existing catcher is unchanged.
- **Record-major order**, so a ceiling stop leaves complete records for a prefix, in record order
  (SOURCE-ALPHA "Budget").
- **The arm record's `generated_at` is the control's instant**, because it is the request's
  `as_of`, which the reply must echo. The replay's wall-clock time is the row's `created_at_utc`.
- **The row keeps two hashes**: the kept documents' packet hash, and the sha256 of the exact user
  message. `packet_sha256` ignores order and rendering, so a shuffle or a mask would otherwise
  read as the control.
- **Cost is integer micro-USD**, from the store's journal: settled actual, None while any
  reservation is held. Billed calls are the `cost_reserved` count, never
  `generation.invocations`, which counts cache replays (M1-315).
- **Credential first.** The CLI checks the credential and the priced call's model bounds before
  the store is touched. Inside `PricedClient.invoke` a missing key surfaces only after
  `model_started` is written, which would leave that sample's scope refusing every later purchase
  as an unknown outcome.
- **One run at a time**: an exclusive `fcntl` lock on `<store>.lock`. `tournament.worker_lock` is
  off limits, because `tournament` imports the posting path.
- **`mask_publisher`** replaces `publisher` (a missing one stays missing) and the URL's scheme and
  host. Tokens are keyed by `host_identity` and the publisher string, numbered by first appearance
  in source-id order; path and query are kept. These are the only two fields `_document_input`
  renders that name a publisher.
- **In-service registry.** Astra at 2026-09-11T00:00Z, the end of the day M1-408 read OpenRouter's
  listing; an earlier provider release only makes it stricter. Sol is not registered, so a Sol arm
  is refused for every question rather than admitted on a guess.

### Deviation — the cluster and publisher-class transforms are built but not wired (AC4)

AC4 lists `drop` by source cluster or publisher class, and `collapse_syndication`, among the
transforms that "ship as pure functions with a property pass". They do. But the clusters are
M1-321's and the classes M1-369's, and both rows are Not Started.

These kinds therefore take a labeller by name, are property-tested against synthetic labellers,
and are refused by the CLI before anything is spent. The refusal names the backlog items. The
brief settled this ("build the transforms against an interface … say which wait").

| Wired now | Waiting for a labeller |
| --- | --- |
| identity, no_research, drop_provider, mask_publisher, shuffle_order, random_subset(document) | drop_cluster, drop_publisher_class, collapse_syndication, random_subset(cluster) |

### Rejected — and why not

- **Replay rows in the live ledger.** D62: a live migration stops the worker until `init-ledger`,
  and it mixes bulk experiment writes with the posting path.
- **Reading the stored live forecast as the control.** D62: live forecasts before 2026-11-11 were
  made at medium effort and older prompts. The control is the identity arm, re-run.
- **A cross-family arm before in-service dates exist.** The leakage rule cannot be applied
  without a date, so the spec refuses a model with none.
- **Accepting `submission_policy`'s legacy packet rules** (unfiltered, `without_future`). The
  population contains no record made under them, and a gate that accepts three rules is three
  times the surface for a coincidental match.
- **Importing `submission_policy` for the rebuild.** It is on the posting path (AC7).
- **A per-invocation ceiling.** Rejected by the owner: one arm could spend several ceilings'
  worth across reruns.
- **Seeding Python's `random`.** See the randomness decision.
- **Recovering old prompts with `git show` at run time.** See the fidelity decision.

### Deferred (do not read the absence as an omission)

- **Wiring the cluster and class labellers**, when M1-321 and M1-369 merge.
- **Extending an arm to newly resolved questions** at the 450-question analysis point
  (SOURCE-ALPHA "Analysis points"). Today a resumed arm uses its frozen list, so extension needs
  an explicit operation.
- **Scoring arm forecasts.** M5-805 (the paired report) reads `read_arm_samples`.
- **Refusing purchases when a store is reopened after a restore** (**M5-808**, filed from review
  round 1). The live worker runs `check_storage` before purchasing; the store does not yet. The
  row records one design constraint: two stores in one directory share a `.posting-guard`.
- **Locale-rendering (lens) arms.** `generate_forecast` refuses a transform combined with
  `render_locales`. The lens returns as a live labelled arm (M1-614).

### Standing risk — not verifiable offline

- **The provider may change the model behind an identifier.** Every row stores the model
  identifier OpenRouter reported for each billed call, so a change between arms is visible in the
  data, not prevented.
- **Request redaction could hide a real difference.** The gate compares the rebuilt message after
  `redact_secrets`, as the artifact was written. A secret value appearing in a document would be
  redacted on both sides. The full-body digest is taken over the unredacted rebuild, so a
  difference there still fails `call_not_reproduced`.
- **Masking is partial.** Titles and summaries can still name the publisher, and AC4 forbids
  editing content. A3 measures "publisher and host masked", not "publisher unknowable".
- **The archive is only as complete as its files.** A record under a prompt with no archived copy
  is excluded as `prompt_unavailable` and counted. It is never silently admitted.

### AC9 — no AppConfig field, no live migration, the activation not retired

Checked on the branch:

- `git diff origin/master -- src/whiskeyjack_bot/config.py src/whiskeyjack_bot/migrations/` is
  empty.
- `tournament_state.bindings(load_config("config/tournament.yaml"))` gives the same values on
  master (`5af4776`) and on this branch: `config_sha256` `3d35d5238de9ab48…`, `prompt_sha256`
  `cbcd738dd8104780…`.

The live modules this branch touches gain only keywords with unchanged defaults, a new constant
and a new exception subclass, and the worker loads them at its next poll. That is not a deploy:
no migration and no config change, so the activation is not retired.

### Property tests

- `tests/property/test_arm_spec_properties.py`:
  - the loader raises only `ExperimentError` on arbitrary JSON and arbitrary bytes;
  - the hash is stable across the persisted form and ignores key order, whitespace and number
    spelling;
  - non-canonical sets are refused;
  - every field is inside the hash;
  - a planted canary never reaches a refusal;
  - the strategy reaches every transform kind.
- `tests/property/test_transform_properties.py`:
  - a transform adds, renumbers and edits nothing;
  - the spending site accepts every output;
  - order invariance and determinism;
  - mask tokens follow host and publisher identity;
  - misbehaving labellers are refused as `ExperimentError`;
  - inclusion tracks p over 4,000 keys;
  - seeded draws differ by sample, seed and question;
  - the strategy reaches every kind, a non-applicable result and a proper subset.

### Mutation testing

Copy-based, with the M4-809 harness adapted (`~/wj-prompts/wave27/m5-806-drafts/mutate_m5806.py`):

- each worker takes a `git archive HEAD` and never touches the worktree;
- it checks that its copy is the one imported, and that the unmutated copy passes;
- each mutant then runs the four M5-806 test files with `-x` at the `dev` profile.

**First run, on `9c7af91`: 46 mutants, 40 killed, 6 survived.** Every survivor was a test gap,
not an equivalent mutant, and each now has a test:

| # | Mutant | Why it survived | Test added |
| --- | --- | --- | --- |
| 06 | checkpoint first-run filter dropped | the hash check rejects a wrong run set anyway | `test_only_checkpoints_led_by_the_records_own_run_are_candidates` calls the filter directly |
| 22 | frozen selection replaced by the current population | no test changed the population between runs | `test_a_resumed_arm_uses_its_frozen_selection_not_the_population_now` |
| 28 | `drop_provider` keeps the dropped providers | the properties checked "nothing added", never "exactly these kept" | `test_each_kind_keeps_exactly_what_its_spec_says`, a per-kind oracle restated from the spec |
| 29 | `collapse_syndication` keeps the last member | same gap | same oracle |
| 35 | the guard's exact-type check replaced by `isinstance` | re-validation also refuses a lens packet, so the type rule never fired alone | each refused case now names the rule that must refuse it (`_REFUSED_BY`) |
| 40 | the read-only ledger probe removed | the later check still refused, after a read-write open that leaves WAL-mode bytes unchanged | the test spies on every open of the path and requires `?mode=ro` |

The 40 killed include every fidelity check, both leakage guards, the per-sample scope, the
post-cutoff guard, the location guard, the per-arm series, the ceiling maximum, the
resume skip, billed calls and held cost read from the journal, the client-model check, the
settings binding, id renumbering, the sample-index draw, mask's None rule and host identity,
input order, every spending-site guard clause, the transform seam, the effort keyword, the
store's reader and writer hash checks, the journal-kind trigger, and the spec's set, model,
prompt-hash and label rules.

**Re-run of the six on `31e82f8`:** five killed. Mutant 29 survived again. The new oracle
property does kill it when run alone, so the miss is a reach problem: in 200 random draws the
property may never meet `collapse_syndication` over a cluster of two or more. Deterministic
tests now pin the cluster kinds on a fixed packet of three host clusters:

- `test_collapse_keeps_the_lowest_source_id_of_each_cluster`;
- `test_drop_cluster_drops_the_kth_cluster_ordered_by_its_lowest_member`;
- `test_drop_provider_drops_exactly_the_named_providers`.

The first fails against mutant 29 (checked on a mutated `git archive` copy). The lesson is
the vacuous-property class in another form: a property that kills a mutant *sometimes* is a lottery,
not a test. A rule that holds only on a rare input needs a fixed example as well.

### Review

**Round 1 (`ae05693`): CHANGES REQUESTED, one blocking finding.**

- **B1: a prompt path the filesystem cannot take escaped as a raw exception.** Reproduced on
  `ae05693` before any fix:
  - `prompt.path` set to `"bad\u0000prompt.md"`, which is valid JSON, loaded. Reading
    `loaded.prompt_path` then raised `ValueError: embedded null byte`. The CLI reads it outside
    its handlers.
  - Siblings, enumerated per LESSONS 6. A prompt path that is a symlink loop raised
    `RuntimeError` from Python 3.11's non-strict `Path.resolve`. Lone surrogates and over-long
    paths were already refused as `ExperimentError`.

  Fixed as a class:
  - `PromptRef` refuses a NUL with an authored error.
  - `load_arm_spec` resolves the prompt path once, inside its own refusal handling, so
    `prompt_path` is a plain field rather than a lazy property on every caller's path.
  - The other three `resolve` sites in the package now also catch `RuntimeError` and
    `ValueError`.

  Regressions, each confirmed to fail on a `git archive` of `ae05693`:
  - the NUL load;
  - the symlink-loop load;
  - the CLI exiting 2, dry and paid;
  - a property drawing any text as the prompt path.

  That property first passed against the pre-fix code, because plain `st.text()` almost never
  draws a NUL. Its alphabet is now weighted toward NUL, surrogates, separators and `..`, with a
  reach check of its own.
- **Non-blocking: verify spend witnesses when a store is reopened after a restore.** Accepted as
  a backlog candidate and filed as **M5-808**. It is not done here because `check_storage` reads
  the database directory's `.posting-guard`, which two stores in one directory would share, so a
  naive call would refuse a healthy store. That needs its own design.

**Round 2 (`2389f18`): APPROVE, no blocking findings.** B1 closed, and the restore observation
stays tracked as M5-808. The reviewer could not run pytest in its sandbox, because the
virtualenv's interpreter was unavailable to it. Its approval rests on source and diff
inspection. The gates are this branch's own: `review-request.py` ran all four before each
request and refuses to emit on a red gate, and CI's `quality-gate` passed on the PR. Approved
is therefore not the same as independently reproduced.

## M5-805 — Paired arm report: two arms on the same resolved questions

Wave 27 (D62, D65; owner decisions 2026-11-29). Every replay arm exists to answer one question:
does B score better than A on the same questions? For two of this account's forecasts on one
question the difference in Metaculus spot peer score is exactly `k` times the difference in local
log score, `k` = 100 for binary and multiple choice and 50 for numeric and discrete, because the
other forecasters cancel (`docs/M4-NOTES.md` "the paired identity"). So this report measures
tournament points directly. It reads A0 for D60 and D61, A1 to A6 for the source-alpha study
(`docs/SOURCE-ALPHA.md`), A9 for prompt 1.6.0, and, today, the shadow lens pair (AC6).

**Owner decisions (2026-11-29, plan time):**
- Build **both** pair sources now: replay against replay, and the shadow lens pair
  (`shadow_forecasts`, 020) with AC6. The live ledger has 0 shadow rows, so the shadow path is
  tested on fixtures only. M1-614's live labelled arms will be a third source;
  `paired.PairSource` is the seam.
- **Complete sample sets only.** A question enters only if every sample index of both arms is a
  forecast.
- A second ~$2 smoke arm (ceiling $5) is allowed for the end-to-end check.

### Delivered

- `src/whiskeyjack_bot/experiment/paired.py`: the pure statistics. `difference`,
  `cluster_bootstrap`, `sign_test`, `comparison_table`, `build_paired_report`, `pair_row`,
  `excluded_row`, `PAIRED_REPORT_SCHEMA_VERSION`.
- `src/whiskeyjack_bot/experiment/paired_read.py`: the verified readers (`read_replay`,
  `read_shadow`), `score_record`, and `write_replay_report` / `write_shadow_report`.
- `src/whiskeyjack_bot/experiment/population.py`: `population` and `settings_sha256`, moved
  unchanged out of `runner.py` so the report need not import the runner, which imports the
  priced client and the spend journal.
- `whiskeyjack-bot experiment report --ledger --store [--store-b] --arm-a --arm-b --config
  --output`, and `whiskeyjack-bot experiment report-shadow --ledger --config --output`.
- Seams in existing modules, each additive:
  - `arm_store.open_store_readonly` (never creates, never sets a pragma) and `arm_store.read_arm`
    (recomputes the spec's hash, re-parses it, checks its canonical form and the selection
    digest);
  - `forecast/shadow.py:_stored` now re-hashes `record_json` against `record_sha256`, checks the
    record names its row, and types every column. It had no `src/` caller before this item;
    the report is the first thing that scores a shadow, so it is the first that needs the record
    to attest to itself;
  - `research/lens_report.py:summarize_checkpoint`, one checkpoint by its journal event id;
  - `report.py:calibration_cells`, the calibration block as a pure function of points, so the
    paired report's per-arm bins are the attribution report's bins. `report.json` is unchanged.
- `docs/SCHEMA.md`: the Versions row and the "Paired report contract" section, held to the files
  by a total-partition test (`tests/unit/test_paired_shadow.py`).
- No migration, no dependency, no `AppConfig` field.

### What was established by execution before designing

Read-only on the live ledger (`mode=ro`), 2026-11-29. **Numeric and discrete records store
percentiles, not the posted CDF**, so a numeric arm forecast can only be scored by rebuilding the
CDF. Whether that is sound was measured on all 135 scored numeric and discrete records, not
assumed:

- the record's `lower_bound`, `upper_bound`, `zero_point`, open-bound flags and `cdf_size − 1`
  equal the `scaling` block of the stored `source_response` on all 135;
- `build_numeric_cdf(record.forecast, numeric_calibration, record.question)` reproduces the
  **posted** CDF (`my_forecasts.latest.forecast_values`) on all 135;
- `score_continuous` on the rebuilt CDF reproduces **Metaculus's own** spot baseline score to
  4.3e-14 on all 135.

### Decision — the measure, and why it is points

The per-question difference is B minus A in spot peer points: the mean of B's sample log scores
minus the mean of A's, times `k`. The mean over samples is SOURCE-ALPHA's pre-registered rule
("the arm's score minus the mean score of the control's three samples"), applied to both sides,
so a multi-sample treatment is not scored on its luckiest sample. It is deliberately **not** the
score of an aggregated forecast: aggregation is M1-410's rule, and A0 exists to measure whether
it helps. Averaging probabilities here would decide that question by the report's construction.

### Decision — the population, and what keeps synthetic records out (AC4)

There is no synthetic flag in the ledger. What keeps fixtures out is that every control is
re-read from `--ledger` through `read_forecast_record`, and a question enters only if it is in
the population M5-806 selects arms from (`experiment/population.py:population`): the latest
posted version of each question outside `report.py:TEST_TOURNAMENTS`, latest observation
resolved. Classification runs over **all** records, because "latest posted version" needs every
version. The resolution is read at report time, so a question annulled after the arm ran leaves
the comparison, listed as `not_in_population`.

### Decision — refuse, never exclude, when an input is not what it claims

Each of these refuses the whole report:
- a control the ledger does not hold, or a sample whose control hash disagrees with the ledger's
  record (the store was written against another ledger);
- an arm record about another question than its control (question, post, tournament, type, or
  the question block itself; this is also what guarantees both arms share the numeric scaling);
- a sample index beyond the spec, a sample of another arm, a sample for a record outside the
  arm's frozen selection, two samples at one index;
- either arm's `settings_sha256` differing from `settings_sha256(--config)`: the CDF rebuild
  depends on the numeric calibration;
- a forecast that cannot be scored, or a CDF that cannot be rebuilt.

Excluding instead would make the result depend on corruption. Dropping an unscorable sample in
particular biases toward the arm that produced it. Exclusion is reserved for the ordinary reasons
a paired comparison has, each listed per question with its side: `only_in_a`, `only_in_b`,
`sample_missing` (no row: never bought, ceiling stop, gate refusal), `generation_failed`,
`outcome_unknown`, `not_in_population`, and the shadow reasons.

### Decision — the interval, and why it is exactly antisymmetric

A percentile bootstrap over posts, 10,000 resamples. Each statistic is the drawn posts' summed
differences over the number of questions drawn (a ratio estimator), so a post of three
subquestions weighs three questions, as it does in the estimate. Each question-type table
resamples its own posts, so a sparse type is never divided by zero.

Randomness is `shake_256(seed, table, resample)`, M5-806's "randomness is a hash" rule, with a
**constant** seed `M5-805/1` written into every report. A seed derived from the arm hashes would
change with which arm is called A. Every sum is `math.fsum` (exact, order-free), every mean one
division clamped into the range it averages, and the interval uses symmetric order statistics
(`m[249]`, `m[9750]`) without interpolation. Together these make swapping A and B negate the
estimate and the interval exactly, as numbers: a zero stays `+0.0` in both directions (IEEE
subtraction of equal values gives `+0.0` either way), so the equality is numeric, not bitwise at
zero. A property test asserts it. Measured: 10,000 resamples
over 300 posts take 1.1 s for one table (2026-11-29, this machine).

### Decision — what is claimed (AC2)

A difference is claimed only when the interval excludes zero **and** the table has at least 30
posts (`report.SMALL_SAMPLE_THRESHOLD`). With one post, or a constant difference, a bootstrap
interval collapses to a point that "excludes zero" without meaning anything. The 8-question
smoke pair therefore reads "no difference claimed" whatever its numbers are. A claim is made in
either direction (`b_scores_higher`, `b_scores_lower`): a result against the hypothesis is
reported like any other (SOURCE-ALPHA "Reported whatever the result").

A constant non-zero difference across 30 or more posts gives a point interval away from zero and
**is** claimed: every post moved the same way, and the post-level sign test agrees. The floor is
on posts, not on spread; a degenerate interval below the floor is what it guards against.

### Decision — smaller choices, stated so they are not proposed as findings

- **Sign test** exact and two-sided (`math.comb`, `Fraction`), primary **by post** (the sign of
  each post's summed difference); the by-question test sits beside it, marked
  `ignores_clustering`. Exact ties are dropped and counted.
- **Brier** is secondary, binary and multiple choice only, B minus A, `lower_is_better`. No
  interval: the pre-registered interval is on the primary measure.
- **Calibration** per arm: binary paired questions, one point per sample, the attribution
  report's ten bins through the shared `calibration_cells`. Multiple choice and numeric
  calibration are out of scope there, so here.
- **Noise floor**: square root of the mean within-question sample variance, in points, by type,
  for each arm with at least two samples. SOURCE-ALPHA's "within-question standard deviation
  across A0's samples".
- **Cost** in integer micro-USD: every stored sample of the arm, and the paired subset; unknown
  costs are counted, never read as zero; held reservations reported.
- **Warnings**, not refusals, when the arms' prompts or provider-reported models differ: those
  can be the treatment. Settings differing is a refusal, for the CDF reason above.
- **No timestamp and no path** in any file, the manifest included: AC3 requires a second run to
  be byte-identical, and a path would make a report of a copied store differ. The attribution
  report's manifest stamps `generated_at_utc`; this one does not, on purpose.
- **Two subcommands** rather than one with a `--shadow` mode, so neither has conditionally
  required arguments.

### Deviation — the shadow pair is not a D62 comparison, and is reported anyway

D62: "Its control is always re-run under the arm's own settings, never taken from the stored live
forecast." The shadow pair's control **is** the stored live forecast, and the shadow differs in
prompt and evidence together, the confound D65 cites for replacing it with an M1-614 live arm.
The owner chose to build it now (AC6 as filed). It is therefore labelled in the data, not only in
these notes: `d62_comparison: false`, `confounds: [control_not_rerun, prompt, evidence]`, and
the verdict text says no difference is attributed to the lens even when the interval excludes
zero.

AC6's lens facts come from `summarize_checkpoint` and count what the lens **collected**, before
the shadow's freshness filter, not what the shadow's model was shown. The block says so in
`counts_what`. Shadow numeric pairs rebuild both CDFs under the report's configuration, because a
live control's configuration at forecast time is not recorded beside it.

### Rejected — and why not

- **Scoring against the stored live forecast in the replay source.** D62 forbids it: live
  records span effort levels and prompts. An arm's control is its own identity arm.
- **numpy for the bootstrap.** It is only a transitive dependency, and `Generator` streams are
  not a promise across versions. A hash costs about a second per table and is the same everywhere.
- **Excluding a question whose forecast cannot be scored.** It biases toward the failing arm;
  see the refusal decision.
- **Mean of the samples that succeeded** (owner decision: complete sets only). An arm that fails
  more often would be scored on a different mix of questions.

### Deferred (do not read the absence as an omission)

- **M1-614's live labelled arms** as a third source, when that table exists.
- **The RQ2 regression** (score on class shares with question fixed effects) and partial pooling:
  that is the random-subset analysis, a different estimator over A2's six subsets, not a paired
  difference.
- **Benjamini-Hochberg** across the pre-registered hypotheses: it operates over several reports,
  and belongs to whatever assembles them.
- **The minimum detectable effect** from A0's variance: SOURCE-ALPHA's first amendment, written
  once A0 has run. The noise floor this report prints is its input.
- **A bootstrap interval on Brier.** Secondary measure, stated without one.

### Standing risk — not verifiable offline

- **The CDF rebuild matches the posted CDF today** (135 of 135). A change to `forecast/cdf.py`,
  the SDK pin or the numeric calibration would score old numeric arm samples differently than
  they were posted. The settings digest catches a calibration change; a code change would not.

### The smoke pair, run end to end (owner OK, $5 ceiling, 2026-11-29)

Arm B `smoke-a1-33125` (`4e9c136a…`, `no_research`) was run on exactly the 8 records of M5-806's
smoke arm A `smoke-a0-33125` (`7c832cc2…`, identity), named by `record_ids` rather than `limit`,
so the two cover the same questions. 8 of 8 passed the fidelity gate; 8 forecasts, **$0.89**
(A cost $1.75). Both specs are committed under `experiments/arms/` and hash to the arms in the
store.

`experiment report` on the pair, twice: 8 questions on 8 posts, nothing excluded; B minus A
**+10.38 points**, interval **[+1.39, +21.55]**; by post 6 positive, 1 negative, 1 tie
(p = 0.125); verdict **`no_difference_claimed`**, because 8 posts is under the 30-post floor
even though this interval excludes zero. That is the guard doing its job on a degenerate sample,
not a finding about retrieval. Both runs' three files were byte-identical, and the store's sha256
was unchanged.

### Mutation testing

24 mutants over `paired.py`, `paired_read.py`, the shadow reader and the store opener, each run
against the three M5-805 test files on a copy of the tree with a fresh bytecode prefix (the
same-size, same-second `__pycache__` trap). **20 killed first time.** The four survivors each got
a test, and all four were confirmed killed on re-run:

- `noise_n` (divide by `n` instead of `n − 1`): the noise floor was exercised, never valued.
  Now pinned at `100 ln 2 / √2` for samples at ln 0.5 and ln 0.25.
- `brier_sign` (A minus B): now recomputed from each row's own Brier scores.
- `shadow_duplicate` (check removed): 020 allows one shadow per lens *checkpoint*, so a second
  checkpoint can carry a second shadow for one control; the test writes exactly that.
- `lens_counts` (`local_independent_reports` zeroed): survived **twice**. The first new test
  compared the block with the harness checkpoint's own summary, but that checkpoint gains no
  local report, so 0 = 0 under the mutant. The vacuous-property class again
  (`docs/LESSONS.md`); killed by summing two summaries with different non-zero counts.
  That kill was itself **false** at first: the new test's helper took a `local` parameter and
  was called with an `origin` keyword `local=3`, so it raised `TypeError` with or without the
  mutant, and the mutation run counted the error as a kill. The full gate caught it. Fixed, and
  the mutant re-run: it now fails on `assert 0 == 2`. A kill only counts if the test passes on
  the real code first.

Every killing test is named in the run's output; the guards each refusal test targets are all on
the list (settings, control hash, same question, population, index, selection, outcome-unknown,
shadow hash, spec hash, `mode=ro`).


### Review

**Round 1, candidate not accepted (`5efef12`).** `review-runner.py` rejected the answer as
"missing or mismatched reviewed commit": its first line named the right commit followed by two
trailing spaces (a markdown line break), and the validator compares the line exactly. Under the
contract a failed candidate consumes no round. Its findings were still read as information and
each was **reproduced by execution against `5efef12` before any fix**:

- **B1: the testing area under its numeric id entered the comparison.** Reproduced: a control in
  tournament `32977` was paired. `32977` is the testing project (`docs/LAUNCH-REHEARSAL.md`,
  `config/tournament-cup-rehearsal.yaml`) and the worker persists the numeric id as text. It was
  this item's own standing-risk note; the reviewer showed the branch depends on the rule and
  extends its reach to paired scores. Fixed in `report.TEST_TOURNAMENTS` (so the attribution
  report and replay-arm selection exclude it too; no live record carries it). Both test
  harnesses forecast in the testing area, because a test profile may activate nothing else, so
  their fixtures lift only that id, and two new tests check the real list excludes the
  harnesses' own records from the paired report and from replay-arm selection.
- **B2: an ordinary exclusion could mask corruption.** Reproduced both: a forecast bound to the
  wrong question was reported as `sample_missing` when another index was missing; a selected
  control the ledger lacks was reported as `not_in_population`. Now every selected control and
  every stored forecast's question binding is verified **before** any exclusion is decided.
- **B3: the shadow arm's totals dropped stored rows once a question left the comparison.**
  Reproduced: after annulment both arms showed `all_samples: 0`. Totals now count every stored
  shadow and every referenced control before filtering; the paired subtotals come from the
  included pairs.
- **B4: raw exceptions from public helpers.** Reproduced: `TypeError` from an unhashable question
  type and `UnicodeEncodeError` from a non-ASCII seed. Every public entry point now types its
  inputs; a seed is UTF-8 (a lone surrogate is refused, value withheld). The corruption
  property gained unhashable shapes, and a new property draws arbitrary seed text.
- **Non-blocking:** the point-interval policy and the signed-zero wording are stated above;
  numeric scoring provenance is already the standing risk on the CDF rebuild.

**Round 1, accepted (`5676ef4`): CHANGES REQUESTED, three blocking findings.** Each reproduced
by execution against `5676ef4` before any fix:

- **B1: a missing index could hide an unscorable forecast.** Reproduced: a multiple-choice
  sample that never priced the resolved option, beside a missing index, was reported
  `sample_missing`; the public writer accepts such a record. Every stored forecast on an
  eligible question is now scored **before** completeness is decided, on both paths (the shadow
  path's duplicate exclusion had the same shape). A question outside the population has no
  resolution to score against and is excluded on that ground alone. The shadow variant has no
  test of its own: a binary shadow, the only kind the harness writes, is always scorable.
- **B2: an unreadable packaged migration escaped as a traceback.** Reproduced: a
  `PermissionError` from `ledger._load_migrations` reached both new commands raw. Pre-existing
  in `ledger.py`, but both commands depend on it; fixed at the source, so every ledger reader
  gains it. The packaged file name is named in the message (not content).
- **B3: `exclusion_counts` raised a `KeyError` naming an unknown reason.** Reproduced; it now
  applies `excluded_row`'s validation, and a property drives an unknown reason through both
  entry points.
- **Non-blocking:** numeric scoring provenance, the standing risk above.

**Round 2 (`1499f69`): CHANGES REQUESTED. B1 and B3 closed; B2 partly open; one new finding.**
Both reproduced against `1499f69` before the fix:

- **B4 (new): the round-1 score cache could hand one arm the other's score.** The B1 fix cached
  scores by `sample_id`, which is unique only within one store; `experiment report --store-b`
  reads two. Reproduced: two stores, one sample each under the id `shared-id`, A at 0.25 and B
  at 0.75 on a question resolving yes. B overwrote A, both rows read 0.75, and the difference
  was 0 instead of +109.86. The cache is now keyed by `(side, sample_id)`. **This was a
  regression introduced by a remediation**: a key that is unique in the scope where it was
  minted is not unique in a scope that joins two. The test pins the exact difference.
- **B2 (second half): a missing migrations subpackage.** `importlib.resources.files()` raises
  `ModuleNotFoundError` for an installation without `whiskeyjack_bot/migrations`, and it
  escaped the round-1 fix, which caught only `OSError`. `_load_migrations` now catches
  `ImportError` too; the CLI test asserts exit 4 and the refusal.

**Round 3 (`11fba04`): APPROVE, no blocking findings.** B1 to B4 closed. The one non-blocking
observation is the standing risk on numeric scoring provenance (a converter or SDK change would
rescore old numeric samples). The reviewer could not run pytest: the checkout's Python 3.11
interpreter was unavailable in its sandbox, so it ran isolated probes under system Python with
stand-ins for missing dependencies. The approval therefore rests on source inspection and those
probes. The gates are this branch's own: `review-request.py` ran all four before each request and
refuses to emit on a red gate. Approved is not the same as independently reproduced.

## M5-809 — Ledger MCP: hash-cited answers about forecasts, sources and scores

D66 (owner decision 2026-11-29). The ledger answered questions through `show` (one record, no
sources), `report` (files), `export` (raw tables) or ad-hoc SQL, and ad-hoc SQL skips the
verified readers, so its answers are not attributed. This item is a read-only query layer over
those readers, served to an MCP client (Claude Code first) over stdio. Every answer cites the
digest or event id the ledger already stores, so it can be checked with `show`.

**Owner decisions (2026-11-29, don't re-ask):** the audience is forecasting organisations;
local stdio first, a recorded demo later; no hosted endpoint in v1; built after M5-805 so
`compare_arms` ships in v1.

### Delivered

- `src/whiskeyjack_bot/query/`: `errors.py` (`LedgerQueryError`), `args.py` (strict tool
  argument models and `parse_arguments`), `citations.py` (`claims_of`, `join_citations`: the
  supplied-versus-cited join M5-807 is meant to reuse), `tools.py` (`LedgerQuery` and the
  seven tools).
- `src/whiskeyjack_bot/mcp_server.py`: a thin adapter on the SDK's low-level `Server`.
- `whiskeyjack-bot mcp-serve --config PATH [--experiment-store PATH ...]`.
- `mcp>=1.28,<2` declared in `pyproject.toml`. It was already resolved at 1.28.1 through
  `openai-agents`, so the `uv.lock` diff is the root package's two dependency lines and nothing
  is installed. The dependency slot was claimed in `docs/TRACKS.md` anyway.
- `docs/SCHEMA.md`: the `QUERY_SCHEMA_VERSION` row and a "Query tools" section.
  `docs/RUNBOOK.md`: a cost-table row and how to register the server.
- No migration, no `AppConfig` field, no change to any existing module's behaviour.

### What was established by execution before designing

- `show.assemble_show` imports `approval` and `submission`, both in the posting set
  `test_experiment_harness.POSTING` that M5-805's import test forbids. So the query layer does
  not build on `assemble_show`. It calls the lifecycle readers directly, and the import test
  below forbids that set.
- `experiment.paired_read` reaches `forecast.shadow`, which imports `forecast.generate` (the
  model client), and `forecast.cdf`, which imports the pinned `forecasting_tools` SDK and,
  through it, `asknews_sdk`, `openai` and `litellm`. Measured with a clean-interpreter
  `sys.modules` delta, 2026-11-30. See the Deviation.
- Both of the SDK's input-validation paths quote the offending argument: FastMCP's pydantic
  error and the low-level server's `jsonschema` error (`Input validation error: <message>`).
- A read-only open of a cleanly checkpointed ledger creates an empty `-wal`, as
  `connect_readonly`'s docstring says. The byte-identity test treats an empty WAL as absent.
- On the live ledger (read-only, 2026-11-30): 299 records. `find_forecasts`,
  `attribution_summary` and `question_history` take about 1.2 s (they verify every record);
  `get_forecast`, `forecast_sources` and `forecast_outcome` take about 10 ms. On the 40 latest
  records, every supplied document is stored and every recorded `content_sha256` matches the
  stored one. "Binary forecasts at 0.6 or above that resolved NO" is 13 records. The ledger's
  sha256 was the same before and after.

### Decision — every fact through a verified reader; SQL selects identifiers only

Forecast, resolution and score facts come from `report.read_facts`, which re-hashes
`record_json`, recomputes both resolution digests and recomputes or re-reads every score.
Bodies come from `read_forecast_record`, documents from `load_run`/`load_documents`, lifecycle
events from `read_history`. Only three SQL statements are written here: list record ids, probe
that a record id exists, and look up the run a document id belongs to.
`test_the_only_sql_selects_identifiers` pins those three by AST. Filters are applied in Python
to verified facts, never as `WHERE` clauses on unverified columns, so a filter cannot select on
a value the readers would have refused.

### Decision — the low-level server, with the SDK's input validation off

FastMCP would build each tool's arguments from a function signature and answer a bad argument
with pydantic's text. The low-level server's `call_tool(validate_input=True)` would answer with
`jsonschema`'s. Both echo the argument (AC6). So `build_server` registers each argument model's
JSON schema for the client to read, passes `validate_input=False`, and `parse_arguments`
validates instead. It re-serializes the arguments to canonical JSON, then calls
`model_validate_json(strict=True)` and rebuilds any error through `sanitized_problems`. Strict
JSON mode means `true` is never a question id and `"5"` is never an int. Identifier arguments
refuse NUL and lone surrogates: JSON's `"\ud800"` decodes to one, and binding it to SQLite
raises a `UnicodeEncodeError` that quotes it.

### Decision — what is text, and what is withheld

AC5 names document titles, snippets and summaries and the model's claim text. The stricter
reading also withholds the document **author**, the **question title**, and every free-text
field of the response: `status_quo`, `rationale_summary`, `failure_modes`,
`source_disagreements`, `uncertainty_notes`, and the base rate's reference class and basis.
Free-text lists are reported as counts by default. With `include_text: true` they come back in
an `untrusted_text` object whose `notice` says the text is data, never instructions. Every tool
description and the server's instructions say the same.

Returned without `include_text`, and why:

- **Canonical URL and publisher**: an audit cannot identify a document without them.
- **Multiple-choice option labels in the prediction**: a probability is unreadable without its
  option, and the label is validated against the question's own options at write time.
- **The latest observation's outcome**: a resolution value (`yes`, a number, an option).

### Decision — scores are never merged

`forecast_outcome` and `question_history` return `scores.local` and `scores.platform` as
separate lists. Each row has its `implementation_version` and `event_id`; platform rows also
have `comparison_baseline`. Only scores citing the latest observation are listed;
`stale_score_rows` counts the rest, using the report's own rule.

### Decision — smaller choices, stated so they are not proposed as findings

- **One snapshot per call.** `connect_readonly`, `BEGIN`, read, `ROLLBACK`, close, so an answer
  is a state the ledger held while the worker writes. No connection outlives a call.
- **The report's state and exclusion appear only in `find_forecasts`.** `classify` needs the
  whole population, because `superseded` depends on other versions. `find_forecasts` reads it
  anyway; the single-record tools would have to read all 299 records to answer one.
- **`attribution_summary` is `build_report` in memory.** Its `records_sha256` is the digest
  `report` would write, and a test holds it equal to a written `report.json`.
- **`compare_arms` takes a store by index, not by path.** The operator names the stores with
  `--experiment-store` when starting the server, so an LLM client can never point a read at a
  file of its choosing. The tool is listed only when the server has a configuration, which
  `mcp-serve` always has.
- **Synchronous reads in a worker thread** (`anyio.to_thread.run_sync`), so the event loop keeps
  serving the protocol during a read.
- **Every result is rendered with `canonical_json` before it leaves**, so a value JSON cannot
  carry is refused as `LedgerQueryError` and not raised as an SDK serialization error that
  quotes it.
- **An unexpected exception is answered with a constant sentence**
  (`mcp_server.UNEXPECTED_FAILURE`). Its text is exactly where a value would hide.
- **`mcp-serve` skips `configure_logging`**, as `show` does, because it writes nothing. Every
  diagnostic goes to standard error, because standard output is the protocol channel.

### Deviation — `compare_arms` reaches the provider SDKs through M5-805's reader (owner decision: keep the lazy import)

AC1 says "a test asserts no submission or provider module is imported", and the item builds
`compare_arms` on M5-805's reader. Those two conflict: `experiment.paired_read` imports
`forecast.shadow`, which imports `forecast.generate`, and `forecast.cdf` imports
`forecasting_tools`, which numeric scoring needs. Nothing on the `compare_arms` path *calls*
either; they are module imports.

What is built: `compare_arms` imports `paired_read` inside the call. So importing the server,
and calling any of the other six tools, loads none of them. Two tests assert this, each in a
clean interpreter: importing `query.tools` or `mcp_server`, and a sweep of the six tools. The
socket guard and the subprocess stdio test cover what `compare_arms` actually does. The
stricter reading would refactor `read_shadow_forecasts` out of `forecast/shadow.py` and the
SDK's CDF call out of `forecast/cdf.py`. That changes M5-805's and M1-503's modules. **Owner
decision, 2026-11-30: keep the lazy import**; the refactor is not part of this item.

### Rejected — and why not

- **A raw SQL tool** (D66): its answers skip hash verification. `attribution_summary` covers the
  aggregate questions it would have served.
- **Building on `show.assemble_show`**: it imports the posting modules (see above).
- **FastMCP**: its argument validation echoes arguments.
- **Path arguments for experiment stores**: they would let a client choose a file to read.
- **A SQL `WHERE` per filter**: it would filter on unverified columns.

### Deferred (do not read the absence as an omission)

- **Locale facts in `forecast_sources`** (the design plan's table lists them; AC3 does not).
- **`docs/SCHEMA.md` as an MCP resource, and the two prompts** ("audit forecast X", "why did X
  miss") from the design plan. Neither is in the AC.
- **Re-verifying `research_packet_sha256`.** Recomputing it needs the configuration's freshness
  window and the research checkpoint journal (`submission_policy.require_research_artifacts`),
  and that module imports `submission_live`. The tool reports the stamped hash and compares each
  cited document's recorded hash with the stored one.
- **HTTP/SSE transport and a public redacted snapshot** (D66's revisit trigger: the source-alpha
  preprint is published, or an outside reader asks to query the data).

### Standing risk — not verifiable offline

- **Claude Code's own MCP client is not exercised by any test.** The SDK client and a raw
  JSON-RPC exchange against the real process are. Registering the server and asking one
  question is the manual check, recorded below once done.
- **Whole-ledger tools scale linearly**: about 4 ms per record today (1.2 s at 299). At ten
  times the records they would take about 12 s per call. Paging does not help, because the
  filters run on verified facts.

### Tests

- `tests/unit/test_ledger_query.py`: each tool's answer against hand-counted fixture numbers
  (`report_rows` plus `query_rows`, two records whose sources are stored documents, one with a
  drifted hash); citations on every forecast in a full sweep; text gating; byte-identical
  ledger; a write refused; the three SQL statements; import graphs; and `compare_arms` equal to
  the `paired.json` M5-805 writes, while writing no file.
- `tests/unit/test_mcp_server.py`: in-process client round trips (list, call every tool,
  refusals, the unexpected-failure constant); `mcp-serve` as a real subprocess over its own
  stdio; and a raw test that every byte on stdout is JSON-RPC.
- `tests/property/test_ledger_query_properties.py`: argument parsing is total and leak-free over
  arbitrary JSON; every call answers replay-stably or refuses without a leak; the join matches
  an independent oracle and is total over wrong shapes.

### Mutation testing

Each mutant was run with `PYTHONDONTWRITEBYTECODE=1` (the stale-bytecode trap), and each kill
was checked to be the intended assertion.

- `parse_arguments` rendering `str(exc)` instead of `sanitized_problems`: killed by both leak
  properties.
- The join without its per-claim dedup: killed by the oracle property.
- A stray `print` in the tool path: **survived the first two versions of the stdout test**.
  The SDK client skips a non-JSON line silently, and a buffered short print is lost at exit,
  because the SDK's stdio wrapper closes the shared buffer first. The raw test now reads stdout
  through EOF with `PYTHONUNBUFFERED=1`, and it kills the mutant on the "not a JSON-RPC message"
  assertion.

### Review

**Round 1 (`4863dad`): CHANGES REQUESTED, four blocking findings.** Each was reproduced by
execution on `4863dad` before any fix was written.

- **B1: `compare_arms` could open a socket.** The lazy import reaches litellm, which fetches its
  pricing map over HTTP at import unless `LITELLM_LOCAL_MODEL_COST_MAP` is set. Reproduced: a
  fresh interpreter importing `paired_read` with the variable unset made a DNS lookup for
  `raw.githubusercontent.com`. The suite never saw it, because `tests/conftest.py` sets the
  variable for every test and every subprocess. The deployed systemd units set it too, but a
  server launched by an MCP client has no unit. **Fix:** `_compare_arms` sets the variable before
  the import, unconditionally. **Test:** a fresh interpreter with the variable removed and every
  socket entry point trapped. It calls `compare_arms` and asserts zero attempts, and that litellm
  was absent before the call and present after, so the call is what is witnessed. Mutant
  (assignment removed): killed.
- **B2: SDK diagnostics echoed request values on stderr.** Reproduced against the real process:
  `Tool '<canary>' not listed`, and pydantic `input_value=` text from the session's
  `Failed to validate request`. Both are f-strings formatted before any filter sees them, and
  mostly logged through the **root** logger. **Fix:**
  `mcp_server.withhold_diagnostics`, called only by `serve_stdio` in the server process. It sends
  every log record and captured warning to stderr as `<level> <logger>: detail withheld`, never
  rendering the message, its arguments or a traceback. **Test:** the raw stdio test now sends
  three canary-carrying client mistakes (unknown tool, non-object arguments, wrong-typed
  argument). It asserts the canary is on neither stream, that each request is answered as an
  error, and that the withheld line appeared (vacuity guard). Mutant (call removed): killed, on
  `Tool '<canary>' not listed`.
- **B3: an out-of-range date escaped as `OverflowError`.** Reproduced with
  `9999-12-31T23:59:59-01:00`. **Fix:** a `UtcBound` validator refuses a bound that cannot be
  moved to UTC (`datetime_out_of_range`). **Tests:** parametrized unit cases at both calendar
  ends, and a property that draws aware stamps weighted to both ends with every minute offset.
  Mutant (validator removed): killed by the property's `astimezone`.
- **B4: the in-process round trip and the byte-identity sweep covered six tools.** **Fix:** a
  configured in-process client lists and calls all seven, and the byte-identity sweep runs all
  seven, `compare_arms` included, asserting the called set is the served set.

**Non-blocking, carried as a backlog candidate:** reuse one snapshot when both arms name the same
experiment store by different paths. The same behaviour exists in M5-805's base command; not
changed here.

**Round 2 (`e1a8d45`): CHANGES REQUESTED.** B1, B3 and B4 closed. One finding stayed open.

- **B2 (narrowed): a failed diagnostic write fell back to the raw record.** Reproduced on
  `e1a8d45`, with stderr failing its first write as a full disk does. `logging.Handler.handleError`
  printed the record's original `Message`/`Arguments`, canary included, around the withheld line.
  **Fix:** `mcp_server._WithheldHandler`, whose `handleError` drops the record. The line it would
  have written is a constant, so nothing is lost. **Test:**
  `test_a_failed_diagnostic_write_does_not_fall_back_to_the_raw_record`, for both SDK shapes (a
  lazy `%s` argument on a named logger, and a pre-formatted f-string on the root logger). Mutant
  (plain `StreamHandler`): killed on the canary assertion in both cases.

**Round 3 (`71d9839`): APPROVE.** All four findings closed. The reviewer re-ran the round-2
handler and the fixed one with stderr failing its first write: the old one leaked both shapes and
the new one withheld both. No blocking finding met the stopping rule. The aliased-store snapshot
observation stays a backlog candidate. The reviewer's checks ran under the sandbox's Python 3.14,
because the checkout's 3.11 was unavailable there. The gates are this branch's own:
`review-request.py` ran all four before each request and refuses to emit on a red gate. Approved
is not the same as independently reproduced.

## M5-807 — Source axis on the attribution report: what was supplied and what was cited

Wave-27 plan, Phase 0 item 4; D43 (the report), D63 (source alpha), D65 (filing). The
source-alpha study asks which sources earn their place. The ledger already knew, per forecast,
what was supplied and what was cited, but the report showed none of it. This item adds that,
**observationally**: a source class is present or absent for reasons correlated with the
question, so the block states associations and leaves effects to the paired arms.

### Delivered

- `report.py`:
  - `SourceFacts`/`SuppliedSource` and `read_source_facts`, one per record, beside
    `RecordFacts`
  - the pure `sources_block(rows, sources)` and `source_row`
  - `derive_report(connection)`, the one path from a ledger to `records.jsonl` and the summary
  - the `unattributed_sources` warning
  - `REPORT_SCHEMA_VERSION` 1 → 2
- `research/store.py`: `load_stored_documents`, the one lookup from a recorded `document_id` to
  a stored document and its run's provider. It moved here from `query/tools.py`, which now
  calls it.
- `query/tools.py`: `attribution_summary` returns `derive_report(...).summary`.
  `QUERY_SCHEMA_VERSION` 1 → 2, because that tool's output gains the block.
- `docs/SCHEMA.md`:
  - the sources rule in the report contract
  - the new `records.jsonl` and `report.json` fields
  - both Versions rows
- Tests:
  - `tests/source_rows.py`, the fixture
  - `tests/unit/test_report_sources.py`
  - `tests/property/test_report_sources_properties.py`
  - existing tests updated for the required `sources` argument and the version bumps
- No migration, no `AppConfig` field, no dependency, and no change to any `RecordFacts`
  consumer.

### What was established by execution before designing

The live ledger was read only, with `mode=ro`, on 2026-11-30. The script was a throwaway that
called the same readers. It measured 314 records, 310 of them included.

| | asknews | exa | unstored | hash drift |
|---|---|---|---|---|
| supplied entries | 2,580 | 1,921 | 0 | 0 |
| cited entries | 1,024 | 355 | — | — |
| distinct cited `document_id` | 1,024 | 355 | | |
| distinct cited `content_sha256` | 1,002 | 336 | | |

- 235 records draw on both providers and 79 on one. 34 records hold a repeated content hash
  among the documents they were supplied. There are 0 unsupplied citations.
- Load-bearing facts: 29 records have **every** load-bearing fact background-only, and 108 have
  **at least one** such fact. 120 cite the background anywhere. 0 have no load-bearing fact.
- Evidence gap: 80 records, all `named_source_absent`.
- Cost per record: `read_facts` 3.6 ms, re-reading the record 1.7 ms, and the stored documents
  loaded per run 2.9 ms.

The 2026-11-08 figures were 14.6 supplied and 4.5 distinct cited per forecast, with 54
forecasts citing the background. Since then M1-357 merged and the ledger grew from 239 forecasts to 314. The
new figures are 14.3 and 4.4 per forecast, and 120 forecasts cite the background.

**The report after the change, on the same ledger** (read only, 2.9 s, 315 records by then):

| | n | supplied | cited | distinct | rate | spot peer, cited (n, mean) | spot peer, not cited (n, mean) |
|---|---|---|---|---|---|---|---|
| asknews | 311 | 2,531 | 1,004 | 982 | 0.397 | 263, +1.35 | 25, −3.33 |
| exa | 236 | 1,930 | 357 | 338 | 0.185 | 137, −0.43 | 151, +2.19 |
| unlabelled | 311 | 4,461 | 1,361 | 1,320 | 0.305 | 281, +0.87 | 7, +4.17 |

- `background_only_all` is 29, `background_only_any` 108 and `evidence_gap_forecasts` 81.
- No document is unattributed, so the warning does not fire.
- The included `supplied_sources[]` entries of `records.jsonl` sum to the block's total.
- The exa contrast runs the other way from asknews. That is exactly the kind of number the
  statement field exists to qualify. Exa is the fallback for named-source and evidence-poor
  questions (M1-303, M1-349), so "exa cited" selects for harder questions. That is confounding,
  not an effect.

### Decision — source facts are a separate reader, not new `RecordFacts` fields, and why

`RecordFacts` is read by:

- `experiment/population.py`
- `experiment/runner.py`
- `experiment/paired_read.py`
- the query tools in `query/tools.py`

Widening it would cost each of them a record re-parse and a document load per record. That is
about 4.6 ms on a 3.6 ms read, so whole-ledger tools more than double. `read_source_facts` is
called only by `derive_report`, and `RecordFacts` is unchanged. The cost is a second
`read_forecast_record` per record inside the report, which is 1.7 ms and verified, not trusted.

### Decision — one derivation for the report and the MCP tool

`derive_report(connection)` reads the facts and source facts, classifies them, and renders
`records.jsonl` and the summary. `write_report` writes what it returns.
`attribution_summary` returns its summary. `build_report` and `render_records` take `sources`
as a **required** keyword, so a caller that forgets the block fails `mypy --strict`.
`test_the_summary_is_the_report_written_by_report` still holds the tool equal to a written
`report.json`. Mutation-checked: a tool that rebuilds the summary with empty sources fails it.

`find_forecasts` keeps `record_row(row)`, which has no source fields. Its per-record source view
is `forecast_sources`, and no test holds `find_forecasts` equal to `records.jsonl`.

### Decision — every supplied document lands in exactly one provider bucket and one class bucket

The provider bucket is the stored run's `RetrievalProvider`, or one of two reserved buckets:

- **`unstored`**: `document_id` is null, or no stored row has that id.
- **`hash_mismatch`**: the stored document's `content_sha256` is not the bytes the forecast
  recorded.

The provider belongs to the stored run, so attributing a provider to bytes the store cannot
vouch for would be a misattribution. A drifted document is still **counted, not refused**.
Refusing would make one bad link fatal to the whole report, while `forecast_sources` (M5-809)
already reports the same drift per record. The `unattributed_sources` warning counts both
buckets.

A reserved-bucket document is always `unlabelled`, because there is no stored document to
label. `test_the_reserved_buckets_cannot_collide_with_a_provider` pins the reserved names
apart from `RetrievalProvider`.

Live, both reserved buckets are empty (0 and 0). The fixture reaches both.

### Decision — "distinct documents cited" is distinct `content_sha256`, and why

- Every entry carries a `content_sha256`, including an unstored one, which has no
  `document_id`.
- A `document_id` names one retrieval of a document, not the document. Live, distinct cited
  `document_id` equals the cited-entry count (1,024 = 1,024 for asknews), so counting it adds
  nothing to `cited`.
- Identical bytes are one document. Syndicated copies with different bytes stay distinct until
  M1-321 defines a cluster (Deferred).

Distinct counts do not add across rows or records, and `SCHEMA.md` says so. `supplied` and
`cited` do add.

### Decision — digests are compared, counted and rendered in canonical lowercase (review round 1)

The forecast record's `RecordedSource.content_sha256` is checked for length only, while a stored
document's is lowercase by its model's pattern. So the public writer accepts a digest recorded
in upper case, and round 1 showed that the first version refused the whole report on one.

Hex is case-insensitive. `research/store.py:canonical_sha256` returns the lowercase form of any
64-character hex string, or `None`, and it is the one form used everywhere:

- matching against the stored document (provider versus `hash_mismatch`)
- `distinct_cited`
- `records.jsonl`
- the query tool's `content_sha256_matches_stored`

Without that last one, the report and `forecast_sources` would disagree on the same record.

A recorded value that is 64 characters but not hex is not a digest of anything. It is refused
with `ReportError` and not echoed. It is not repaired or bucketed, because rendering it could
carry text into `records.jsonl` (AC4). The pipeline never writes one: its digests come from
`ResearchDocument`, which is pattern-checked.



"Forecasts whose load-bearing facts cite only the question background" means **every**
load-bearing fact is background-only, and there is at least one such fact
(`forecast.attribution.is_background_only`, through the join's `background_only`). That count
is `background_only_all`: 29 live.

The looser reading, at least one background-only fact, is `background_only_any`: 108 live. It
is a separately labelled field rather than left out. Per record, `records.jsonl` carries
`load_bearing_background_only: all | some | none`, so both counts reconcile line by line.

Both edges are tested:

- One background-only fact plus one mixed fact (document and background) reads `some`.
- A record with no load-bearing fact reads `none`, not a vacuous `all`.

The "evidence gap" count is included forecasts with at least one code. The per-code split is
already the `evidence_gap` axis.

### Decision — the publisher-class seam, and what M1-369 changes

`report._LABELLER` is a `PublisherClassLabeller = Callable[[ResearchDocument], str]`,
following `experiment/transforms.py`'s precedent. It is `None` today, so every document is
`unlabelled`, and `parameters.publisher_class_labeller` is `null`.

`test_a_labeller_fills_the_class_rows_without_a_shape_change` monkeypatches a labeller in and
checks three things:

- Stored, hash-matched documents take its class.
- Reserved-bucket documents stay `unlabelled`.
- The report's key paths are identical before and after.

So M1-369 changes values, not shape. Whether that warrants a `REPORT_SCHEMA_VERSION` bump for
the new class vocabulary is M1-369's call. A labeller answer that is not a non-blank string is
refused with a `ReportError`.

### Decision — the sample unit is the forecast

A row's `n` is the number of included forecasts supplied at least one document of the bucket.
`small_sample` is `n < 30`. Documents cluster within forecasts (14 per forecast live), so a
document count would overstate the sample by an order of magnitude.

- The score cells are `_score_cells` over two sets: forecasts **with** at least one cited
  document of the bucket, and the included forecasts **without** one. Local and platform
  scores are never merged.
- The two sets partition the included forecasts, so each scored subject's score lands on
  exactly one side. This is tested.
- `_warnings`' small-sample count now includes the block's rows and cells.

### Decision — no text in any output file (AC4)

A `records.jsonl` entry holds `source_id`, `content_sha256`, `provider`, `publisher_class` and
`cited`, and nothing else.

- `canonical_url` is **excluded**, because a URL slug routinely carries the headline. The
  fixture's recorded URLs carry the canary, and a mutant that adds the URL is killed.
- `publisher` is provider text.

The fixture puts `TEXT_CANARY` in every title, snippet, summary, author, publisher, query and
recorded URL. The test asserts the canary is absent from all three output files.

### Decision — associations, not effects (AC5)

`sources.statement` is a static sentence in `report.json` itself. It says that a bucket is
supplied and cited for reasons correlated with the question, that a with/without difference
describes the forecasts and not what the bucket did, and that effects come only from the paired
replay arms (D63).

### Deviation — the block is a function of the source facts, not of the records.jsonl lines

The plan proposed computing the block from the parsed `records.jsonl` lines, so that
reconciliation would be structural. That would have meant re-validating untrusted dicts inside
the pure layer and rebuilding score cells from JSON. Instead `sources_block` takes the same
validated dataclasses as the rest of the report, and two tests prove the reconciliation:

- `test_the_block_rebuilt_from_records_jsonl_is_byte_identical` (property): parse
  `records.jsonl`, rebuild every `SourceFacts`, and get the same block bytes.
- `test_the_totals_reconcile_with_records_jsonl` (unit): recount every total from the file.

### Deviation — the M5-809 Worktrees row was kept, not dropped

The brief said to drop the M5-809 row only if `origin/master` was the only ref carrying it. It
was not: `origin/feat/m5-809-ledger-mcp` still exists. So the row stays, and the merge is
recorded in prose and in the dependency cell. `tracks.py` already ignores a merged branch's row
(tracks-sweep-trap).

### Rejected — and why not

- **Per-publisher rows.** `publisher` is provider text, which is redistribution (D66), and at
  this n the rows are too sparse to read (D63 rejects publisher-level estimates).
- **Widening `RecordFacts`.** It would cost every non-report reader (see the first Decision).
- **Refusing the report on hash drift.** One bad link would be fatal to everything else. It is
  bucketed and warned instead.
- **Distinct by `document_id`.** Live it adds nothing to `cited`, and it is null for unstored
  documents.
- **Restricting `without_cited` to forecasts *supplied* the bucket but not citing it.** AC1
  says "with and without a cited document of that class". The complement of "with" over the
  included forecasts is that reading. A supplied-but-uncited split can be derived from
  `records.jsonl` if the study wants it.
- **Score cells for the AC2 sets.** AC2 asks for counts. The wave-27 figure (16
  background-only binaries average −11.4) is reproducible from `records.jsonl`, and putting it
  in the report is the study's decision, not this item's.

### Deferred (do not read the absence as an omission)

- **Syndication clusters (M1-321).** Distinct means distinct bytes until a cluster rule exists.
- **Publisher classes (M1-369) and the label sidecar (M1-615).** The seam exists, and every
  document is `unlabelled` until they merge.
- **A CLI line for the block.** `whiskeyjack-bot report` prints states and warnings, as before.
  The block is in `report.json`.

### Standing risk — not verifiable offline

- **Confounding by question type and difficulty.** Exa is the fallback for named-source and
  evidence-poor questions, so its with/without contrast selects on difficulty. This is why the
  block says associations and the arms carry the claims.
- **The class rows are one row today.** Every class figure is the population figure until
  M1-369. A reader must not take `unlabelled` for a class.
- **Labeller determinism.** A non-deterministic labeller would break the report's
  byte-replayability. That is M1-369's property to prove.

### Property tests

`tests/property/test_report_sources_properties.py`, over generated records:

- the partition of every included entry, per dimension, with exact `supplied`, `cited` and
  `distinct_cited` per row and with/without splitting the included forecasts
- byte-identical output under shuffling records and source facts
- the block rebuilt from `records.jsonl` is byte-identical
- every malformed shape is a `ReportError` and no message carries the canary (15 shapes, plus a
  hypothesis pass that never raises anything else)

A reach test requires at least 20 hits each of:

- both reserved buckets plus two providers together
- several classes
- repeated bytes
- score cells on both sides
- an excluded record

### Mutation testing

Each mutant was planted with `__pycache__` cleared before and after (lesson 8). All 16 were
killed (11 before round 1, 5 for its findings):

| Mutant | Killed by |
|---|---|
| count an `unstored` entry twice | partition (unit and property) |
| drop the `unstored` bucket | partition (unit) |
| attribute a drifted document to its provider | partition (unit) |
| read "any background-only fact" as `all` | background-reading edges |
| read "no load-bearing fact" as `all` | background-reading edges |
| put a URL in a `records.jsonl` entry | the canary sweep |
| build the tool's summary outside `derive_report` | `test_the_summary_is_the_report_written_by_report` |
| `without_cited` = every included forecast | with/without split (unit and property) |
| distinct by entry instead of by bytes | hand counts (unit) and partition (property) |
| count excluded records' entries | partition (unit and property) |
| drop the source-facts coverage check | malformed `extra_record` (property) |
| lowercase-only digest check (round 1, B1) | upper-case digest test |
| query tool compares the raw recorded digest (B1) | upper-case digest test |
| render the raw recorded digest (B1) | upper-case digest test |
| no type check on `record_id` (B2) | malformed `json:record_id:list` (property) |
| no type check on the background reading (B2) | malformed `json:load_bearing_background_only:list` (property) |

The distinct-by-entry mutant first survived the property file except through the reach
measurement. The partition property now asserts `distinct_cited` exactly, and kills it on its
own.

### Review

**Round 1, on `ef8a691`: CHANGES REQUESTED, two blocking findings.** Both were reproduced by
execution on the pinned commit before any fix.

- **B1: a valid upper-case digest refused the whole report.** Reproduced through the production
  draft builder and projection: `write_report` raised "a supplied source's content hash is not
  a sha256 digest" and wrote nothing. Fixed with `canonical_sha256` (see the Decision above).
  The query tool uses the same form, so the two cannot disagree. Regression tests cover an
  upper-case digest of a stored document (attributed to asknews, rendered lowercase, and the
  tool reports a match), a non-hex 64-character value (refused, canary not echoed), and a
  property that `canonical_sha256` is total and case-insensitive.
- **B2: a JSON-shaped field escaped as `TypeError`.** Reproduced: a list for
  `load_bearing_background_only` or for `record_id` raised `TypeError` from set or dict
  membership, in both `sources_block` and `render_records`. Fixed by type-checking both fields
  before they are hashed. The malformed-shape table gains a list and an object for every field
  of `SourceFacts` and of `SuppliedSource` (18 shapes).
- **Non-blocking: replay the block from `records.jsonl` alone, score cells included.**
  **Deferred** as a backlog candidate. The block's score cells come from `_score_cells`, the
  same function as every axis's, and rebuilding `AttributionRow`s from `records.jsonl` would be
  a property of the whole report, not of this block. The current property rebuilds every
  `SourceFacts` from the file. The reconciliation unit test recounts every total from the file.

**Round 2, on `3bc59b4`: APPROVE, no blocking findings.** The reviewer re-reproduced both
round-1 failures on `ef8a691` and confirmed them closed on `3bc59b4`:

- Mixed-case and lowercase copies of a digest match the stored document, render lowercase, and
  count as one distinct document, and the query tool agrees.
- All 33 malformed shapes are `ReportError` with no canary.

The one observation repeats round 1's non-blocking replay-from-`records.jsonl` candidate, which
stays Deferred (above).

## M5-808 — refuse purchases after an experiment store is restored

`run_arm` now runs the live worker's `check_storage` over the store and its files, inside the run's
lock and before its first write. A disagreement is an `ExperimentError` with the store's path. Nothing
is bought and the store is left byte for byte as it was. Without the check, a store restored from an
older copy bought the forgotten sample again, and its ceiling did not count the first purchase.

### Decision — one store per directory, and why

`check_storage` reads `<database directory>/.posting-guard`, and a witness does not name its store.
AC2 allows either enforcing one store per directory or telling stores apart.

One per directory needs no new rule for whose witness is whose: the same check refuses a second store
beside one that has bought, and the first store carries on. The operator's real layout already obeys
it: `data/experiments/arms.sqlite3`, with the M1-414 smoke run in its own subdirectory.

The check alone has two gaps. Two new stores started together in an empty directory would both pass,
both buy, and then refuse each other for good. So a run also holds a lock on the directory.

The second gap is a copy (review round 1, B2). `arms.sqlite3` copied to `arms.db`, or copied with its
files to `copy.sqlite3`, agrees with every witness. Whichever bought next made the other look restored.
So the first run records its file name in `.experiment-store.owner`, and only that name may buy.

A store from before this change has no owner recorded. It is claimed on its next run, but only while no
other SQLite file is in the directory: with a copy there, nothing on disk says which is the original, so
neither buys until one is moved. The operator's real store is alone in its directory.

A store given as a symbolic link is refused (review round 2). SQLite follows the link, so the guard is in
the target's directory while the lock, the owner and the `-files` are in the link's. Resolving the path
instead would look for the files of a store always used through its link in the wrong place, and call it
restored. A linked directory is fine: everything then resolves together.

### Decision — refuse, with no repair command, and why

The live ledger has `reconcile_restored` because a live record can be checked against the platform. A
replay purchase has no such witness outside this machine. The runbook gives the two ways on: the newest
copy, or a new store in a new directory.

### Deviation — `check_storage` itself changed, for every caller

It listed the witness directories with `Path.glob`, which returns nothing for a directory it may not
list. An unreadable guard read as "no purchase was ever witnessed" (review round 1, B1; reproduced with
a directory whose files open but which cannot be listed). `witness_files` now treats only a missing
directory as empty and raises `StorageFailure` for the rest. The live worker's check had the same hole,
and so did `reconcile_restored`; both use it.

A witness file nested past the JSON decoder's depth, or holding an id too large for SQLite, left it as
`RecursionError` or `OverflowError`. Both are `StorageFailure` now, for every caller, the live worker
included. Neither ever let a purchase through: the check still raised.

### Rejected — attributing a guard file to a sibling store by looking in its `-files` directory, and why not

It would let stores share a directory, but a sibling whose files were moved would turn into a false
restore. It is also a second rule to keep in step with the witness writer.

### Rejected — checking before every purchase, and why not

The run holds both locks, so only something outside the program can change the store under it. The check
reads every witness, so running it before each purchase costs time that grows with the square of the
run.

### Deferred (do not read the absence as an omission)

- `experiment report` still reads a restored store. It buys nothing, and it judges completeness from
  the spec, so a lost sample shows as missing.
- A process killed between a witness's row and its files leaves a store that refuses to buy. The live
  ledger has the same rule, and no call had been made at that point.

### Standing risk — not verifiable offline

If the database, its `-files` and the directory's guard are all restored from one older copy, nothing
on the machine shows the lost purchase. The live ledger has the same limit. Only the provider's bill
would show it.

Checked read-only on 2026-12-30: the operator's real store (19 witnesses, 19 reservations) passes.

### Review

Round 1 (`c67107e`): two blockers, both fixed. Round 2 (`60936eb`): the first closed, the second still open through a symbolic link; fixed. Round 3 (`159c300`): APPROVE, no observations.
