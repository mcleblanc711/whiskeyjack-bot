-- M1-615 (D63, D53): append-only label sidecars for documents and questions.
--
-- WHY TWO NEW TABLES AND NOT COLUMNS
--
-- D63 makes legitimacy an ex-ante label, and a label is a valid quality signal only if it
-- predicts measured value. The ledger had nowhere to put one: `reliability_tag` is NULL on every
-- document, Exa's `publisher` is NULL on every Exa document and `question_domain` is NULL on every
-- record. A new `ResearchDocument` field cannot carry one, for 019's reason: `research/packet.py`
-- hashes the full `model_dump` of every document, so a new field moves every stored packet hash
-- and `submission_policy` refuses every pending approval. A sidecar keyed to the labelled id
-- changes no existing row, dump or hash. 019 did this once, for one label set, with a table of
-- its own; this is the general pair, so each later labeller (M1-368's provider signals, M1-369's
-- publisher class, M1-207's question form, M1-360's evidence roles) needs no migration.
--
-- WHAT A ROW CLAIMS
--
-- One label: under label set `label_set` at vocabulary version `label_set_version`, the labelled
-- document or question has `label_key` = `label_value`. The vocabulary -- which sets exist, which
-- keys each version has, which values each key admits -- is a closed registry in code
-- (`labels.py`), validated by the writer and again by the reader. It is deliberately NOT a trigger
-- clause: a vocabulary in SQL would make every new label set a DROP/CREATE in a new migration,
-- which is the cost this item exists to remove. The trigger holds the shape; the registry holds
-- the words.
--
-- `label_id` is the row's own UUIDv7, the single-column key every exported table has
-- (`export.py:TableSpec.identifier`): the export reads in its order and compares by it.
--
-- `labelling_id` groups the rows one writer call wrote: one labeller labelling one id under one
-- set version at one moment. "The latest labels" is then one coherent labelling, never keys mixed
-- from two. Every row of a labelling agrees on everything but its key and value, and a labelling
-- lives in exactly one of the two tables; the triggers below hold both.
--
-- The labeller is exactly one of two forms: a program (`labeller_program_version`), or a model
-- (`labeller_model_id` plus the sha256 of the prompt it was given). Never both, never neither.
--
-- WHAT "LABELLED" MEANS
--
-- A document label names a stored `research_documents` row. There is no questions table, so a
-- question label names a `question_id` that the ledger has seen: one on a `forecast_records` row
-- or a `research_runs` row. A label on a question the ledger never touched would be a label about
-- nothing in it.
--
-- BLANK MEANS WHITESPACE OF ANY KIND
--
-- SQLite's one-argument trim() strips spaces only, so `trim(x) = ''` lets a tab-only value through
-- (M1-603's trap, again in 021 as M1-376). Every blank test here strips space, tab, LF, VT, FF and
-- CR. The writer refuses more (Python's str.strip()); this is the ledger's own floor.
--
-- APPEND-ONLY
--
-- Like every evidence table (003): no UPDATE, no DELETE. A relabelling is a new labelling, at the
-- same or a later version, never an edit.
--
-- NOTHING EXISTING CHANGES
--
-- Two new tables, their indexes and their triggers. No existing table, column, trigger or index is
-- touched, so no stored packet hash or record hash can move (AC3; held by
-- tests/unit/test_labels.py against a populated 021 ledger). M1-376's fix to 021's trigger is
-- deliberately not here: it is a DROP/CREATE of an existing trigger, which AC3 forbids. Owner
-- decision, 2026-12-03.

CREATE TABLE document_labels (
    label_id TEXT PRIMARY KEY NOT NULL,
    labelling_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES research_documents (document_id),
    label_set TEXT NOT NULL,
    label_set_version INTEGER NOT NULL,
    label_key TEXT NOT NULL,
    label_value TEXT NOT NULL,
    labeller_program_version TEXT,
    labeller_model_id TEXT,
    labeller_prompt_sha256 TEXT,
    created_at_utc TEXT NOT NULL,
    UNIQUE (labelling_id, label_key)
);

CREATE INDEX idx_document_labels_subject
    ON document_labels (document_id, label_set, label_set_version);

CREATE TABLE question_labels (
    label_id TEXT PRIMARY KEY NOT NULL,
    labelling_id TEXT NOT NULL,
    question_id INTEGER NOT NULL,
    label_set TEXT NOT NULL,
    label_set_version INTEGER NOT NULL,
    label_key TEXT NOT NULL,
    label_value TEXT NOT NULL,
    labeller_program_version TEXT,
    labeller_model_id TEXT,
    labeller_prompt_sha256 TEXT,
    created_at_utc TEXT NOT NULL,
    UNIQUE (labelling_id, label_key)
);

CREATE INDEX idx_question_labels_subject
    ON question_labels (question_id, label_set, label_set_version);

CREATE TRIGGER document_labels_validate_on_insert
BEFORE INSERT ON document_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'document_labels: document_id must name an existing document')
    WHERE NOT EXISTS (
        SELECT 1 FROM research_documents WHERE document_id = NEW.document_id
    );
    SELECT RAISE(ABORT, 'document_labels: label_id, labelling_id, label_set, label_key, label_value and created_at_utc must be non-blank text')
    WHERE typeof(NEW.label_id) IS NOT 'text'
       OR length(trim(NEW.label_id, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.labelling_id) IS NOT 'text'
       OR length(trim(NEW.labelling_id, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_set) IS NOT 'text'
       OR length(trim(NEW.label_set, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_key) IS NOT 'text'
       OR length(trim(NEW.label_key, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_value) IS NOT 'text'
       OR length(trim(NEW.label_value, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.created_at_utc) IS NOT 'text'
       OR length(trim(NEW.created_at_utc, ' ' || char(9, 10, 11, 12, 13))) = 0;
    SELECT RAISE(ABORT, 'document_labels: label_set_version must be an integer of at least 1')
    WHERE typeof(NEW.label_set_version) IS NOT 'integer' OR NEW.label_set_version < 1;
    SELECT RAISE(ABORT, 'document_labels: the labeller is a program version, or a model id with a prompt sha256, and not both')
    WHERE NOT (
        (
            typeof(NEW.labeller_program_version) = 'text'
            AND length(trim(NEW.labeller_program_version, ' ' || char(9, 10, 11, 12, 13))) > 0
            AND NEW.labeller_model_id IS NULL
            AND NEW.labeller_prompt_sha256 IS NULL
        )
        OR (
            NEW.labeller_program_version IS NULL
            AND typeof(NEW.labeller_model_id) = 'text'
            AND length(trim(NEW.labeller_model_id, ' ' || char(9, 10, 11, 12, 13))) > 0
            AND typeof(NEW.labeller_prompt_sha256) = 'text'
            AND length(NEW.labeller_prompt_sha256) = 64
            AND NEW.labeller_prompt_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    );
    SELECT RAISE(ABORT, 'document_labels: every row of a labelling names the same document, set, version, labeller and time')
    WHERE EXISTS (
        SELECT 1 FROM document_labels
        WHERE labelling_id = NEW.labelling_id
          AND (
              document_id IS NOT NEW.document_id
              OR label_set IS NOT NEW.label_set
              OR label_set_version IS NOT NEW.label_set_version
              OR labeller_program_version IS NOT NEW.labeller_program_version
              OR labeller_model_id IS NOT NEW.labeller_model_id
              OR labeller_prompt_sha256 IS NOT NEW.labeller_prompt_sha256
              OR created_at_utc IS NOT NEW.created_at_utc
          )
    );
    SELECT RAISE(ABORT, 'document_labels: a labelling id already names a question labelling')
    WHERE EXISTS (SELECT 1 FROM question_labels WHERE labelling_id = NEW.labelling_id);
END;

CREATE TRIGGER document_labels_no_update
BEFORE UPDATE ON document_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'document_labels is append-only: a label row is never updated');
END;

CREATE TRIGGER document_labels_no_delete
BEFORE DELETE ON document_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'document_labels is append-only: a label row is never deleted');
END;

CREATE TRIGGER question_labels_validate_on_insert
BEFORE INSERT ON question_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'question_labels: question_id must be an integer the ledger has a forecast record or research run for')
    WHERE typeof(NEW.question_id) IS NOT 'integer'
       OR (
           NOT EXISTS (SELECT 1 FROM forecast_records WHERE question_id = NEW.question_id)
           AND NOT EXISTS (SELECT 1 FROM research_runs WHERE question_id = NEW.question_id)
       );
    SELECT RAISE(ABORT, 'question_labels: label_id, labelling_id, label_set, label_key, label_value and created_at_utc must be non-blank text')
    WHERE typeof(NEW.label_id) IS NOT 'text'
       OR length(trim(NEW.label_id, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.labelling_id) IS NOT 'text'
       OR length(trim(NEW.labelling_id, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_set) IS NOT 'text'
       OR length(trim(NEW.label_set, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_key) IS NOT 'text'
       OR length(trim(NEW.label_key, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.label_value) IS NOT 'text'
       OR length(trim(NEW.label_value, ' ' || char(9, 10, 11, 12, 13))) = 0
       OR typeof(NEW.created_at_utc) IS NOT 'text'
       OR length(trim(NEW.created_at_utc, ' ' || char(9, 10, 11, 12, 13))) = 0;
    SELECT RAISE(ABORT, 'question_labels: label_set_version must be an integer of at least 1')
    WHERE typeof(NEW.label_set_version) IS NOT 'integer' OR NEW.label_set_version < 1;
    SELECT RAISE(ABORT, 'question_labels: the labeller is a program version, or a model id with a prompt sha256, and not both')
    WHERE NOT (
        (
            typeof(NEW.labeller_program_version) = 'text'
            AND length(trim(NEW.labeller_program_version, ' ' || char(9, 10, 11, 12, 13))) > 0
            AND NEW.labeller_model_id IS NULL
            AND NEW.labeller_prompt_sha256 IS NULL
        )
        OR (
            NEW.labeller_program_version IS NULL
            AND typeof(NEW.labeller_model_id) = 'text'
            AND length(trim(NEW.labeller_model_id, ' ' || char(9, 10, 11, 12, 13))) > 0
            AND typeof(NEW.labeller_prompt_sha256) = 'text'
            AND length(NEW.labeller_prompt_sha256) = 64
            AND NEW.labeller_prompt_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    );
    SELECT RAISE(ABORT, 'question_labels: every row of a labelling names the same question, set, version, labeller and time')
    WHERE EXISTS (
        SELECT 1 FROM question_labels
        WHERE labelling_id = NEW.labelling_id
          AND (
              question_id IS NOT NEW.question_id
              OR label_set IS NOT NEW.label_set
              OR label_set_version IS NOT NEW.label_set_version
              OR labeller_program_version IS NOT NEW.labeller_program_version
              OR labeller_model_id IS NOT NEW.labeller_model_id
              OR labeller_prompt_sha256 IS NOT NEW.labeller_prompt_sha256
              OR created_at_utc IS NOT NEW.created_at_utc
          )
    );
    SELECT RAISE(ABORT, 'question_labels: a labelling id already names a document labelling')
    WHERE EXISTS (SELECT 1 FROM document_labels WHERE labelling_id = NEW.labelling_id);
END;

CREATE TRIGGER question_labels_no_update
BEFORE UPDATE ON question_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'question_labels is append-only: a label row is never updated');
END;

CREATE TRIGGER question_labels_no_delete
BEFORE DELETE ON question_labels
FOR EACH ROW
BEGIN
    SELECT RAISE(ABORT, 'question_labels is append-only: a label row is never deleted');
END;
