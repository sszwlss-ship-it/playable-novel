"""全项目唯一版本真源：核心业务表、馆员自治表、触发器与内置种子定义（统一 v2.0.0）。"""

from __future__ import annotations

import json
import sqlite3

DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS blobs (
    sha256      TEXT PRIMARY KEY,
    media_type  TEXT NOT NULL,
    ext         TEXT NOT NULL,
    byte_size   INTEGER NOT NULL,
    rel_path    TEXT NOT NULL,
    meta_json   TEXT NOT NULL DEFAULT '{}',
    ref_count   INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS series (
    series_id       TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    main_work_id    TEXT,
    channel         TEXT NOT NULL DEFAULT 'webnovel'
                    CHECK (channel IN ('literary','webnovel')),
    aura_json       TEXT NOT NULL DEFAULT '{}',
    summary         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS works (
    work_id           TEXT PRIMARY KEY,
    series_id         TEXT NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
    title             TEXT NOT NULL,
    author            TEXT NOT NULL DEFAULT '',
    work_kind         TEXT NOT NULL DEFAULT 'main'
                      CHECK (work_kind IN ('main','sequel','prequel','extra','spinoff','fanwork','rewrite','reskin')),
    continuity_lane   TEXT NOT NULL DEFAULT 'canonical'
                      CHECK (continuity_lane IN ('canonical','parallel')),
    active_edition_id TEXT,
    logline           TEXT NOT NULL DEFAULT '',
    cover_sha         TEXT REFERENCES blobs(sha256),
    collection_tags   TEXT NOT NULL DEFAULT '[]',
    sort_pin          INTEGER NOT NULL DEFAULT 0,
    is_hidden         INTEGER NOT NULL DEFAULT 0,
    deleted_at        TEXT,
    synopsis_digest   TEXT NOT NULL DEFAULT '',
    needs_attention   INTEGER NOT NULL DEFAULT 0,
    attention_reason  TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_works_series ON works(series_id, continuity_lane);
CREATE INDEX IF NOT EXISTS idx_works_deleted ON works(deleted_at);

CREATE TABLE IF NOT EXISTS editions (
    edition_id         TEXT PRIMARY KEY,
    work_id            TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    original_filename  TEXT NOT NULL,
    encoding           TEXT NOT NULL DEFAULT 'utf-8',
    raw_sha256         TEXT NOT NULL REFERENCES blobs(sha256),
    clean_sha256       TEXT REFERENCES blobs(sha256),
    clean_rules_json   TEXT NOT NULL DEFAULT '{}',
    oph_sketch         BLOB,
    char_count         INTEGER NOT NULL DEFAULT 0,
    line_count         INTEGER NOT NULL DEFAULT 0,
    chapter_count      INTEGER NOT NULL DEFAULT 0,
    edition_role       TEXT NOT NULL DEFAULT 'spine'
                       CHECK (edition_role IN ('spine','uncut_superset','variant','subset','duplicate')),
    absorbed_into_id   TEXT REFERENCES editions(edition_id),
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_editions_work ON editions(work_id);
CREATE INDEX IF NOT EXISTS idx_editions_raw_sha ON editions(raw_sha256);

CREATE TABLE IF NOT EXISTS chapters (
    chapter_id    TEXT PRIMARY KEY,
    edition_id    TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    chapter_idx   INTEGER NOT NULL,
    volume_title  TEXT NOT NULL DEFAULT '',
    chapter_title TEXT NOT NULL,
    line_start    INTEGER NOT NULL,
    line_end      INTEGER NOT NULL,
    char_count    INTEGER NOT NULL,
    volume_no      INTEGER NOT NULL DEFAULT 0,
    chapter_kind   TEXT NOT NULL DEFAULT 'main',
    chapter_no     INTEGER NOT NULL DEFAULT 0,
    content_sha256 TEXT NOT NULL DEFAULT '',
    sort_key       TEXT NOT NULL DEFAULT '',
    UNIQUE(edition_id, chapter_idx)
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id          TEXT PRIMARY KEY,
    edition_id        TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    chunk_idx         INTEGER NOT NULL,
    act_no            INTEGER NOT NULL DEFAULT 1,
    chapter_idx_start INTEGER,
    chapter_idx_end   INTEGER,
    line_start        INTEGER NOT NULL,
    line_end          INTEGER NOT NULL,
    char_count        INTEGER NOT NULL,
    slice_digest      TEXT NOT NULL,
    recap_title       TEXT NOT NULL DEFAULT '',
    recap_markdown    TEXT NOT NULL DEFAULT '',
    recap_char_count  INTEGER NOT NULL DEFAULT 0,
    recap_state       TEXT NOT NULL DEFAULT 'pending'
                      CHECK (recap_state IN ('pending','running','draft_ready','approved','failed','stale')),
    review_source     TEXT NOT NULL DEFAULT 'none'
                      CHECK (review_source IN ('none','human_approved','policy_auto_approved')),
    approved_digest   TEXT NOT NULL DEFAULT '',
    quality_score     REAL,
    metrics_json      TEXT NOT NULL DEFAULT '{}',
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(edition_id, chunk_idx)
);
CREATE INDEX IF NOT EXISTS idx_chunks_digest ON chunks(slice_digest);

CREATE TABLE IF NOT EXISTS chunk_revisions (
    revision_id    TEXT PRIMARY KEY,
    chunk_id       TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    revision_no    INTEGER NOT NULL,
    recap_title    TEXT NOT NULL DEFAULT '',
    recap_markdown TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT 'human',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(chunk_id, revision_no)
);

CREATE TABLE IF NOT EXISTS quotes (
    quote_id      TEXT PRIMARY KEY,
    edition_id    TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    chunk_idx     INTEGER NOT NULL,
    chapter_idx   INTEGER,
    line_start    INTEGER NOT NULL,
    line_end      INTEGER NOT NULL,
    sent_idx      INTEGER NOT NULL DEFAULT -1,
    text_sha256   TEXT NOT NULL DEFAULT '',
    verbatim_text TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_quotes_edition_chunk ON quotes(edition_id, chunk_idx);
CREATE INDEX IF NOT EXISTS idx_quotes_text_sha ON quotes(edition_id, text_sha256);

CREATE VIRTUAL TABLE IF NOT EXISTS fts_quotes USING fts5(
    quote_id UNINDEXED,
    edition_id UNINDEXED,
    chunk_idx UNINDEXED,
    verbatim_text,
    tokenize = 'trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_quotes_ai AFTER INSERT ON quotes BEGIN
    INSERT INTO fts_quotes(quote_id, edition_id, chunk_idx, verbatim_text)
    VALUES (new.quote_id, new.edition_id, new.chunk_idx, new.verbatim_text);
END;
CREATE TRIGGER IF NOT EXISTS trg_quotes_ad AFTER DELETE ON quotes BEGIN
    DELETE FROM fts_quotes WHERE quote_id = old.quote_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_quotes_au AFTER UPDATE ON quotes BEGIN
    DELETE FROM fts_quotes WHERE quote_id = old.quote_id;
    INSERT INTO fts_quotes(quote_id, edition_id, chunk_idx, verbatim_text)
    VALUES (new.quote_id, new.edition_id, new.chunk_idx, new.verbatim_text);
END;

CREATE TABLE IF NOT EXISTS chunk_atoms (
    atom_id      TEXT PRIMARY KEY,
    work_id      TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id   TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    chunk_idx    INTEGER NOT NULL,
    category     TEXT NOT NULL CHECK (category IN ('lore','edge','visual')),
    sub_key      TEXT NOT NULL DEFAULT '',
    subject_name TEXT NOT NULL DEFAULT '',
    object_name  TEXT NOT NULL DEFAULT '',
    detail_json  TEXT NOT NULL,
    origin_type  TEXT NOT NULL CHECK (origin_type IN ('fact','inferred')),
    seq_no       INTEGER NOT NULL DEFAULT 0,
    scene_name   TEXT NOT NULL DEFAULT '',
    sentence_idx INTEGER NOT NULL DEFAULT -1,
    text_sha256  TEXT NOT NULL DEFAULT '',
    quote_id     TEXT REFERENCES quotes(quote_id) ON DELETE SET NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_atoms_lookup ON chunk_atoms(work_id, category, subject_name, chunk_idx);
CREATE INDEX IF NOT EXISTS idx_atoms_chunk ON chunk_atoms(edition_id, chunk_idx);

CREATE TABLE IF NOT EXISTS person_shells (
    shell_id       TEXT PRIMARY KEY,
    series_id      TEXT NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
    canonical_name TEXT NOT NULL,
    global_aliases TEXT NOT NULL DEFAULT '[]',
    UNIQUE(series_id, canonical_name)
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id         TEXT PRIMARY KEY,
    series_id         TEXT NOT NULL REFERENCES series(series_id) ON DELETE CASCADE,
    work_id           TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    shell_id          TEXT REFERENCES person_shells(shell_id) ON DELETE SET NULL,
    continuity_lane   TEXT NOT NULL DEFAULT 'canonical',
    entity_type       TEXT NOT NULL
                      CHECK (entity_type IN ('character','faction','place','item','concept','event')),
    name              TEXT NOT NULL,
    aliases_json      TEXT NOT NULL DEFAULT '[]',
    role_tier         TEXT NOT NULL DEFAULT 'supporting'
                      CHECK (role_tier IN ('protagonist','core','supporting','minor')),
    first_chunk_idx   INTEGER NOT NULL DEFAULT 0,
    primary_image_sha TEXT REFERENCES blobs(sha256),
    brief             TEXT NOT NULL DEFAULT '',
    source_layer      TEXT NOT NULL DEFAULT 'assistant' CHECK (source_layer IN ('human','assistant','pipeline')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_entities_work_type ON entities(work_id, entity_type, role_tier);
CREATE INDEX IF NOT EXISTS idx_entities_shell ON entities(shell_id);

CREATE TABLE IF NOT EXISTS relations (
    relation_id     TEXT PRIMARY KEY,
    work_id         TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    from_entity_id  TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    to_entity_id    TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    is_shura_edge   INTEGER NOT NULL DEFAULT 0,
    shura_motif     TEXT NOT NULL DEFAULT '',
    first_chunk_idx INTEGER NOT NULL DEFAULT 0,
    UNIQUE(work_id, from_entity_id, to_entity_id),
    CHECK (from_entity_id < to_entity_id)
);

CREATE TABLE IF NOT EXISTS relation_phases (
    phase_id       TEXT PRIMARY KEY,
    relation_id    TEXT NOT NULL REFERENCES relations(relation_id) ON DELETE CASCADE,
    act_no         INTEGER NOT NULL,
    chunk_start    INTEGER NOT NULL DEFAULT 0,
    chunk_end      INTEGER NOT NULL DEFAULT 999999,
    short_label    TEXT NOT NULL,
    relation_kind  TEXT NOT NULL,
    direction      TEXT NOT NULL DEFAULT 'mutual'
                   CHECK (direction IN ('forward','reverse','mutual')),
    tags_json      TEXT NOT NULL DEFAULT '[]',
    tension_score  REAL NOT NULL DEFAULT 0.0,
    quote_ids_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(relation_id, act_no, relation_kind)
);

CREATE TABLE IF NOT EXISTS extension_definitions (
    ext_key        TEXT PRIMARY KEY,
    display_name   TEXT NOT NULL,
    target_kind    TEXT NOT NULL CHECK (target_kind IN ('series','work','edition','chapter','chunk','entity','relation')),
    schema_version INTEGER NOT NULL DEFAULT 1,
    json_schema    TEXT NOT NULL DEFAULT '{}',
    ui_slot        TEXT NOT NULL DEFAULT '',
    ui_renderer    TEXT NOT NULL DEFAULT 'key_value_cards',
    is_builtin     INTEGER NOT NULL DEFAULT 1,
    enabled        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS extension_values (
    value_id         TEXT PRIMARY KEY,
    target_kind      TEXT NOT NULL,
    target_id        TEXT NOT NULL,
    ext_key          TEXT NOT NULL REFERENCES extension_definitions(ext_key),
    sub_key          TEXT NOT NULL DEFAULT 'default',
    time_slice       TEXT NOT NULL DEFAULT 'all',
    valid_from_chunk INTEGER NOT NULL DEFAULT 0,
    origin_type      TEXT NOT NULL DEFAULT 'fact'
                     CHECK (origin_type IN ('fact','inferred','authored')),
    source_layer     TEXT NOT NULL DEFAULT 'assistant'
                     CHECK (source_layer IN ('human','assistant','pipeline')),
    payload_json     TEXT NOT NULL,
    quote_ids_json   TEXT NOT NULL DEFAULT '[]',
    blob_sha256      TEXT REFERENCES blobs(sha256) ON DELETE SET NULL,
    input_digest     TEXT NOT NULL DEFAULT '',
    version_no       INTEGER NOT NULL DEFAULT 1,
    is_active        INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_ext_lookup ON extension_values(target_kind, target_id, ext_key, sub_key, is_active);
CREATE INDEX IF NOT EXISTS idx_ext_blob ON extension_values(blob_sha256);

CREATE TABLE IF NOT EXISTS stages (
    stage_key     TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    resource_mode TEXT NOT NULL CHECK (resource_mode IN ('cpu','llm','comfy','cloud','human')),
    role          TEXT NOT NULL DEFAULT '',
    depends_on    TEXT NOT NULL DEFAULT '[]',
    sort_order    INTEGER NOT NULL DEFAULT 100,
    enabled       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id          TEXT PRIMARY KEY,
    work_id          TEXT REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id       TEXT REFERENCES editions(edition_id) ON DELETE CASCADE,
    stage_key        TEXT NOT NULL REFERENCES stages(stage_key),
    chunk_idx        INTEGER,
    resource         TEXT NOT NULL,
    required_model   TEXT,
    priority         INTEGER NOT NULL DEFAULT 50,
    state            TEXT NOT NULL DEFAULT 'queued'
                     CHECK (state IN ('queued','running','paused','awaiting_approval','completed','failed','cancelled')),
    waits_for_person INTEGER NOT NULL DEFAULT 0,
    dedup_key        TEXT,
    retry_count      INTEGER NOT NULL DEFAULT 0,
    last_progress_at TEXT,
    checkpoint_json  TEXT NOT NULL DEFAULT '{}',
    input_json       TEXT NOT NULL DEFAULT '{}',
    result_json      TEXT NOT NULL DEFAULT '{}',
    progress_cur     INTEGER NOT NULL DEFAULT 0,
    progress_total   INTEGER NOT NULL DEFAULT 1,
    progress_note    TEXT NOT NULL DEFAULT '',
    error_detail     TEXT NOT NULL DEFAULT '',
    created_by       TEXT NOT NULL DEFAULT 'user',
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    started_at       TEXT,
    finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_sched ON tasks(state, resource, priority DESC, created_at ASC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_dedup_queued ON tasks(dedup_key)
    WHERE state = 'queued' AND dedup_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tasks_waits ON tasks(waits_for_person, state);

CREATE TABLE IF NOT EXISTS effects (
    effect_id    TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    dedup_key    TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    state        TEXT NOT NULL DEFAULT 'pending'
                 CHECK (state IN ('pending','running','done','failed')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT NOT NULL DEFAULT '',
    due_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_effects_due ON effects(state, due_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_effects_active ON effects(kind, dedup_key)
    WHERE state IN ('pending','running');

CREATE TABLE IF NOT EXISTS assistant_sessions (
    session_id        TEXT PRIMARY KEY,
    role              TEXT NOT NULL CHECK (role IN ('steward','classifier','writer','companion')),
    series_id         TEXT REFERENCES series(series_id) ON DELETE SET NULL,
    work_id           TEXT REFERENCES works(work_id) ON DELETE SET NULL,
    spoiler_chunk_cap INTEGER,
    title             TEXT NOT NULL,
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS assistant_messages (
    msg_id          TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES assistant_sessions(session_id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user','assistant','tool')),
    assistant_role  TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL,
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    quote_ids_json  TEXT NOT NULL DEFAULT '[]',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS assistant_memories (
    memory_id      TEXT PRIMARY KEY,
    role           TEXT NOT NULL,
    scope_id       TEXT NOT NULL DEFAULT 'global',
    mem_key        TEXT NOT NULL,
    mem_value_json TEXT NOT NULL,
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(role, scope_id, mem_key)
);

CREATE TABLE IF NOT EXISTS alerts (
    alert_id       TEXT PRIMARY KEY,
    level          TEXT NOT NULL CHECK (level IN ('info','warning','critical')),
    category       TEXT NOT NULL,
    work_id        TEXT REFERENCES works(work_id) ON DELETE CASCADE,
    title          TEXT NOT NULL,
    detail         TEXT NOT NULL,
    suggested_json TEXT NOT NULL DEFAULT '{}',
    state          TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','handled','ignored')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    resolved_at    TEXT
);

CREATE TABLE IF NOT EXISTS operation_log (
    op_id           TEXT PRIMARY KEY,
    actor           TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    summary         TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    before_snapshot TEXT NOT NULL,
    after_snapshot  TEXT NOT NULL,
    is_reverted     INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS reading_state (
    work_id          TEXT PRIMARY KEY REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id       TEXT REFERENCES editions(edition_id) ON DELETE SET NULL,
    preferred_mode   TEXT NOT NULL DEFAULT 'dual' CHECK (preferred_mode IN ('dual','plain')),
    last_chunk_idx   INTEGER NOT NULL DEFAULT 0,
    last_chapter_idx INTEGER NOT NULL DEFAULT 0,
    chunk_scroll     REAL NOT NULL DEFAULT 0.0,
    chapter_scroll   REAL NOT NULL DEFAULT 0.0,
    bookmarks_json   TEXT NOT NULL DEFAULT '[]',
    updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS model_calls (
    call_id     TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    provider    TEXT NOT NULL,
    model       TEXT NOT NULL DEFAULT '',
    base_url    TEXT NOT NULL DEFAULT '',
    purpose     TEXT NOT NULL DEFAULT '',
    target      TEXT NOT NULL DEFAULT '',
    chars_sent  INTEGER NOT NULL DEFAULT 0,
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 1,
    note        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS change_proposals (
    proposal_id    TEXT PRIMARY KEY,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    session_id     TEXT,
    assistant_role TEXT NOT NULL DEFAULT 'steward',
    title          TEXT NOT NULL,
    reason         TEXT NOT NULL,
    action_json    TEXT NOT NULL,
    impact_json    TEXT NOT NULL DEFAULT '{}',
    items_json     TEXT NOT NULL DEFAULT '[]',
    status         TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('observed','pending','approved','rejected','executed','failed','rolled_back')),
    result         TEXT NOT NULL DEFAULT '',
    op_id          TEXT REFERENCES operation_log(op_id),
    decided_at     TEXT
);

-- 原始文件账本：每本进来的 .txt/.md 先按 sha256 幂等登记，再按书名主干 + 4 路 LSH 桶检索 work_groups。
CREATE TABLE IF NOT EXISTS raw_files (
    sha256              TEXT PRIMARY KEY,
    filename            TEXT NOT NULL DEFAULT '',
    title_stem          TEXT NOT NULL DEFAULT '',
    sample_buckets_json TEXT NOT NULL DEFAULT '[]',
    byte_size           INTEGER NOT NULL DEFAULT 0,
    char_count          INTEGER NOT NULL DEFAULT 0,
    group_id            TEXT NOT NULL DEFAULT '',
    role                TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'indexed'
                        CHECK (status IN ('indexed','grouped','merged','waiting_base','skipped','duplicate')),
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_raw_files_stem ON raw_files(title_stem);
CREATE INDEX IF NOT EXISTS idx_raw_files_group ON raw_files(group_id);

-- 持久化作品组表：替代旧版每次 DELETE FROM 全表抹除的 flow_v2_* 跑批快照三表。
CREATE TABLE IF NOT EXISTS work_groups (
    group_id            TEXT PRIMARY KEY,
    last_run_id         TEXT NOT NULL DEFAULT '',
    name                TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending',
    canonical_file_id   TEXT NOT NULL DEFAULT '',
    needs_review        INTEGER NOT NULL DEFAULT 0,
    summary_json        TEXT NOT NULL DEFAULT '{}',
    title_stem          TEXT NOT NULL DEFAULT '',
    sample_buckets_json TEXT NOT NULL DEFAULT '[]',
    group_kind          TEXT NOT NULL DEFAULT 'shelved',
    canonical_work_id   TEXT NOT NULL DEFAULT '',
    series_id           TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE TABLE IF NOT EXISTS work_group_files (
    group_id      TEXT NOT NULL REFERENCES work_groups(group_id) ON DELETE CASCADE,
    file_id       TEXT NOT NULL,
    source_name   TEXT NOT NULL DEFAULT '',
    role          TEXT NOT NULL DEFAULT '',
    merged        INTEGER NOT NULL DEFAULT 0,
    cleaned_chars INTEGER NOT NULL DEFAULT 0,
    manifest_path TEXT NOT NULL DEFAULT '',
    clean_path    TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    sha256        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    PRIMARY KEY (group_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_work_groups_status ON work_groups(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_work_groups_stem ON work_groups(title_stem);

-- 产物4：金字塔三级脉络中的卷级摘要（总纲在 works.synopsis_digest，分段在 chunks）。
CREATE TABLE IF NOT EXISTS volume_recaps (
    volume_recap_id TEXT PRIMARY KEY,
    work_id         TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id      TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    volume_no       INTEGER NOT NULL DEFAULT 0,
    volume_title    TEXT NOT NULL DEFAULT '',
    recap_text      TEXT NOT NULL DEFAULT '',
    chapter_count   INTEGER NOT NULL DEFAULT 0,
    based_on_digest TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(work_id, edition_id, volume_no)
);

-- 产物5：锚定 (volume_no, chapter_no) 的剧情原子与人物关系变化边。
CREATE TABLE IF NOT EXISTS story_atoms (
    atom_id          TEXT PRIMARY KEY,
    work_id          TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id       TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    volume_no        INTEGER NOT NULL DEFAULT 0,
    chapter_no       INTEGER NOT NULL DEFAULT 0,
    chapter_title    TEXT NOT NULL DEFAULT '',
    atom_kind        TEXT NOT NULL DEFAULT 'event',
    subject_name     TEXT NOT NULL DEFAULT '',
    detail_json      TEXT NOT NULL DEFAULT '{}',
    quote_id         TEXT REFERENCES quotes(quote_id) ON DELETE SET NULL,
    source_chunk_idx INTEGER NOT NULL DEFAULT 0,
    seq_no           INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_story_atoms_anchor ON story_atoms(work_id, volume_no, chapter_no);
CREATE INDEX IF NOT EXISTS idx_story_atoms_chunk ON story_atoms(edition_id, source_chunk_idx);

CREATE TABLE IF NOT EXISTS relation_edges (
    edge_id          TEXT PRIMARY KEY,
    work_id          TEXT NOT NULL REFERENCES works(work_id) ON DELETE CASCADE,
    edition_id       TEXT NOT NULL REFERENCES editions(edition_id) ON DELETE CASCADE,
    from_name        TEXT NOT NULL,
    to_name          TEXT NOT NULL,
    relation_kind    TEXT NOT NULL DEFAULT 'alliance',
    change_type      TEXT NOT NULL DEFAULT 'interaction'
                     CHECK (change_type IN ('alliance','betrayal','mentor','conflict','romance','kinship','interaction')),
    volume_no        INTEGER NOT NULL DEFAULT 0,
    chapter_no       INTEGER NOT NULL DEFAULT 0,
    source_chunk_idx INTEGER NOT NULL DEFAULT 0,
    short_label      TEXT NOT NULL DEFAULT '',
    evidence_json    TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE(work_id, from_name, to_name, relation_kind, change_type, volume_no, chapter_no)
);
CREATE INDEX IF NOT EXISTS idx_relation_edges_anchor ON relation_edges(work_id, volume_no, chapter_no);
CREATE INDEX IF NOT EXISTS idx_relation_edges_pair ON relation_edges(work_id, from_name, to_name);

-- 馆员自治运行期所需表（原散落在 mailbox/dreaming/shift_coordinator 中偷偷 CREATE TABLE）。
CREATE TABLE IF NOT EXISTS agent_mailboxes (
    mail_id                  TEXT PRIMARY KEY,
    case_id                  TEXT NOT NULL DEFAULT '',
    sender                   TEXT NOT NULL CHECK (sender IN ('steward','librarian','boss')),
    recipient                TEXT NOT NULL CHECK (recipient IN ('steward','librarian','boss')),
    kind                     TEXT NOT NULL,
    work_id                  TEXT NOT NULL DEFAULT '',
    peer_work_id             TEXT NOT NULL DEFAULT '',
    subject                  TEXT NOT NULL,
    hypothesis_or_verdict    TEXT NOT NULL,
    recommended_action       TEXT NOT NULL DEFAULT '',
    recommended_args_json    TEXT NOT NULL DEFAULT '{}',
    quote_ids_json           TEXT NOT NULL DEFAULT '[]',
    investigation_trace_json TEXT NOT NULL DEFAULT '[]',
    confidence               REAL NOT NULL DEFAULT 0.85,
    status                   TEXT NOT NULL DEFAULT 'unread'
                             CHECK (status IN ('unread','processing','resolved','archived')),
    created_at               TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_agent_mail_inbox ON agent_mailboxes(recipient, status, created_at ASC);
CREATE TABLE IF NOT EXISTS agent_open_cases (
    case_id              TEXT PRIMARY KEY,
    work_id              TEXT NOT NULL,
    peer_work_id         TEXT NOT NULL DEFAULT '',
    question             TEXT NOT NULL,
    initial_hypothesis   TEXT NOT NULL,
    wake_condition_type  TEXT NOT NULL DEFAULT 'min_approved_chunks',
    wake_threshold       INTEGER NOT NULL DEFAULT 2,
    evidence_notes_json  TEXT NOT NULL DEFAULT '[]',
    quote_ids_json       TEXT NOT NULL DEFAULT '[]',
    state                TEXT NOT NULL DEFAULT 'parked'
                         CHECK (state IN ('parked','ready_to_wake','closed')),
    resolution           TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_open_cases_state ON agent_open_cases(state, work_id);
CREATE TABLE IF NOT EXISTS boss_periodic_reports (
    report_id    TEXT PRIMARY KEY,
    health_score INTEGER NOT NULL,
    headline     TEXT NOT NULL,
    report_json  TEXT NOT NULL,
    markdown_txt TEXT NOT NULL,
    is_read      INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE TABLE IF NOT EXISTS agent_dream_pool (
    entry_id        TEXT PRIMARY KEY,
    source_type     TEXT NOT NULL,
    scope_id        TEXT NOT NULL DEFAULT 'global',
    raw_text        TEXT NOT NULL,
    topic_key       TEXT NOT NULL DEFAULT '',
    prelim_score    INTEGER NOT NULL DEFAULT 5,
    recall_hits     INTEGER NOT NULL DEFAULT 1,
    dream_state     TEXT NOT NULL DEFAULT 'unstaged'
                    CHECK (dream_state IN ('unstaged', 'dreamed', 'discarded')),
    decision_action TEXT NOT NULL DEFAULT '',
    final_score     INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    dreamed_at      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_dream_pool_state ON agent_dream_pool(dream_state, created_at ASC);
CREATE TABLE IF NOT EXISTS agent_dream_runs (
    dream_id        TEXT PRIMARY KEY,
    scanned_count   INTEGER NOT NULL DEFAULT 0,
    pinned_count    INTEGER NOT NULL DEFAULT 0,
    superseded_cnt  INTEGER NOT NULL DEFAULT 0,
    discarded_cnt   INTEGER NOT NULL DEFAULT 0,
    report_json     TEXT NOT NULL,
    diary_markdown  TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE TABLE IF NOT EXISTS agent_shift_checkpoints (
    thread_id   TEXT PRIMARY KEY,
    next_node   TEXT NOT NULL,
    state_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TRIGGER IF NOT EXISTS trg_series_ext_cleanup AFTER DELETE ON series BEGIN
    DELETE FROM extension_values WHERE target_kind = 'series' AND target_id = old.series_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_works_ext_cleanup AFTER DELETE ON works BEGIN
    DELETE FROM extension_values WHERE target_kind = 'work' AND target_id = old.work_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_editions_ext_cleanup AFTER DELETE ON editions BEGIN
    DELETE FROM extension_values WHERE target_kind = 'edition' AND target_id = old.edition_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_chapters_ext_cleanup AFTER DELETE ON chapters BEGIN
    DELETE FROM extension_values WHERE target_kind = 'chapter' AND target_id = old.chapter_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_chunks_ext_cleanup AFTER DELETE ON chunks BEGIN
    DELETE FROM extension_values WHERE target_kind = 'chunk' AND target_id = old.chunk_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_entities_ext_cleanup AFTER DELETE ON entities BEGIN
    DELETE FROM extension_values WHERE target_kind = 'entity' AND target_id = old.entity_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_relations_ext_cleanup AFTER DELETE ON relations BEGIN
    DELETE FROM extension_values WHERE target_kind = 'relation' AND target_id = old.relation_id;
END;
"""

BUILTIN_STAGES = [
    ("raw", "原始", "cpu", "", "[]", 10, 1),
    ("split", "切章", "llm", "classifier", '["raw"]', 20, 1),
    ("tag", "打标", "llm", "classifier", '["split"]', 30, 1),
    ("recap", "故事脉络", "llm", "writer", '["split"]', 40, 1),
    # 确认故事脉络后，用 Python 和 SQL 更新人物关系及角色档案。
    ("graph", "关系", "cpu", "writer", '["recap"]', 50, 1),
    ("dossier", "人物档案", "cpu", "writer", '["recap"]', 60, 1),
    ("book_intro", "书籍简介", "llm", "writer", '["recap"]', 70, 1),
    ("work_details", "整理全书资料", "cpu", "writer", '["recap"]', 80, 1),
    ("synopsis", "生成全书总纲", "llm", "writer", '["work_details"]', 90, 1),
]

# 同时覆盖 01 §2.2 与前端 slot-registry 内置键名，确保前后端插槽 100% 互通
BUILTIN_EXTENSIONS = [
    ("work.tags", "作品多维标签", "work", {"type": "array"}, "shelf.card.badges", "badge_list"),
    ("work.tag_meta", "标签置信度与命中证据", "work", {"type": "object"}, "task.detail.panels", "key_value_cards"),
    ("work.guide", "全书阅读导览与排雷", "work", {"type": "object"}, "reader.header.guide", "markdown"),
    ("chunk.lore", "本片七类设定资料", "chunk", {"type": "object"}, "reader.margin.widgets", "key_value_cards"),
    ("entity.dossier", "人物时期档案与评传", "entity", {"type": "object"}, "person.tabs", "markdown"),
    ("entity.persona_card", "人物分幕爽感与双面档案", "entity", {"type": "object"}, "person.codex", "key_value_cards"),
    ("entity.soul_theater", "人物主观锐评与情境微剧场", "entity", {"type": "object"}, "person.theater", "key_value_cards"),
    ("entity.visual_spec", "去修辞视觉外貌规格", "entity", {"type": "object"}, "person.tabs", "key_value_cards"),
    ("art.slot", "角色与书级画面槽位", "entity", {"type": "object"}, "person.art.board", "media_gallery"),
    ("work.continuation", "平行分支续写手稿", "work", {"type": "object"}, "reader.margin.widgets", "markdown"),
    ("entity.fate", "人物阶段命运节点", "entity", {"type": "object"}, "person.tabs", "key_value_cards"),
    ("relation.commentary", "关系张力考据批注", "relation", {"type": "object"}, "relation.inspector.panels", "markdown"),
]

DEFAULT_SETTINGS = {
    "theme": "gold",
    "cloud_enabled": False,
    "cloud_confirm_before_send": True,
    "cloud_usage": "off",
    "recap_auto_approve_threshold": 85,
    "chunk_target_chars": 24000,
    "temperature": 0.35,
    "timeout_sec": 180,
    "max_retries": 2,
    "max_chunks_per_wave": 20,
    "reader_font_size": 15,
    "reader_line_width": 72,
    "language": "zh-CN",
    "shelf_rows": ["殿堂封神榜", "家族史诗", "古典仙侠", "都市职场", "世情白描"],
    "stage_switches": {
        "raw": True,
        "split": True,
        "tag": True,
        "recap": True,
        "graph": True,
        "dossier": True,
    },
    "autopilot_enabled": True,
    "autopilot_watch_inbox": True,
    "autopilot_taster_chunks": 3,
    "autopilot_series_mode": True,
    "autopilot_series_cooldown_sec": 60,
    "autopilot_series_batch_size": 8,
    "autopilot_pending_series_ids": [],
    "autopilot_active_series_id": "",
    "autopilot_series_cooldown_until": 0,
    "autopilot_priority_series_ids": [],
    "gpu_wave_size": 25,
    "gpu_wave_state": {},
    "gpu_wave_phase_model": {"tag": "qwen4_35b", "recap": "gemma12b", "synopsis": "gemma12b"},
    "recap_quality_threshold": 60,
    "assistant_names": {
        "steward": "馆长",
        "classifier": "分类馆员",
        "writer": "写作馆员",
        "companion": "伴读馆员",
    },
    "assistant_permissions": {
        "allow_enqueue": True,
        "allow_switch_model": True,
        "allow_propose_edit": True,
    },
    "steward_rules_mode": "observe_only_v20",
    "last_backup_at": "尚未执行手动热备份",
}


def seed_builtin_metadata(conn: sqlite3.Connection) -> None:
    for row in BUILTIN_STAGES:
        conn.execute(
            """INSERT OR IGNORE INTO stages
               (stage_key, display_name, resource_mode, role, depends_on, sort_order, enabled)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            row,
        )
    for ext_key, disp, t_kind, j_schema, slot, renderer in BUILTIN_EXTENSIONS:
        conn.execute(
            """INSERT OR IGNORE INTO extension_definitions
               (ext_key, display_name, target_kind, schema_version, json_schema, ui_slot, ui_renderer, is_builtin, enabled)
               VALUES (?, ?, ?, 1, ?, ?, ?, 1, 1)""",
            (ext_key, disp, t_kind, json.dumps(j_schema, ensure_ascii=False), slot, renderer),
        )
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings(key, value_json) VALUES (?, ?)",
            (k, json.dumps(v, ensure_ascii=False)),
        )
