import type { Api } from "../api";
import { visible, when } from "../text";
import { usePoll } from "../usePoll";
import { Badge, Failure, Panel } from "./ui";

interface Props {
  api: Api;
  selected: string | null;
  onSelect: (id: string) => void;
}

export function IncidentList({ api, selected, onSelect }: Props) {
  const { data, error } = usePoll("incidents", () => api.listIncidents());
  return (
    <Panel title="Incidents">
      <Failure message={error} />
      {data?.length === 0 && <p className="text-sm">No incidents yet.</p>}
      <ul className="space-y-1">
        {data?.map(({ incident, alert_count }) => (
          <li key={incident.incident_id}>
            <button
              type="button"
              aria-current={incident.incident_id === selected}
              onClick={() => onSelect(incident.incident_id)}
              className="w-full rounded border border-slate-200 p-2 text-left hover:bg-slate-50 aria-[current=true]:border-slate-800"
            >
              <span className="block font-medium">{visible(incident.service_name)}</span>
              <Badge text={incident.status} />
              <span className="block text-xs text-slate-500">
                {alert_count} alert(s), {when(incident.created_at)}
              </span>
            </button>
          </li>
        ))}
      </ul>
    </Panel>
  );
}
