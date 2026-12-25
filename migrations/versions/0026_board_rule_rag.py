"""Store edition-scoped rules, evidence and expansions in each catalog batch."""

from alembic import op

revision = "0026_board_rule_rag"
down_revision = "0025_merge_tv_assistant"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE TABLE board_game_agent.library_rulesets (
    batch_id UUID NOT NULL,
    edition_id TEXT NOT NULL,
    ruleset_id TEXT NOT NULL,
    label TEXT NOT NULL,
    language TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    source_resource_id TEXT,
    PRIMARY KEY (batch_id, edition_id, ruleset_id),
    FOREIGN KEY (batch_id, edition_id)
        REFERENCES board_game_agent.library_editions (batch_id, id),
    FOREIGN KEY (batch_id, source_resource_id)
        REFERENCES board_game_agent.library_resources (batch_id, id)
);

CREATE TABLE board_game_agent.library_expansions (
    batch_id UUID NOT NULL,
    edition_id TEXT NOT NULL,
    expansion_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    titles JSONB NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    bgg_id INTEGER,
    release_year INTEGER,
    compatible_rulesets TEXT[] NOT NULL DEFAULT '{}',
    requires TEXT[] NOT NULL DEFAULT '{}',
    incompatible_with TEXT[] NOT NULL DEFAULT '{}',
    incompatibility_refs JSONB NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    linked_edition_id TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, edition_id, expansion_id),
    FOREIGN KEY (batch_id, edition_id)
        REFERENCES board_game_agent.library_editions (batch_id, id)
);

ALTER TABLE board_game_agent.library_resources
    ADD COLUMN expansion_id TEXT,
    ADD CONSTRAINT fk_library_resources_expansion
        FOREIGN KEY (batch_id, edition_id, expansion_id)
        REFERENCES board_game_agent.library_expansions (batch_id, edition_id, expansion_id);

CREATE TABLE board_game_agent.library_rule_chunks (
    batch_id UUID NOT NULL,
    edition_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    expansion_id TEXT NULL,
    requires_expansion_ids TEXT[] NOT NULL DEFAULT '{}',
    overrides_chunk_ids TEXT[] NOT NULL DEFAULT '{}',
    ruleset_ids TEXT[] NOT NULL,
    section_path TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    kind TEXT NOT NULL,
    content_type TEXT NOT NULL,
    source_authority TEXT NOT NULL,
    content_origin TEXT NOT NULL,
    language TEXT NOT NULL,
    source_language TEXT NOT NULL,
    search_tags TEXT[] NOT NULL DEFAULT '{}',
    evidence_refs JSONB NOT NULL,
    visibility TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ai_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    content_sha256 TEXT NOT NULL,
    tsv_en TSVECTOR NOT NULL,
    embedding BYTEA NULL,
    PRIMARY KEY (batch_id, edition_id, chunk_id),
    FOREIGN KEY (batch_id, edition_id)
        REFERENCES board_game_agent.library_editions (batch_id, id),
    FOREIGN KEY (batch_id, edition_id, expansion_id)
        REFERENCES board_game_agent.library_expansions (batch_id, edition_id, expansion_id)
);

CREATE INDEX idx_rule_chunks_lookup ON board_game_agent.library_rule_chunks
    (batch_id, edition_id);
CREATE INDEX idx_rule_chunks_expansion ON board_game_agent.library_rule_chunks
    (batch_id, edition_id, expansion_id);
CREATE INDEX idx_rule_chunks_rulesets ON board_game_agent.library_rule_chunks
    USING GIN (ruleset_ids);
CREATE INDEX idx_rule_chunks_overrides ON board_game_agent.library_rule_chunks
    USING GIN (overrides_chunk_ids);
CREATE INDEX idx_rule_chunks_tsv_en ON board_game_agent.library_rule_chunks
    USING GIN (tsv_en);
CREATE INDEX idx_rule_chunks_trgm ON board_game_agent.library_rule_chunks
    USING GIN (content gin_trgm_ops);
CREATE INDEX idx_rule_chunks_tags ON board_game_agent.library_rule_chunks
    USING GIN (search_tags);

CREATE TABLE board_game_agent.library_rule_notes (
    batch_id UUID NOT NULL,
    edition_id TEXT NOT NULL,
    note_id TEXT NOT NULL,
    expansion_id TEXT NULL,
    requires_expansion_ids TEXT[] NOT NULL DEFAULT '{}',
    kind TEXT NOT NULL,
    ruleset_ids TEXT[] NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL,
    chunk_ids TEXT[] NOT NULL DEFAULT '{}',
    evidence_refs JSONB NOT NULL,
    visibility TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    ai_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (batch_id, edition_id, note_id),
    FOREIGN KEY (batch_id, edition_id)
        REFERENCES board_game_agent.library_editions (batch_id, id),
    FOREIGN KEY (batch_id, edition_id, expansion_id)
        REFERENCES board_game_agent.library_expansions (batch_id, edition_id, expansion_id)
);

CREATE TABLE board_game_agent.library_rule_glossary (
    batch_id UUID NOT NULL,
    edition_id TEXT NOT NULL,
    en_term TEXT NOT NULL,
    zh_term TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    target_section_id TEXT,
    expansion_id TEXT NULL,
    PRIMARY KEY (batch_id, edition_id, en_term),
    FOREIGN KEY (batch_id, edition_id)
        REFERENCES board_game_agent.library_editions (batch_id, id),
    FOREIGN KEY (batch_id, edition_id, expansion_id)
        REFERENCES board_game_agent.library_expansions (batch_id, edition_id, expansion_id)
);

    """)
    for name in ("rulesets", "expansions", "rule_chunks", "rule_notes", "rule_glossary"):
        table = f"board_game_agent.library_{name}"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        condition = (
            "core.current_app_id()='board_game_agent' AND core.app_enabled() "
            "AND EXISTS (SELECT 1 FROM board_game_agent.library_editions d "
            f"WHERE d.batch_id=library_{name}.batch_id AND d.id=library_{name}.edition_id "
            "AND d.enabled) "
            "AND EXISTS (SELECT 1 FROM board_game_agent.library_head h "
            "JOIN board_game_agent.library_entries e ON e.revision=h.revision "
            "JOIN board_game_agent.library_editions d ON d.batch_id=e.batch_id "
            "AND d.id=e.edition_id AND d.enabled "
            f"WHERE h.id=1 AND e.edition_id=library_{name}.edition_id)"
        )
        if name in ("rule_chunks", "rule_notes"):
            condition += " AND visibility='public' AND enabled AND ai_enabled"
        op.execute(
            f"CREATE POLICY library_read ON {table} FOR SELECT TO app_runtime USING ({condition})"
        )
        op.execute(f"GRANT SELECT ON {table} TO app_runtime")


def downgrade():
    op.drop_table("library_rule_glossary", schema="board_game_agent")
    op.drop_table("library_rule_notes", schema="board_game_agent")
    op.drop_table("library_rule_chunks", schema="board_game_agent")
    op.drop_table("library_rulesets", schema="board_game_agent")
    op.drop_constraint(
        "fk_library_resources_expansion",
        "library_resources",
        schema="board_game_agent",
        type_="foreignkey",
    )
    op.drop_column("library_resources", "expansion_id", schema="board_game_agent")
    op.drop_table("library_expansions", schema="board_game_agent")
