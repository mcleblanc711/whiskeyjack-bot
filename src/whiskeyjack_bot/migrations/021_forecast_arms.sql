-- M1-614 (D62): labelled, never-submittable forecast arms in the live ledger.
--
-- WHY A TABLE OF ITS OWN AND NOT A forecast_records ROW OR A WIDER shadow_forecasts
--
-- A live arm is a second forecast generated in the worker pass beside the forecast the worker
-- submits, and stored to be compared with it, never to be posted. Two consumers are queued:
-- M1-410's aggregation members (several samples of the one forecaster model, combined into the
-- submitted forecast, D60) and M1-372's research control (a forecast from the baseline packet
-- beside the submitted extended-packet forecast, D63). Every path that can approve, reserve an
-- idempotency key for, or post a forecast starts from a `forecast_records` row (020's header
-- lists them), so an arm is kept out of that table entirely: the foreign keys from
-- `approval_events`, `lifecycle_events`, `submission_key_reservations`, `submission_attempts`
-- and `submission_reconciliations` refuse an arm id, and the trigger at the bottom of this file
-- refuses an arm id ever becoming a forecast record.
--
-- `shadow_forecasts` (020) cannot hold these rows: its `local_lens_checkpoint_id` is NOT NULL
-- UNIQUE, and relaxing that is a rebuild of an append-only table. So this is a new table, and
-- nothing existing is changed: no column, no existing trigger body.
--
-- WHAT A ROW CLAIMS
--
--   paired_record_id -- the `forecast_records` row this arm is paired with, on the same
--   question and tournament: for an aggregation member, the submitted aggregate it is a member
--   of; for a research control, the submitted forecast it is compared with.
--
--   arm_label, sample_index -- which arm, and which sample of it (0-based). The label is a
--   closed vocabulary checked by the insert trigger, owner-decided 2026-11-30:
--     aggregation_member -- one sample of the forecaster model combined into the submitted
--                           forecast (M1-410, D60);
--     research_control   -- the baseline-packet control beside the submitted forecast (M1-372).
--   (paired_record_id, arm_label, sample_index) is UNIQUE: one row per sample of an arm.
--
--   research_packet_sha256, packet_schema_version, retrieval_run_ids_json -- the packet the
--   model was shown, by the rule `forecast_records.record_json` stamps for the paired record.
--
--   prompt_version, prompt_sha256 -- the prompt the arm was generated under.
--
--   record_json, record_sha256 -- the forecast itself, in the paired record's canonical record
--   form (`forecast.record.canonical_record_json`), with this row's id as its record_id. Same
--   shape, so one parser reads every arm and the record it is paired with.
--
--   raw_output_path, cost_usd, model_invocations -- what the model call returned and cost, as
--   `forecast_records` holds them.
--
-- APPEND-ONLY
--
-- Like every evidence table (003): no UPDATE, no DELETE. A failed sample writes no row here.

CREATE TABLE forecast_arms (
    arm_id TEXT PRIMARY KEY,
    paired_record_id TEXT NOT NULL REFERENCES forecast_records (record_id),
    question_id INTEGER NOT NULL,
    tournament_id TEXT NOT NULL,
    arm_label TEXT NOT NULL,
    sample_index INTEGER NOT NULL,
    research_packet_sha256 TEXT NOT NULL,
    packet_schema_version TEXT NOT NULL,
    retrieval_run_ids_json TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    record_json TEXT NOT NULL,
    record_sha256 TEXT NOT NULL,
    raw_output_path TEXT,
    cost_usd REAL,
    model_invocations INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL,
    UNIQUE (paired_record_id, arm_label, sample_index)
);

