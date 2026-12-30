-- TTL is wrapped in toDateTime() because the column is DateTime64(9).
-- Rows older than 14 days are purged, so seeders must write timestamps relative to now.
CREATE TABLE IF NOT EXISTS triage.otel_logs (
    timestamp DateTime64(9, 'UTC'),
    service_name LowCardinality(String),
    severity_text LowCardinality(String),
    trace_id String,
    span_id String,
    deploy_sha LowCardinality(String),
    body String,
    attributes Map(LowCardinality(String), String)
) ENGINE = MergeTree()
PARTITION BY toYYYYMM(timestamp)
ORDER BY (service_name, severity_text, timestamp)
TTL toDateTime(timestamp) + INTERVAL 14 DAY;

CREATE TABLE IF NOT EXISTS triage.otel_traces (
    timestamp DateTime64(9, 'UTC'),
    trace_id String,
    span_id String,
    parent_span_id String,
    service_name LowCardinality(String),
    span_name LowCardinality(String),
    duration_ns UInt64,
    status_code LowCardinality(String),
    deploy_sha LowCardinality(String),
    attributes Map(LowCardinality(String), String)
) ENGINE = MergeTree()
PARTITION BY toYYYYMM(timestamp)
ORDER BY (service_name, timestamp, trace_id)
TTL toDateTime(timestamp) + INTERVAL 14 DAY;

-- The telemetry MCP server connects as this user: SELECT on scenario databases only.
CREATE SETTINGS PROFILE IF NOT EXISTS triage_readonly
    SETTINGS readonly = 1, max_execution_time = 10, max_memory_usage = 1000000000;
CREATE USER IF NOT EXISTS triage_ro IDENTIFIED WITH sha256_password BY 'triage_ro_local'
    SETTINGS PROFILE 'triage_readonly';
GRANT SELECT ON scn_*.* TO triage_ro;

-- Live ingestion: OTel Collector -> otel_raw (stores nothing) -> materialized views -> scn_live.
CREATE DATABASE IF NOT EXISTS otel_raw;
CREATE DATABASE IF NOT EXISTS scn_live;
CREATE TABLE IF NOT EXISTS scn_live.otel_logs AS triage.otel_logs;
CREATE TABLE IF NOT EXISTS scn_live.otel_traces AS triage.otel_traces;

CREATE TABLE IF NOT EXISTS otel_raw.otel_logs (
    Timestamp DateTime64(9), TraceId String, SpanId String, TraceFlags UInt8,
    SeverityText LowCardinality(String), SeverityNumber UInt8,
    ServiceName LowCardinality(String), Body String,
    ResourceSchemaUrl LowCardinality(String),
    ResourceAttributes Map(LowCardinality(String), String),
    ScopeSchemaUrl LowCardinality(String), ScopeName String, ScopeVersion LowCardinality(String),
    ScopeAttributes Map(LowCardinality(String), String),
    LogAttributes Map(LowCardinality(String), String), EventName String
) ENGINE = Null;

CREATE TABLE IF NOT EXISTS otel_raw.otel_traces (
    Timestamp DateTime64(9), TraceId String, SpanId String, ParentSpanId String,
    TraceState String, SpanName LowCardinality(String), SpanKind LowCardinality(String),
    ServiceName LowCardinality(String),
    ResourceAttributes Map(LowCardinality(String), String),
    ScopeName String, ScopeVersion String, ScopeAttributes Map(LowCardinality(String), String),
    SpanAttributes Map(LowCardinality(String), String), Duration UInt64,
    StatusCode LowCardinality(String), StatusMessage String,
    Events Nested (Timestamp DateTime64(9), Name LowCardinality(String),
                   Attributes Map(LowCardinality(String), String)),
    Links Nested (TraceId String, SpanId String, TraceState String,
                  Attributes Map(LowCardinality(String), String))
) ENGINE = Null;

CREATE MATERIALIZED VIEW IF NOT EXISTS otel_raw.logs_mv TO scn_live.otel_logs AS
SELECT Timestamp AS timestamp, ServiceName AS service_name, upper(SeverityText) AS severity_text,
       TraceId AS trace_id, SpanId AS span_id,
       ResourceAttributes['vcs.ref.head.revision'] AS deploy_sha, Body AS body,
       LogAttributes AS attributes
FROM otel_raw.otel_logs;

CREATE MATERIALIZED VIEW IF NOT EXISTS otel_raw.traces_mv TO scn_live.otel_traces AS
SELECT Timestamp AS timestamp, TraceId AS trace_id, SpanId AS span_id,
       ParentSpanId AS parent_span_id, ServiceName AS service_name, SpanName AS span_name,
       Duration AS duration_ns, if(upper(StatusCode) = 'ERROR', 'ERROR', 'OK') AS status_code,
       ResourceAttributes['vcs.ref.head.revision'] AS deploy_sha, SpanAttributes AS attributes
FROM otel_raw.otel_traces;

CREATE USER IF NOT EXISTS otel_writer IDENTIFIED WITH sha256_password BY 'otel_writer_local';
GRANT SELECT, INSERT ON otel_raw.* TO otel_writer;
GRANT INSERT ON scn_live.* TO otel_writer;
