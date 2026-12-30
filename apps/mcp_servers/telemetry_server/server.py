"""Read-only log, trace and metric queries.

Safety layers: a SELECT-only database user, server-side bound parameters, a database fixed by
configuration (never chosen by the model), and caps on window and row count.
Telemetry text is untrusted data: it is returned verbatim and never interpreted here.
"""

from datetime import datetime, timedelta
from typing import Annotated, Any

from clickhouse_connect.driver.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, Field

READ_ONLY = ToolAnnotations(read_only_hint=True)
MAX_WINDOW = timedelta(hours=6)

Limit = Annotated[int, Field(ge=1, le=200)]
StepSeconds = Annotated[int, Field(ge=10, le=3600)]


def _iso(column: str) -> str:
    """Nanosecond ISO-8601 text: Python datetimes would silently drop three digits."""
    return f"concat(replaceOne(toString({column}), ' ', 'T'), 'Z')"


def _window(start: datetime, end: datetime) -> dict[str, int]:
    if end <= start:
        raise ToolError("end must be after start")
    if end - start > MAX_WINDOW:
        raise ToolError(f"window may not exceed {MAX_WINDOW}")
    return {
        "start": int(start.timestamp() * 1_000_000) * 1000,
        "end": int(end.timestamp() * 1_000_000) * 1000,
    }


IN_WINDOW = (
    "timestamp >= fromUnixTimestamp64Nano({start:Int64}) "
    "AND timestamp < fromUnixTimestamp64Nano({end:Int64})"
)


class LogLine(BaseModel):
    timestamp: str
    service_name: str
    severity: str
    trace_id: str
    span_id: str
    deploy_sha: str
    body: str


class LogResult(BaseModel):
    lines: list[LogLine]
    truncated: bool


class ErrorGroup(BaseModel):
    service_name: str
    severity: str
    pattern: str
    count: int
    first_seen: str
    last_seen: str
    example_trace_id: str


class ErrorSummary(BaseModel):
    groups: list[ErrorGroup]
    truncated: bool


class MetricPoint(BaseModel):
    bucket_start: str
    requests: int
    errors: int
    error_rate: float
    p50_ms: float
    p99_ms: float


class Metrics(BaseModel):
    service_name: str
    step_seconds: int
    points: list[MetricPoint]


class Span(BaseModel):
    timestamp: str
    trace_id: str
    span_id: str
    parent_span_id: str
    service_name: str
    span_name: str
    duration_ms: float
    status: str
    deploy_sha: str
    attributes: dict[str, str]


class Trace(BaseModel):
    spans: list[Span]
    truncated: bool


class TraceSummary(BaseModel):
    trace_id: str
    timestamp: str
    span_name: str
    duration_ms: float
    status: str


class TraceList(BaseModel):
    traces: list[TraceSummary]
    truncated: bool


class AttributeGroup(BaseModel):
    value: str
    requests: int
    errors: int
    error_rate: float


class AttributeBreakdown(BaseModel):
    service_name: str
    attribute: str
    groups: list[AttributeGroup]
    truncated: bool


