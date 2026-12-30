import { useState } from "react";
import type { Api } from "../api";
import { sha256Hex, visible } from "../text";
import type { SnapshotRef } from "../types";
import { usePoll } from "../usePoll";
import { Badge, Failure, Panel } from "./ui";

function pretty(content: string): string {
  try {
    return JSON.stringify(JSON.parse(content), null, 2);
  } catch {
    return content;
  }
}

interface Props {
  api: Api;
  incidentId: string;
  snapshot: SnapshotRef;
}

export function SnapshotViewer({ api, incidentId, snapshot }: Props) {
  const [raw, setRaw] = useState(false);
  const id = snapshot.snapshot_id;
  const { data, error } = usePoll(
    `${incidentId}/${id}`,
    async () => {
      const view = await api.getSnapshot(incidentId, id);
      return { view, computed: await sha256Hex(view.content) };
    },
    null,
  );
  // Compared with the ID on the incident's manifest, not with what this reply claims.
  const check = !data
    ? null
    : data.computed === null
      ? "not checked by this browser"
      : data.computed === id
        ? "matches (hashed in this browser)"
        : "MISMATCH: do not trust this content";
  return (
    <Panel title="Snapshot">
      <p className="text-sm">{visible(snapshot.tool_name)}</p>
      <p className="font-mono text-xs break-all">SHA-256 {id}</p>
      <Failure message={error} />
      {data && check && (
        <>
          <Badge text={check} />
          <label className="ml-3 text-sm">
            <input type="checkbox" checked={raw} onChange={(e) => setRaw(e.target.checked)} /> exact
            stored bytes
          </label>
          <p className="text-xs text-slate-500">
            Untrusted tool output, shown as plain text. Invisible characters appear as escapes.
          </p>
          <pre className="mt-1 max-h-96 overflow-auto rounded bg-slate-900 p-3 text-xs break-all whitespace-pre-wrap text-slate-100">
            {visible(raw ? data.view.content : pretty(data.view.content))}
          </pre>
        </>
      )}
    </Panel>
  );
}
