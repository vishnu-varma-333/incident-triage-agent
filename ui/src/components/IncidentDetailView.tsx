import { useState } from "react";
import type { Api } from "../api";
import { visible, when } from "../text";
import type { SnapshotRef } from "../types";
import { usePoll } from "../usePoll";
import { Hypotheses } from "./Hypotheses";
import { ProposalPanel } from "./ProposalPanel";
import { SnapshotViewer } from "./SnapshotViewer";
import { Badge, Failure, Panel } from "./ui";

export function IncidentDetailView({ api, incidentId }: { api: Api; incidentId: string }) {
  const { data, error } = usePoll(incidentId, () => api.getIncident(incidentId));
  const [snapshot, setSnapshot] = useState<SnapshotRef | null>(null);

  if (!data) return error ? <Failure message={error} /> : <p>Loading...</p>;
  const { incident, proposal } = data;
  const result = data.investigation?.result;
  return (
    <div className="space-y-4">
      <Failure message={error} />
      <Panel title="Incident">
        <p className="text-lg font-semibold">
          {visible(incident.service_name)} <Badge text={incident.status} />
        </p>
        <p className="font-mono text-xs text-slate-500">{incident.incident_id}</p>
        <p className="text-sm">
          {data.alert_count} alert(s). Opened {when(incident.created_at)}, updated{" "}
          {when(incident.updated_at)}.
        </p>
        {result && (
          <p className="text-sm">
            Verdict: {visible(result.reason)}. {result.usage.steps} model steps,{" "}
            {result.usage.tool_calls} tool calls, {result.usage.tokens} tokens, cost{" "}
            {result.cost_usd === null ? "unknown" : `$${result.cost_usd.toFixed(4)}`}.
          </p>
        )}
      </Panel>
      <Panel title="Timeline">
        <ol className="space-y-1 text-sm">
          {data.audit.map((entry, index) => {
            const { status, ...rest } = entry.detail;
            const state = status ?? entry.detail["approval_status"];
            return (
              <li key={index}>
                <span className="text-slate-500">{when(entry.recorded_at)}</span>{" "}
                {visible(entry.event_type)} <Badge text={visible(String(state ?? ""))} />
                {Object.keys(rest).length > 0 && (
                  <code className="block pl-4 text-xs break-all text-slate-600">
                    {visible(JSON.stringify(rest))}
                  </code>
                )}
              </li>
            );
          })}
        </ol>
      </Panel>
      {proposal && (
        <ProposalPanel
          key={proposal.proposal_id}
          api={api}
          incidentId={incidentId}
          incidentStatus={incident.status}
          proposal={proposal}
        />
      )}
      {result ? (
        <Hypotheses result={result} onOpen={setSnapshot} />
      ) : (
        <p className="text-sm">No investigation recorded yet.</p>
      )}
      {snapshot && (
        <SnapshotViewer
          key={snapshot.snapshot_id}
          api={api}
          incidentId={incidentId}
          snapshot={snapshot}
        />
      )}
    </div>
  );
}
