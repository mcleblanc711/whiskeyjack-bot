"""Who an arm may draw from, and what generation settings it binds to (M5-806; M5-805).

Moved out of :mod:`whiskeyjack_bot.experiment.runner` so the paired report (M5-805) can apply the
same population rule and check the same settings digest without importing the runner, which
imports the priced client and the spend journal. A report that spends nothing should not be able
to reach either. :mod:`runner` imports both from here; neither definition changed in the move.
"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Final

from whiskeyjack_bot.config import AppConfig
from whiskeyjack_bot.experiment.arm_store import canonical_json
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.report import ReportError, classify, read_facts

# The population an arm draws from (SOURCE-ALPHA "Data"): the attribution report's own rule --
# the latest posted version of each question outside the test tournaments -- restricted to a
# question whose latest resolution is a real one.
POPULATION_STATES: Final = frozenset({"scored", "resolved_unscored"})


def settings_sha256(config: AppConfig) -> str:
    """The generation settings an arm binds to, beyond its spec.

    Everything ``generate_forecast`` reads from configuration except what the spec already names
    (model name, prompt) and what is not a setting (the credential variable's name): the model
    call's bounds, the forecast bounds and output rules, the numeric calibration, and the
    freshness window the fidelity gate rebuilds packets with.
    """
    model = config.model.model_dump(mode="json", exclude={"name", "api_key_env"})
    forecast = config.forecast.model_dump(mode="json", exclude={"prompt_path", "prompt_version"})
    payload = {
        "model": model,
        "forecast": forecast,
        "numeric_calibration": config.numeric_calibration.model_dump(mode="json"),
        "freshness_days_default": config.retrieval.freshness_days_default,
    }
    return hashlib.sha256(canonical_json(payload).encode("ascii")).hexdigest()


def population(live: sqlite3.Connection) -> tuple[str, ...]:
    """The control records an arm may draw from, in ``record_id`` (UUIDv7, time) order."""
    try:
        ids = [
            str(row[0])
            for row in live.execute(
                "SELECT record_id FROM forecast_records ORDER BY record_id"
            ).fetchall()
        ]
        rows = classify([read_facts(live, record_id) for record_id in ids])
    except (ReportError, sqlite3.Error):
        raise ExperimentError("cannot read the live ledger's population") from None
    return tuple(
        row.facts.record_id
        for row in rows
        if row.exclusion is None and row.state in POPULATION_STATES
    )
