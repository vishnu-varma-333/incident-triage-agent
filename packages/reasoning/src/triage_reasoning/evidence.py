"""The run's recorded tool responses, with short aliases the model can cite."""

import json
from dataclasses import dataclass, field

from pydantic import JsonValue
from triage_domain import SnapshotRef
from triage_tools.gateway import ToolResult

MAX_ITEM_CHARS = 6000


@dataclass(frozen=True)
class Evidence:
    alias: str
    tool: str
    args: dict[str, JsonValue]
    payload: JsonValue
    ref: SnapshotRef


@dataclass
class EvidenceBook:
    items: list[Evidence] = field(default_factory=list)

    def add(self, tool: str, args: dict[str, JsonValue], result: ToolResult) -> bool:
        """Returns False if this exact response is already held: nothing new was learned."""
        if any(item.ref.snapshot_id == result.ref.snapshot_id for item in self.items):
            return False
        alias = f"E{len(self.items) + 1}"
        self.items.append(Evidence(alias, tool, args, result.payload, result.ref))
        return True

    def by_alias(self, alias: str) -> Evidence | None:
        return next((item for item in self.items if item.alias == alias), None)

    def render(self, sources: tuple[str, ...] = ("",)) -> str:
        """Telemetry is attacker-influenced. Escaping "<" means it cannot close its own tag."""
        blocks = []
        # Aliases stay global, so agents with different views still cite the same IDs.
        for item in self.items:
            if not item.tool.startswith(sources):
                continue
            text = json.dumps(item.payload, sort_keys=True, separators=(",", ":"))
            if len(text) > MAX_ITEM_CHARS:
                text = text[:MAX_ITEM_CHARS] + " ...[cut for length]"
            args = json.dumps(item.args, sort_keys=True)
            body = text.replace("<", "\\u003c")
            blocks.append(
                f'<evidence id="{item.alias}" tool="{item.tool}">\n'
                f"args: {args.replace('<', chr(92) + 'u003c')}\n{body}\n</evidence>"
            )
        return "\n".join(blocks)
