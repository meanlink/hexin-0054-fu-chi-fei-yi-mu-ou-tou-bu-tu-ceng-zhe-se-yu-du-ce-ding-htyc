-- 校准板沾灰处置：测角标废、撤读留底、失准角度补测与判定代次。
-- 规则口径（任务说明）：
--   * 技师只标废试样中受影响的测角；读数一撤，旧分解判定即时失效，原读数/原判定留底。
--   * 尚未回样（awaiting）的旧回样单随标废撤销；已交回样的原试样、回样件、已留样头版不改测。
--   * 只补失准角度，五个角度补齐后才重新分解底色（低秩背景）与漏色（稀疏异常）。
--   * 标废生效后，晚完成的旧分解不得开单、不得放行留样；标废与留样并发时只认当时有效判定。
--   * 补测重试幂等，不重复开回样单。

-- 1) 试样卡新增“角度待补”状态与判定代次。
ALTER TABLE coating_samples
    DROP CONSTRAINT IF EXISTS coating_samples_state_check;
ALTER TABLE coating_samples
    ADD CONSTRAINT coating_samples_state_check
    CHECK (state IN ('queued','rework_local','rework_full','ready','archived','angle_pending'));

ALTER TABLE coating_samples ADD COLUMN IF NOT EXISTS pending_angles integer[] NOT NULL DEFAULT '{}';
ALTER TABLE coating_samples ADD COLUMN IF NOT EXISTS analysis_epoch integer NOT NULL DEFAULT 0;

-- 2) 角度补测轮次：一次标废事件开启（或并入）一个开放轮次，补齐全部失准角度后完成并触发重分解。
CREATE TABLE IF NOT EXISTS sample_angle_rounds (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sample_id bigint NOT NULL REFERENCES coating_samples(id),
    epoch integer NOT NULL,
    withdrawn_angles integer[] NOT NULL CHECK (cardinality(withdrawn_angles) BETWEEN 1 AND 5),
    filled_angles integer[] NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','completed')),
    job_id bigint REFERENCES jobs(id),
    result_state text CHECK (result_state IS NULL OR result_state IN
        ('queued','rework_local','rework_full','ready','archived','angle_pending')),
    metrics jsonb,
    rework_order_id bigint REFERENCES coat_rework(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CHECK (NOT (status = 'completed') OR completed_at IS NOT NULL)
);
-- 每个试样至多一个开放轮次，保证并发标废/补测的线性化。
CREATE UNIQUE INDEX IF NOT EXISTS sample_angle_rounds_open_uidx
    ON sample_angle_rounds(sample_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS sample_angle_rounds_sample_idx ON sample_angle_rounds(sample_id, id);

-- 3) 标废事件流水：每次提交一条，记录受影响角度、原因与操作技师。
CREATE TABLE IF NOT EXISTS sample_angle_scrap_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sample_id bigint NOT NULL REFERENCES coating_samples(id),
    round_id bigint NOT NULL REFERENCES sample_angle_rounds(id),
    epoch integer NOT NULL,
    angles integer[] NOT NULL CHECK (cardinality(angles) BETWEEN 1 AND 5),
    reason text NOT NULL DEFAULT '',
    actor_id bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sample_angle_scrap_events_sample_idx
    ON sample_angle_scrap_events(sample_id, id);

-- 4) 旧判定留底：标废撤读瞬间的状态、指标与八区分解明细快照（原读数仍保留在 scan_values）。
CREATE TABLE IF NOT EXISTS sample_verdict_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sample_id bigint NOT NULL REFERENCES coating_samples(id),
    epoch integer NOT NULL,
    state text NOT NULL,
    background_error double precision CHECK (background_error IS NULL OR background_error >= 0),
    sparse_peak double precision CHECK (sparse_peak IS NULL OR sparse_peak >= 0),
    decomposition_error double precision CHECK (decomposition_error IS NULL OR decomposition_error >= 0),
    low_rank integer CHECK (low_rank IS NULL OR low_rank >= 0),
    zones jsonb NOT NULL,
    trigger text NOT NULL DEFAULT 'angle_scrap' CHECK (trigger IN ('angle_scrap')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sample_verdict_snapshots_sample_idx
    ON sample_verdict_snapshots(sample_id, id);

-- 5) 角度补测读数：每个试样每个角度只保留一份当前补测值；重试为 upsert，不产生新任务/新单。
CREATE TABLE IF NOT EXISTS sample_angle_supplements (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sample_id bigint NOT NULL REFERENCES coating_samples(id),
    angle integer NOT NULL CHECK (angle BETWEEN 0 AND 4),
    values double precision[] NOT NULL CHECK (cardinality(values) = 8),
    round_id bigint NOT NULL REFERENCES sample_angle_rounds(id),
    epoch integer NOT NULL,
    actor_id bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sample_id, angle)
);
CREATE INDEX IF NOT EXISTS sample_angle_supplements_sample_idx
    ON sample_angle_supplements(sample_id);

-- 6) 回样单扩展：允许“已撤销”状态；同一原试样的历史单可留存，同时只允许一张活跃单，
--    从数据库层面保证补测重试/并发不会重复开回样单。
ALTER TABLE coat_rework
    DROP CONSTRAINT IF EXISTS coat_rework_state_check;
ALTER TABLE coat_rework
    ADD CONSTRAINT coat_rework_state_check
    CHECK (state IN ('awaiting','succeeded','superseded','measured','cancelled'));

ALTER TABLE coat_rework
    DROP CONSTRAINT IF EXISTS coat_rework_check;
ALTER TABLE coat_rework
    ADD CONSTRAINT coat_rework_replacement_state_check
    CHECK (
        (state IN ('awaiting','cancelled') AND replacement_id IS NULL)
        OR (state IN ('measured','succeeded','superseded') AND replacement_id IS NOT NULL)
    );

ALTER TABLE coat_rework ADD COLUMN IF NOT EXISTS cancelled_at timestamptz;
ALTER TABLE coat_rework ADD COLUMN IF NOT EXISTS cancel_reason text;
ALTER TABLE coat_rework ADD COLUMN IF NOT EXISTS epoch integer NOT NULL DEFAULT 0;
ALTER TABLE coat_rework ADD COLUMN IF NOT EXISTS round_id bigint REFERENCES sample_angle_rounds(id);

ALTER TABLE coat_rework DROP CONSTRAINT IF EXISTS coat_rework_source_sample_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS coat_rework_active_source_uidx
    ON coat_rework(source_sample_id) WHERE state IN ('awaiting','measured');
CREATE INDEX IF NOT EXISTS coat_rework_source_sample_idx ON coat_rework(source_sample_id);
