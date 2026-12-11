# whiskeyjack-bot

A Metaculus MiniBench forecasting pipeline whose primary product is an **attribution
instrument**: an immutable, replayable record of every forecast, its evidence, and its outcome.
Competing is the venue; attribution is the point. **When a shortcut would weaken the ledger, the
approval boundary, or replayability, do not take it.**

## Read before writing code

1. `CLAUDE_CODE_PROMPT.md` — the Claude Code brief. **Amends** the handoff (owner split; adds
   M1-307/M1-308 X-retrieval scope). Where they conflict, this wins.
2. `CODEX_HANDOFF.md` — full spec: interfaces, ledger design, submission seam, pipeline
   boundaries, test requirements, prohibited claims.
3. `docs/backlog/backlog.csv` — issue-level acceptance criteria, and the single source for
   backlog state. `docs/backlog/decisions.csv` — the `D##` decisions referenced throughout the code.
4. `docs/M0-REVIEW.md`, `docs/M1-NOTES.md` — running record of what shipped and what deviated.
5. `docs/LESSONS.md` — what the *process* has cost, with the measurements. Read it **at every
   milestone stop point and before starting a parallel wave**; 57% of this project's non-merge
   commits are review-round commits, and that file is where the mechanism is written down.
6. `docs/TRACKS.md` — who currently holds the dependency-adding item and the next free migration
   number. Read it before starting a worktree; claim yours there.
7. `config.example.yaml` — the configuration contract.

## Toolchain

Python 3.11, `src/` layout, `uv`. The full gate — **`scripts/gate.sh`** runs all four, cheapest
first, stopping at the first failure. It pins the same hypothesis profile `review-request.py`
pins, so a green `gate.sh` means the same thing as a green gate section in a review request:

```bash
scripts/gate.sh            # ~20 min total; ruff 0.5s, ruff format 0.1s, mypy 1.0s, pytest ~19.5 min
```

**Run it in the background, with no `timeout`.** The suite has grown from ~85 s to 1,174 s (7,000+
tests; measured 2026-12-11), and `timeout 900` around it has killed a green run at exit 124. So
has wrapping it in a 10-minute tool call. `run-review.sh --dry-run` runs the same four gates, so
one of the two is enough per change.

The four it runs, if you want them individually:

```bash
uv run pytest              # offline; sockets are blocked
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src
```

**The inner loop is not the full gate.** For the "prove it fails pre-fix" step, run the one node:

```bash
uv run pytest tests/unit/test_lifecycle.py -k blank_identifier -x   # sub-second
HYPOTHESIS_PROFILE=fast uv run pytest tests/property/test_dedup_properties.py   # 19.7s -> 2.9s
```

`fast` is 25 draws — enough to watch a property fail and then pass, nowhere near enough to trust
one, and never a gate. `review-request.py` and `gate.sh` both override it. Run the full gate once,
at the end of the change, not at each iteration.

`tests/conftest.py` puts pytest's temp root on tmpfs where the platform has one, which took the
suite from 497.7s to 81.3s: `ledger.connect()` opens WAL with real fsyncs and the suite builds
several hundred ledgers per run. Every way out of that hook falls back to pytest's default, so its
failure mode is "slow", never "wrong". See `docs/LESSONS.md`.

CI (`quality-gate`, required on master) runs these plus a gitleaks full-history scan, a
tracked-artifact hygiene check, a backlog lint, a migration hygiene check, a workbook build,
`uv sync --locked`, and a CLI smoke test. `uv.lock` must stay in step with `pyproject.toml` or the
locked sync fails. A second required job, `backlog-status`, gates the Done-flip — see below.

## Code conventions

- `from __future__ import annotations` at the top of every module; fully annotated (`mypy --strict`).
- **Validated models → pydantic v2**, subclassing a strict base (`config._StrictModel`,
  `ConfigDict(extra="forbid")`). Constraints via `Field(...)`, `@field_validator`,
  `@model_validator(mode="after")`.
- **Internal value objects → `@dataclass(frozen=True)`** (see `SnapshotMeta`, `ResolvedTournament`).
- Closed enums are module-level `Literal` aliases, not `enum.Enum`; validate against them at
  runtime with `get_args(...)`.
