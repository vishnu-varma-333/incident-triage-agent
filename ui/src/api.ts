import type { IncidentDetail, IncidentSummary, SnapshotView } from "./types";

export type Verdict = "approve" | "reject";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export interface Api {
  listIncidents(): Promise<IncidentSummary[]>;
  getIncident(id: string): Promise<IncidentDetail>;
  getSnapshot(incidentId: string, snapshotId: string): Promise<SnapshotView>;
  decide(id: string, verdict: Verdict, proposalId: string, rationale: string): Promise<void>;
}

/** The token lives in this closure only: never in storage, cookies or a URL. */
export function createApi(token: string, onUnauthorized: () => void): Api {
  async function request<T>(path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    const init: RequestInit = { headers, cache: "no-store", credentials: "omit" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.method = "POST";
      init.body = JSON.stringify(body);
    }
    const response = await fetch(`/api${path}`, init);
    if (!response.ok) {
      if (response.status === 401) onUnauthorized();
      const reply = (await response.json().catch(() => null)) as { detail?: unknown } | null;
      const detail = typeof reply?.detail === "string" ? reply.detail : "request failed";
      throw new ApiError(response.status, `${response.status}: ${detail}`);
    }
    return (await response.json()) as T;
  }

  const at = (id: string) => `/incidents/${encodeURIComponent(id)}`;
  return {
    listIncidents: () => request("/incidents"),
    getIncident: (id) => request(at(id)),
    getSnapshot: (id, snapshot) => request(`${at(id)}/snapshots/${encodeURIComponent(snapshot)}`),
    decide: async (id, verdict, proposalId, rationale) => {
      await request(`${at(id)}/${verdict}`, { proposal_id: proposalId, rationale });
    },
  };
}