-- The row must describe the pairing it claims. Clauses rather than CHECKs, so a later item can
-- widen one (a third label, say) with a DROP/CREATE of this trigger, the 004-019 escape hatch,
-- instead of rebuilding an append-only table.
CREATE TRIGGER forecast_arms_validate_on_insert
BEFORE INSERT ON forecast_arms
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'forecast_arms: an arm id must never also be a forecast record id')
    WHERE EXISTS (
        SELECT 1 FROM forecast_records WHERE record_id = NEW.arm_id
    );
    SELECT RAISE(ABORT, 'forecast_arms: an arm id must never also be a shadow forecast id')
    WHERE EXISTS (
        SELECT 1 FROM shadow_forecasts WHERE shadow_forecast_id = NEW.arm_id
    );
    SELECT RAISE(ABORT, 'forecast_arms: paired_record_id must name a forecast record of the same question and tournament')
    WHERE NOT EXISTS (
        SELECT 1 FROM forecast_records
        WHERE record_id = NEW.paired_record_id
          AND question_id = NEW.question_id
          AND tournament_id = NEW.tournament_id
    );
    SELECT RAISE(ABORT, 'forecast_arms: arm_label must be aggregation_member or research_control')
    WHERE typeof(NEW.arm_label) <> 'text'
       OR NEW.arm_label NOT IN ('aggregation_member', 'research_control');
    SELECT RAISE(ABORT, 'forecast_arms: sample_index must be an integer of at least 0')
    WHERE typeof(NEW.sample_index) <> 'integer' OR NEW.sample_index < 0;
    SELECT RAISE(ABORT, 'forecast_arms: record_json must be the canonical record of this row')
    WHERE NOT json_valid(NEW.record_json)
       OR json_extract(NEW.record_json, '$.record_id') IS NOT NEW.arm_id
       OR json_extract(NEW.record_json, '$.question_id') IS NOT NEW.question_id
       OR json_extract(NEW.record_json, '$.tournament_id') IS NOT NEW.tournament_id
       OR json_extract(NEW.record_json, '$.research_packet_sha256')
          IS NOT NEW.research_packet_sha256
       OR json_extract(NEW.record_json, '$.model_settings.prompt_sha256')
          IS NOT NEW.prompt_sha256
       OR json_extract(NEW.record_json, '$.model_settings.prompt_version')
          IS NOT NEW.prompt_version;
    -- An arm is in no chain (the writer refuses one too): a stored arm must not claim lineage.
    -- json_type, not json_extract, for the parent: a missing key and a JSON null both extract
    -- as SQL NULL, and only the JSON null is the record's canonical "no parent".
    SELECT RAISE(ABORT, 'forecast_arms: an arm''s record must be version 1 with no parent')
    WHERE json_extract(NEW.record_json, '$.forecast_version') IS NOT 1
       OR json_type(NEW.record_json, '$.parent_record_id') IS NOT 'null';
    SELECT RAISE(ABORT, 'forecast_arms: retrieval_run_ids_json must be a non-empty JSON array')
    WHERE NOT json_valid(NEW.retrieval_run_ids_json)
       OR json_type(NEW.retrieval_run_ids_json) IS NOT 'array'
       OR json_array_length(NEW.retrieval_run_ids_json) = 0;
    -- A separate statement so json_each only ever sees a valid array: the clause above has
    -- already aborted on anything else. Every run id is text, and the record's own run is one of
    -- them, as the reader requires.
    SELECT RAISE(ABORT, 'forecast_arms: retrieval_run_ids_json must be text run ids including the record''s run')
    WHERE EXISTS (
        SELECT 1 FROM json_each(NEW.retrieval_run_ids_json)
        WHERE type IS NOT 'text' OR trim(value) = ''
    )
       OR NOT EXISTS (
        SELECT 1 FROM json_each(NEW.retrieval_run_ids_json)
        WHERE type = 'text' AND value = json_extract(NEW.record_json, '$.retrieval_run_id')
    );
    SELECT RAISE(ABORT, 'forecast_arms: model_invocations must be at least 1')
    WHERE typeof(NEW.model_invocations) <> 'integer' OR NEW.model_invocations < 1;
    SELECT RAISE(ABORT, 'forecast_arms: cost_usd must be NULL or a non-negative number')
    WHERE NEW.cost_usd IS NOT NULL
      AND (typeof(NEW.cost_usd) NOT IN ('real', 'integer') OR NEW.cost_usd < 0);
END;

CREATE TRIGGER forecast_arms_no_update
BEFORE UPDATE ON forecast_arms
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'forecast_arms is append-only: a forecast arm is never updated');
END;

CREATE TRIGGER forecast_arms_no_delete
BEFORE DELETE ON forecast_arms
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'forecast_arms is append-only: a forecast arm is never deleted');
END;

-- The other direction, and the guard the whole design rests on: an arm id can never become a
-- forecast record, so nothing that starts from `forecast_records` can ever reach one. A new
-- trigger, as 020's `forecast_records_refuse_shadow_id` was: no existing trigger body changes.
CREATE TRIGGER forecast_records_refuse_arm_id
BEFORE INSERT ON forecast_records
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'forecast_records: a forecast arm id can never become a forecast record')
    WHERE EXISTS (
        SELECT 1 FROM forecast_arms WHERE arm_id = NEW.record_id
    );
END;

-- And the third table: an arm id can never become a shadow forecast either, so the three id
-- spaces stay disjoint whichever row is written first. Also new; 020's bodies are untouched.
CREATE TRIGGER shadow_forecasts_refuse_arm_id
BEFORE INSERT ON shadow_forecasts
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'shadow_forecasts: a forecast arm id can never become a shadow forecast')
    WHERE EXISTS (
        SELECT 1 FROM forecast_arms WHERE arm_id = NEW.shadow_forecast_id
    );
END;