- Line length 100. No TypedDict/attrs. Subpackages get a one-line-docstring `__init__.py`.
- Each module docstring names its backlog item (e.g. "(M1-201)").

### Error hygiene — project-wide, non-negotiable

Every module owns a sanitized exception (`ConfigError`, `SnapshotError`, `LedgerError`,
`NormalizationError`). The rule: **an error message never echoes stored/file/field values**, and
sanitizing raises use `from None` so an underlying exception cannot reprint a value through its
text or a rendered traceback. Pydantic's own `ValidationError` interpolates the offending input, and
`errors(include_input=False)` is **not** enough: `msg` quotes a union tag, and under
`extra="forbid"` an unknown key *is* its `loc`. Always rebuild it with
`validation_errors.sanitized_problems` (M0-008, D50), which renders schema-authored locations
and pydantic's type slug only. A validator says what is wrong by raising
`authored_error(slug, sentence)` with literal arguments (an AST test enforces it); a plain
`ValueError`'s text is dropped.

Callers only handle the module's own error type, so **every malformed shape must arrive as one** —
a raw `AttributeError`/`KeyError`/`ValueError` escaping is a review finding (it has been, twice).

**Filesystem paths are the one carve-out** (settled M1-401 review, owner decision). "Values" means
*content*: file bodies, field values, stored records, secrets. A path is operator-supplied
configuration, not content, and it is the only thing that makes a load failure actionable — a
`cannot read forecaster prompt` with no path cannot be fixed. So paths **are** rendered, uniformly:
`config.py`, `ledger.py`, `metaculus/snapshots.py`, `prompt.py`, `env_verify.py`. The residual risk
is real but bounded — an operator who pastes a secret into a *path* has already written it to their
config file in plaintext. Do not redact paths in one module while the rest render them; a lone
outlier is worse than either consistent policy.

**Validated operator-supplied configuration values are the second carve-out** (D46, M1-509,
2026-09-24), by the same reasoning. A configured bound is operator configuration, not content,
and a diagnostic that withholds it can be unactionable: `prompts/forecaster.md` prints
`0.001`–`0.999` to the model as a literal while `forecast.min_probability`/`max_probability` may
narrow it, so a repair turn that does not state the real bound asks for something no model can
aim at (M1-403). So `forecast/binary.py` and `forecast/multiple_choice.py` **render** the
configured pair. Two limits keep this narrow. First, a config value that **failed validation**
stays withheld: the threat boundary below classes it as untrusted, which is why the spec-envelope
checks (reached only through `model_copy`, which skips the validators) say "configured pair
withheld". Second, a value that arrives through a question or a provider is **not**
configuration. `forecast/numeric.py` renders none of a question's bounds, because they are
Metaculus payload content and the model is already sent them.

## Hard constraints

- No reachable submission path until M2; `submission.enabled: false` and `dry_run: true` stay the
  committed defaults.
- Never print or persist secrets; env-var **names** only in diagnostics.
- Never persist hidden chain-of-thought; concise auditable rationale fields only.
- Append-only ledger: forecast versions and lifecycle events are never mutated.
- Approval binds to an exact forecast hash; any content change invalidates it.
- Community prediction is **never** a forecaster input in v1.
- Pin `forecasting-tools==0.2.92`; do not float.
- If spec and observed package behaviour conflict, **stop and ask** — do not silently adapt.
- If an acceptance criterion is ambiguous, implement the **stricter reading** and note it.

### Threat and operational boundary

The stricter-reading rule above resolves an ambiguous *criterion*; it does not license
hardening against an arbitrary attacker. The operator and their machine are non-malicious.
Do not invent an attacker who can edit `config.yaml`, deliberately replace configured paths
with devices, or monkeypatch the installed program.

Provider JSON (AskNews, Exa), Metaculus API payloads, LLM output, values read back out of the
ledger, and config values that fail validation are untrusted. Ordinary local I/O failures —
missing or unreadable files, short reads, permission failures and races that can happen without
a malicious operator — remain reachable reliability conditions. Monkeypatching is a test
technique, not a trust classification: it may validly simulate a reachable failure, but cannot
make an otherwise unreachable condition blocking.

