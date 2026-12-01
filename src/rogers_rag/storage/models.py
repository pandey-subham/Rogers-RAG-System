"""Relational schema (design doc section 9) – SQLite dialect.

Arrays / objects are stored as JSON text. The same tables map 1:1 to PostgreSQL
(``text[]`` / ``jsonb``) when the metadata DB moves to a server.
"""

SCHEMA_VERSION = 1

DDL = """
CREATE TABLE IF NOT EXISTS confluence_raw_page (
    page_id        TEXT NOT NULL,
    version        INTEGER NOT NULL,
    space_key      TEXT,
    content_type   TEXT,
    status         TEXT,
    title          TEXT,
    storage_xhtml  TEXT,
    api_payload    TEXT,
    labels         TEXT,
    created_by     TEXT,
    updated_by     TEXT,
    created_at     TEXT,
    updated_at     TEXT,
    fetched_at     TEXT,
    payload_hash   TEXT,
    PRIMARY KEY (page_id, version)
);

CREATE TABLE IF NOT EXISTS confluence_page_tree (
    page_id                 TEXT PRIMARY KEY,
    space_key               TEXT,
    parent_id               TEXT,
    ancestor_ids            TEXT,
    ancestor_titles         TEXT,
    depth                   INTEGER,
    position                INTEGER,
    children_count          INTEGER,
    title                   TEXT,
    content_type            TEXT,
    status                  TEXT,
    url                     TEXT,
    version                 INTEGER,
    page_kind               TEXT,
    epic_key                TEXT,
    page_summary            TEXT,
    page_properties         TEXT,
    own_restrictions        TEXT,
    effective_acl           TEXT,
    index_status            TEXT,
    indexed_version         INTEGER,
    indexed_parser_version  TEXT,
    indexed_context_hash    TEXT,
    last_seen_at            TEXT
);
CREATE INDEX IF NOT EXISTS ix_tree_space ON confluence_page_tree(space_key);
CREATE INDEX IF NOT EXISTS ix_tree_parent ON confluence_page_tree(parent_id);

CREATE TABLE IF NOT EXISTS canonical_document (
    document_id     TEXT PRIMARY KEY,
    page_id         TEXT,
    version         INTEGER,
    parser_version  TEXT,
    markdown        TEXT,
    blocks          TEXT,
    "references"    TEXT,
    stats           TEXT,
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS chunk (
    chunk_id          TEXT PRIMARY KEY,
    document_id       TEXT NOT NULL,
    source            TEXT,
    page_id           TEXT,
    version           INTEGER,
    idx               INTEGER,
    text              TEXT,
    body              TEXT,
    start_offset      INTEGER,
    end_offset        INTEGER,
    token_count       INTEGER,
    content_hash      TEXT,
    metadata          TEXT,
    generated         INTEGER DEFAULT 0,
    embedding_status  TEXT DEFAULT 'PENDING',
    created_at        TEXT
);
CREATE INDEX IF NOT EXISTS ix_chunk_page ON chunk(page_id);
CREATE INDEX IF NOT EXISTS ix_chunk_doc ON chunk(document_id);
CREATE INDEX IF NOT EXISTS ix_chunk_embedding ON chunk(embedding_status);

CREATE TABLE IF NOT EXISTS confluence_page_link (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_page_id    TEXT NOT NULL,
    from_chunk_id   TEXT,
    link_type       TEXT,
    target          TEXT,
    target_page_id  TEXT,
    anchor          TEXT,
    link_text       TEXT,
    resolved        INTEGER
);
CREATE INDEX IF NOT EXISTS ix_link_from ON confluence_page_link(from_page_id);
CREATE INDEX IF NOT EXISTS ix_link_target ON confluence_page_link(target_page_id);

CREATE TABLE IF NOT EXISTS confluence_attachment (
    attachment_id       TEXT PRIMARY KEY,
    page_id             TEXT,
    filename            TEXT,
    media_type          TEXT,
    size_bytes          INTEGER,
    version             INTEGER,
    download_url        TEXT,
    referenced_in_body  INTEGER,
    extraction_status   TEXT,
    extracted_text      TEXT,
    extraction_method   TEXT,
    content_hash        TEXT
);
CREATE INDEX IF NOT EXISTS ix_attachment_page ON confluence_attachment(page_id);

CREATE TABLE IF NOT EXISTS confluence_comment (
    comment_id         TEXT PRIMARY KEY,
    page_id            TEXT,
    parent_comment_id  TEXT,
    location           TEXT,
    highlighted_text   TEXT,
    section_path       TEXT,
    author             TEXT,
    author_key         TEXT,
    storage_xhtml      TEXT,
    resolution         TEXT,
    version            INTEGER,
    created_at         TEXT
);
CREATE INDEX IF NOT EXISTS ix_comment_page ON confluence_comment(page_id);

CREATE TABLE IF NOT EXISTS confluence_user (
    user_key      TEXT PRIMARY KEY,
    display_name  TEXT,
    resolved      INTEGER,
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS ingestion_run (
    run_id       TEXT PRIMARY KEY,
    source       TEXT,
    mode         TEXT,
    space_key    TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    status       TEXT,
    stats        TEXT
);

CREATE TABLE IF NOT EXISTS ingestion_audit (
    run_id               TEXT NOT NULL,
    page_id              TEXT NOT NULL,
    version              INTEGER,
    title                TEXT,
    status               TEXT,
    missing_words        TEXT,
    coverage_ok          INTEGER,
    inventory_missing    TEXT,
    dropped_macros       TEXT,
    unknown_macros       TEXT,
    placeholders         INTEGER,
    incomplete_sections  TEXT,
    used_fallback        INTEGER,
    chunk_count          INTEGER,
    token_total          INTEGER,
    error                TEXT,
    created_at           TEXT,
    PRIMARY KEY (run_id, page_id)
);

CREATE TABLE IF NOT EXISTS sync_state (
    source                   TEXT NOT NULL,
    space_key                TEXT NOT NULL,
    last_full_sync_at        TEXT,
    last_incremental_cursor  TEXT,
    last_run_id              TEXT,
    last_run_status          TEXT,
    PRIMARY KEY (source, space_key)
);
"""
