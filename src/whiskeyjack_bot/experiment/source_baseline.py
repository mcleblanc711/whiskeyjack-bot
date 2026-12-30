"""Read-only coverage and syndication census of replay-eligible packets (M1-321, D63).

Use the same selection, prompt archive and fidelity checks as the A0 dry run.
Only aggregate evidence exposure and declared use. Never run an arm or read its scores.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from whiskeyjack_bot.cli import _load_verified_config
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.runner import PreparedArm, _gate, prepare_arm, select
from whiskeyjack_bot.experiment.spec import load_arm_spec
from whiskeyjack_bot.experiment.syndication import RULE, clusters, joining_title
from whiskeyjack_bot.experiment.transforms import ArmDocument, arm_documents
from whiskeyjack_bot.ledger import connect_readonly
from whiskeyjack_bot.report import ReportError, read_source_facts
from whiskeyjack_bot.research.document_labels import match_value
from whiskeyjack_bot.research.quality import source_domains


def _count_title_groups(docs: Sequence[ArmDocument], counts: Counter[str]) -> None:
    """Count the title joins that no content hash supports: the ones that could be false.

    A group is one packet's documents under one joining title with at least two digests. The
    publication gap says which to read first; it cannot tell syndication from a revision.
    """
    groups: dict[str, list[ArmDocument]] = {}
    for doc in docs:
        title = joining_title(doc.rendered.title)
        if title is not None:
            groups.setdefault(title, []).append(doc)
    for group in groups.values():
        if len({doc.content_sha256 for doc in group}) < 2:
            continue
        counts["title_groups"] += 1
        counts["title_groups_mixed_provider"] += len({doc.provider for doc in group}) > 1
        times = [d.rendered.published_at for d in group if d.rendered.published_at is not None]
        counts["title_groups_undated"] += len(times) < len(group)
        if len(times) > 1:
            hours = (max(times) - min(times)).total_seconds() / 3600
            counts["title_groups_over_24h"] += hours > 24
            counts["title_groups_over_72h"] += hours > 72


def census(live: sqlite3.Connection, arm: PreparedArm) -> dict[str, object]:
    records = select(live, arm.loaded)
    roots = (arm.loaded.prompt_path.parent, arm.live_config.forecast.prompt_path.parent)
    dirs = [path for root in dict.fromkeys(roots) for path in (root, root / "archive")]
    excluded: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    exposures: Counter[str] = Counter()
    citations: Counter[str] = Counter()
    domains: Counter[str] = Counter()
    sample = hashlib.sha256()
    for verdict in _gate(live, records, arm, dirs):
        control = verdict.control
        if control is None:
            excluded[str(verdict.reason)] += 1
            continue
        docs = arm_documents(control.model_input, control.packet)
        labels = clusters(docs)
        try:
            facts = read_source_facts(live, verdict.record_id)
        except ReportError:
            raise ExperimentError("a record's recorded sources could not be read") from None
        if {s.source_id: s.content_sha256 for s in facts.supplied} != {
            d.source_id: d.content_sha256 for d in docs
        }:
            raise ExperimentError("recorded sources disagree with the reconstructed packet")
        sample.update(control.forecast_sha256.encode("ascii"))
        counts["eligible"] += 1
        counts["documents"] += len(docs)
        counts["duplicate_hash_packets"] += len({d.content_sha256 for d in docs}) < len(docs)
        _count_title_groups(docs, counts)
        sizes = Counter(labels.values())
        counts["clusters"] += len(sizes)
        counts["multi_document_clusters"] += sum(size > 1 for size in sizes.values())
        counts["a4_applicable_packets"] += len(sizes) < len(docs)
        cited = [s for s in facts.supplied if s.cited]
        uses = Counter(labels[s.source_id] for s in cited)
        counts["cited_documents"] += len(cited)
        counts["cited_clusters"] += len(uses)
        counts["clusters_cited_via_multiple_copies"] += sum(n > 1 for n in uses.values())
        counts["unsupplied_citations"] += facts.unsupplied_citations
        exposures.update({s.publisher_class for s in facts.supplied})
        citations.update({s.publisher_class for s in cited})
        named = source_domains(control.question)
        matched = {d.source_id for d in docs if match_value(d.canonical_url, named) == "match"}
        domains["match" if matched else "missing" if named else "no_named_source"] += 1
        counts["packets_citing_named_host"] += any(s.source_id in matched for s in cited)
    return {
        "arm_sha256": arm.loaded.sha256,
        "eligible_forecasts_sha256": sample.hexdigest(),
        "rule": RULE,
        "selected": len(records),
        "excluded": dict(excluded),
        "counts": dict(counts),
        "resolution_host_packets": dict(domains),
        "publisher_class_packets": {
            label: {"supplied": n, "cited": citations[label]} for label, n in exposures.items()
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--spec", type=Path, default=Path("experiments/arms/a0-control.json"))
    args = parser.parse_args()
    try:
        arm = prepare_arm(
            load_arm_spec(args.spec), _load_verified_config(args.config), files_root=None
        )
        with closing(connect_readonly(args.ledger)) as live:
            live.execute("BEGIN")
            report = census(live, arm)
    except Exception:
        parser.error("cannot verify the source baseline inputs")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