Deliberately hostile local state is a **backlog candidate, not a blocker**. Operator-supplied
paths remain renderable configuration under the settled M1-401 carve-out. This boundary does
not weaken the ledger, approval binding, replayability, secret hygiene, submission safety,
paid-call controls, or the rule that malformed shapes arrive as the module's own error type.

## Workflow

- **One backlog item per branch**, in dependency order; commit messages lead with the issue ID.
- Parallel tracks use **git worktrees**, one item each, created by
  `scripts/start-item.sh <ITEM> <slug> [--deps]`. **One worktree per item, named for its branch
  (`../whiskeyjack-m1-303` holds `feat/m1-303-…`), created fresh, removed at merge — never reused
  or renamed.** Each gets its own `uv sync` (`.venv` is gitignored and per-directory). Your main
  checkout stays on `master`; you `cd` between worktrees rather than switching branches.
- **Claim deps and migration numbers in `docs/TRACKS.md` before starting** — one dependency-adding
  item per wave, and migration numbers agreed up front. `start-item.sh` reads the registry from
  **every active `origin` branch** (a claim lives on its branch until merge, so reading only
  `origin/master` was blind to every claim that mattered), ignores rows whose branch is deleted or
  merged, and `--deps` **exits** on a live claim rather than warning. No override flag: if the
  holding branch is abandoned, delete it or drop its row. `scripts/tracks.py claims` lists what is
  live.
- **A workflow change is a track, and it lands between waves.** Nine workflow-layer commits have
  reached master; **six landed while PRs #15 and #16 were open**, and because master merges into
  every active branch daily, each one entered both branches mid-review-cycle. M1-308 spent three
  consecutive rounds of one review under three different request formats, and M1-603's round-5
  request was generated, discarded and regenerated for the same reason. Every one of those changes
  was individually correct; the cost was the timing. Claim the slot in `docs/TRACKS.md` and land it
  at a wave boundary. If it must land mid-wave, **say so in the next review request** — the reviewer
  is stateless and will otherwise read a format change as a substantive one. See `docs/LESSONS.md`.
- **Merge `master` into every active branch daily**: `scripts/sync-worktrees.sh --merge` from the
  main checkout. Reaching a merge 20 commits behind is how one branch pays for all of them at once.
  After any master merge, **name the real surface** in the request: M1-308's remediation diffstat
  was ~11,495 insertions of which almost none was the branch, the rest already approved on #16/#17.
