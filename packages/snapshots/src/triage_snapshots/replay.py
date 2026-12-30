"""Answer tool calls from recorded snapshots, with no network."""

from collections import defaultdict, deque
from collections.abc import Iterable

from pydantic import JsonValue
from triage_domain import SnapshotRef

from triage_snapshots.store import SnapshotStore, args_hash


class ReplayMissError(LookupError):
    """The replayed run asked for something the original run never recorded."""


class ReplaySource:
    def __init__(self, store: SnapshotStore, manifest: Iterable[SnapshotRef]) -> None:
        """manifest must be in capture order: the same call can answer differently over time."""
        self.store = store
        self._queues: defaultdict[tuple[str, str], deque[SnapshotRef]] = defaultdict(deque)
        for ref in manifest:
            self._queues[(ref.tool_name, ref.args_hash)].append(ref)

    def take(self, tool_name: str, args: dict[str, JsonValue]) -> tuple[SnapshotRef, JsonValue]:
        """The next recorded response for this call, with the reference it was captured as."""
        queue = self._queues.get((tool_name, args_hash(args)))
        if not queue:
            raise ReplayMissError(f"no recorded response left for {tool_name} {args}")
        ref = queue.popleft()
        return ref, self.store.read(ref.snapshot_id).payload

    def call(self, tool_name: str, args: dict[str, JsonValue]) -> JsonValue:
        return self.take(tool_name, args)[1]