def build_server(client: Client, database: str) -> MCPServer:
    server = MCPServer("mcp-telemetry")
    logs, traces = f"`{database}`.otel_logs", f"`{database}`.otel_traces"

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return list(client.query(sql, parameters=params).named_results())

    def capped(sql: str, params: dict[str, Any], limit: int) -> tuple[list[dict[str, Any]], bool]:
        """Fetch one extra row so a cut-off result is reported instead of looking complete."""
        found = rows(f"{sql} LIMIT {{cap:UInt32}}", params | {"cap": limit + 1})
        return found[:limit], len(found) > limit

    @server.tool(annotations=READ_ONLY)
    def query_logs(
        start: AwareDatetime,
        end: AwareDatetime,
        service: str | None = None,
        severity: str | None = None,
        contains: str | None = None,
        limit: Limit = 50,
    ) -> LogResult:
        """Log lines in [start, end), oldest first, optionally filtered."""
        where, params = [IN_WINDOW], dict[str, Any](_window(start, end))
        for value, clause, key in (
            (service, "service_name = {service:String}", "service"),
            (severity, "severity_text = {severity:String}", "severity"),
            (contains, "positionCaseInsensitive(body, {contains:String}) > 0", "contains"),
        ):
            if value is not None:
                where.append(clause)
                params[key] = value
        sql = (
            f"SELECT {_iso('timestamp')} AS ts, service_name, severity_text, trace_id, span_id, "
            f"deploy_sha, body FROM {logs} WHERE {' AND '.join(where)} "
            "ORDER BY timestamp, service_name, span_id, body"
        )
        found, truncated = capped(sql, params, limit)
        lines = [
            LogLine(timestamp=r.pop("ts"), severity=r.pop("severity_text"), **r) for r in found
        ]
        return LogResult(lines=lines, truncated=truncated)

    @server.tool(annotations=READ_ONLY)
    def log_error_summary(start: AwareDatetime, end: AwareDatetime) -> ErrorSummary:
        """WARN and ERROR lines grouped by service and message shape (numbers masked)."""
        sql = (
            "SELECT service_name, severity_text AS severity, "
            "replaceRegexpAll(body, '[0-9]+', 'N') AS pattern, count() AS count, "
            f"{_iso('min(timestamp)')} AS first_seen, {_iso('max(timestamp)')} AS last_seen, "
            f"argMin(trace_id, (timestamp, span_id)) AS example_trace_id FROM {logs} "
            f"WHERE {IN_WINDOW} AND severity_text IN ('WARN', 'ERROR') "
            "GROUP BY service_name, severity, pattern "
            "ORDER BY count DESC, service_name, severity, pattern"
        )
        found, truncated = capped(sql, dict(_window(start, end)), 40)
        return ErrorSummary(groups=[ErrorGroup(**r) for r in found], truncated=truncated)

    @server.tool(annotations=READ_ONLY)
    def service_metrics(
        service: str, start: AwareDatetime, end: AwareDatetime, step_seconds: StepSeconds = 60
    ) -> Metrics:
        """Request count, error rate and p50/p99 latency per time bucket."""
        window = _window(start, end)
        if (end - start).total_seconds() / step_seconds > 500:
            raise ToolError("too many buckets; increase step_seconds")
        sql = (
            "SELECT concat(replaceOne(toString(toStartOfInterval(timestamp, "
            "toIntervalSecond({step:UInt32}))), ' ', 'T'), 'Z') AS bucket_start, "
            "count() AS requests, countIf(status_code = 'ERROR') AS errors, "
            "round(errors / requests, 4) AS error_rate, "
            "round(quantileExact(0.5)(duration_ns) / 1e6, 2) AS p50_ms, "
            "round(quantileExact(0.99)(duration_ns) / 1e6, 2) AS p99_ms "
            f"FROM {traces} WHERE service_name = {{service:String}} AND {IN_WINDOW} "
            "GROUP BY bucket_start ORDER BY bucket_start"
        )
        found = rows(sql, window | {"service": service, "step": step_seconds})
        points = [MetricPoint(**r) for r in found]
        return Metrics(service_name=service, step_seconds=step_seconds, points=points)

    @server.tool(annotations=READ_ONLY)
    def error_rate_by_attribute(
        service: str, attribute: str, start: AwareDatetime, end: AwareDatetime
    ) -> AttributeBreakdown:
        """Requests and errors of a service, split by the value of one span attribute.
        Spans without the attribute are grouped under an empty value."""
        sql = (
            "SELECT attributes[{attribute:String}] AS value, count() AS requests, "
            "countIf(status_code = 'ERROR') AS errors, "
            "round(errors / requests, 4) AS error_rate "
            f"FROM {traces} WHERE service_name = {{service:String}} AND {IN_WINDOW} "
            "GROUP BY value ORDER BY value"
        )
        params = _window(start, end) | {"service": service, "attribute": attribute}
        found, truncated = capped(sql, params, 20)
        return AttributeBreakdown(
            service_name=service,
            attribute=attribute,
            groups=[AttributeGroup(**r) for r in found],
            truncated=truncated,
        )

    @server.tool(annotations=READ_ONLY)
    def get_trace(trace_id: str) -> Trace:
        """Every span of one trace, in start order."""
        sql = (
            f"SELECT {_iso('timestamp')} AS ts, trace_id, span_id, parent_span_id, service_name, "
            "span_name, round(duration_ns / 1e6, 3) AS duration_ms, status_code AS status, "
            f"deploy_sha, attributes FROM {traces} WHERE trace_id = {{trace:String}} "
            "ORDER BY timestamp, span_id"
        )
        found, truncated = capped(sql, {"trace": trace_id}, 100)
        return Trace(spans=[Span(timestamp=r.pop("ts"), **r) for r in found], truncated=truncated)

    @server.tool(annotations=READ_ONLY)
    def find_traces(
        service: str,
        start: AwareDatetime,
        end: AwareDatetime,
        errors_only: bool = False,
        min_duration_ms: Annotated[float, Field(ge=0)] = 0,
        limit: Limit = 10,
    ) -> TraceList:
        """Slowest matching spans of a service, to pick a trace worth opening."""
        status = "AND status_code = 'ERROR' " if errors_only else ""
        sql = (
            f"SELECT trace_id, {_iso('timestamp')} AS ts, span_name, "
            "round(duration_ns / 1e6, 3) AS duration_ms, status_code AS status "
            f"FROM {traces} WHERE service_name = {{service:String}} AND {IN_WINDOW} {status}"
            "AND duration_ns >= {min_ns:UInt64} ORDER BY duration_ns DESC, trace_id, span_id"
        )
        params = _window(start, end) | {"service": service, "min_ns": int(min_duration_ms * 1e6)}
        found, truncated = capped(sql, params, limit)
        return TraceList(
            traces=[TraceSummary(timestamp=r.pop("ts"), **r) for r in found], truncated=truncated
        )

    return server