- Branch → PR → **GPT cross-model review** → address findings → merge → `scripts/finish-item.sh
  <ITEM>`. Generate the request with `scripts/review-request.py <ITEM>`; it emits everything
  mechanical and leaves *deliberate choices* and *risk areas* as TODOs for you to write, which is
  the part that decides whether the review takes one round or six. It **runs the four gates and
  refuses to emit anything if one fails** — it used to assert they passed without checking, which
  is how a review request could open with a falsehood. It also **requires a clean working tree**:
  the gates run against the tree while the diff comes from `HEAD`, so with uncommitted work it
  would report a pass for code the reviewer is never shown. `--no-verify` skips both and says so in
  the output. Each request **pins its own `HEAD` and diff base to full commit hashes** and builds
  every range from them, so a round that answers against a different tree contradicts the document
  (PR #19). The diffs stay **embedded** and that is deliberate: round 7 demonstrably read file
  bodies out of the embedded diff. The reviewer runs locally and *can* read the repo, so this is
  no longer about capability — it is that a reviewer handed the code reads it, and a reviewer told
  where to find the code may not. Do not trim the diffs back out.
- **Run the round with `scripts/run-review.sh <ITEM> --round N [--previous-reviewed <sha>]`.** It
  generates the request (same gates, same refusals) and hands it to the local reviewer with
  `codex exec` with an explicit reviewer permission profile, writing an accepted answer to
  `GPT_REVIEW_RESPONSE_<ITEM>_r<N>.md`. The reviewer has read-only repo/runtime access,
  secret-file denials, no tool network access, and no inherited user configuration.
  Project `.codex/config.toml` files are refused to prevent inherited tools or hooks.
  The actual Codex sandbox must pass preflight before an API call. A response must name
  the pinned HEAD, issue an explicit verdict, and have successful brief-inspection events.
  Failed candidates and logs remain in `GPT_REVIEW_ATTEMPT_*` directories; they do not
  consume a round. Read-only is enforced, never treated as advisory. On Ubuntu, bwrap
  may require its own AppArmor `userns` profile; do not disable the global restriction.
  It uses plain `codex exec` pointed at the request, **not `codex exec review`** — that subcommand
  builds its own diff and its own framing, which discards the contract the request spent PRs
  #18/#19/#20 building and turns the round into the unbounded hardening exercise the contract
  exists to prevent. `--dry-run` writes the request and spends nothing. It refuses to overwrite an
  existing response, because a response is the record that a round happened.
  `GPT_REVIEW_*` files are gitignored scaffolding — never commit them.
  Do **not** run `gh pr merge --delete-branch`: it fails while the branch is checked out in a
  sibling worktree. Merge, then `finish-item.sh`.
- **The review has a stopping rule; pass `--round` so the request carries it.** Round 1 is the
  broad implementation review, round 2 verifies the remediation of round 1's findings, and from
  round 3 approval is required unless a finding clears an explicit five-item bar. Rounds 2+
  **require `--previous-reviewed <commit>`** — the exact commit the preceding review names — and
  the request then leads with that pinned commit-to-`HEAD` delta so the next round is not
  another blank-slate audit. Three scope checks apply before severity: the finding must be inside the
  threat model above, introduced or materially amplified by this branch, and reproduced against
  the exact request HEAD. A pre-existing condition is non-blocking only when the branch neither
  depends on it nor increases its reachability or impact. A monkeypatch is valid evidence only
  when it simulates a reachable condition.
- **A pasted review may be stale.** Before writing any fix code, diff the commit the review
  names against `HEAD` and reproduce each finding by execution. This has cost three full rounds
  (M1-308 r6, M1-603 r4, M1-303) — each time a review restated findings that were already closed
  on a newer tree. A finding you cannot reproduce gets a rebuttal, not a fix.
- **Write the deliberate choices before round 1, not after round 5.** 47 of the project's first
  121 non-merge commits were review-round commits, but M1-202 and M1-401 closed in two each
  while M1-305 took ten. The difference is `docs/M1-NOTES.md:165-307` — M1-202's notes are
  written as `### Decision — X, and why`, `### Deviation`, `### Rejected — X, and why not`,
  `### Deferred (do not read the absence as an omission)`, `### Standing risk — not verifiable
  offline`. `review-request.py` emits those five headings; a reviewer who can see that you
  already weighed an option does not propose it as a finding. **M1-202 is the worked example** —
  read it before filling the section.
- **Fuzz pure functions before the first review.** Any hash, tiebreak, canonicalizer or validator
  gets a `tests/property/` pass asserting: never raises outside the module's own error type; a
  total order wherever ordering is claimed; replay-stability across the persisted form
  (`model_dump(mode="json")` → `json.dumps(ensure_ascii=True, sort_keys=True)` → load); and no
  value leak in any message. M1-305's tiebreak took five review rounds on one function for three
  properties a single local run finds.
- Record what shipped, decisions, and deviations in `docs/M1-NOTES.md`.
- **Stop points at end of M0 and end of M1** — summarize and get explicit owner go-ahead.

### Backlog status

Vocabulary: `Not Started` → `In Review` (PR open) → `Done` (**at merge**, not when code lands).
`Blocked` for owner-gated items. `Deferred` for items out of scope for the current phase, with a
`D##` row in `decisions.csv` naming why and the revisit trigger (D40 is the first). It is not
`Blocked`: a deferred item waits on a phase, not on the owner. Only `Done` passes
`backlog-status`, so an item branch on a `Deferred` row fails: un-defer it by decision first.

`docs/backlog/*.csv` are the **single source**. The `.xlsx` is a build output — untracked,
gitignored, rebuilt on demand with `uv run python scripts/backlog_xlsx.py`. Never hand-edit it;
edits there are discarded on the next rebuild. (It was tracked and hand zip-patched until the
workflow-hardening change; that drifted from the CSV once and made every status flip a two-file
edit.) CSVs are CRLF and marked `-text` — rewrite them with a `csv.writer` using
`lineterminator="\r\n"`, or every row shows as changed.

**Flip the row to `Done` on the branch, before the merge.** CI's `backlog-status` job classifies
the branch name into one of three buckets, and **the third one fails**:

- **Item branch** — `feat|feature|fix|bugfix|hotfix` + `/<item>-<slug>`, matched case-insensitively.
  The row must read `Done`. Expect this red for most of a branch's life; it is a checklist item,
  which is why it is a separate job from `quality-gate`. An item with no backlog row fails
  outright — add the row, with acceptance criteria, before opening the PR.
- **Infrastructure** — `chore/ ci/ build/ deps/ dependabot/ docs/ refactor/ release/ revert/ test/`.
  Skipped, along with draft PRs.
- **Anything else** — **fails**, telling you to rename the branch or add the prefix to
  `SKIP_PREFIXES` in `.github/scripts/check_backlog.py`. The first version of this gate skipped
  whatever its pattern missed, and its pattern was anchored to lower case and to `feat|fix`, so
  `feat/M1-303-x` and `feature/m1-303-x` both reported success on a `Not Started` row. A gate
  against forgetting a step must not itself skip silently. `tests/unit/test_check_backlog.py`
  holds the branch-name table; add a case there when you change the rules.

**master requires branches to be up to date before merging** (`required_status_checks.strict`).
That is not bureaucracy: `check-migrations.sh` compares against the `origin/master` of *its own
run*, so with stale checks allowed, two PRs off the same base could each add an `003_*.sql`, both
go green, and the second merge on its old result. Keep syncing daily and the requirement costs
nothing; turning it off silently reopens that collision.

### Owner split

Claude Code owns the judgment-heavy seams (normalization, retrieval, forecast generation,
validation, ledger writers, submission) and, as of 2026-09-03 (owner decision), the entire
former Codex lane too: `M1-605`, `M2-705`, `T-902`, `T-904` and any future acceptance-test
authorship. `M0-003` and `T-901` were already completed under Codex/the 2026-08-28 partial
override and stand as-is — no rework. Codex is retired as a distinct owner in this project;
`docs/backlog/backlog.csv`'s `Suggested Owner` column is historical for rows already `Done`.

**Standing risk this creates, carried forward rather than silently dropped:** the reason
`T-901`–`T-904` were Codex's was independent acceptance-test authorship — written from spec
without reading the implementation, so an implementation bug can't also be baked into the
test meant to catch it. With Claude Code writing both, that independence is gone for
`T-902`/`T-904`. Mitigate by drafting those tests from `CODEX_HANDOFF.md`'s test-requirements
section and the relevant schema/spec sections *before* re-reading the current implementation
in the same sitting, the way `T-901` was already done on the M1-201/M1-501 branch — not a
full substitute for a second author, but it preserves spec-first drafting over
implementation-matching.

## Gotchas

- **`DiscreteQuestion` subclasses `NumericQuestion`** in the pinned SDK. Dispatch on the
  `question_type` literal, never `isinstance` — otherwise an unsupported type silently normalizes
  as numeric (a wrong forecast, not an error). See `questions/normalize.py`.
- **Migration numbers are claimed globally.** `ledger.py` rejects duplicates, so two parallel
  branches each adding `003_*.sql` collide — and if the filenames differ (`003_alpha.sql` vs
  `003_beta.sql`) git merges both cleanly and the collision only appears at runtime. Claim the
  number in `docs/TRACKS.md` before writing the file. `.github/scripts/check-migrations.sh` gates
  uniqueness, contiguity, and the immutability of any migration already on master — but only
  because master requires up-to-date branches; the gate is blind to a collision it never sees.
  **Migration claims in `TRACKS.md` are still advisory** — nothing reads that column — so the
  check is the enforcement, not the registry.
- **`uv.lock` serializes tracks.** Any item adding a dependency (AskNews, Exa) conflicts messily
  with another doing the same. One dependency-adding item per wave, claimed in `docs/TRACKS.md`.
  Unlike migration numbers, the **dependency** claim is checked: `scripts/tracks.py` reads the
  registry off every active `origin` branch and `start-item.sh --deps` refuses to start while a
  live claim exists. A malformed Worktrees table or an unresolvable branch unique to an unmerged
  ref is a hard failure; only a row already present on master proves that a deleted branch is a
  stale landed claim.
- **M1-401 is more than its one-line title** — it also applies the forecaster-prompt v1.1.0 patch
  from `CLAUDE_CODE_PROMPT.md` § B and re-hashes.
