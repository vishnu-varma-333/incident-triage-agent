// Mirrors the Pydantic models the API returns. Every string may carry attacker-written text.

export interface Incident {
  incident_id: string;
  fingerprint: string;
  service_name: string;
  status: string;
  temporal_workflow_id: string;
  created_at: string;
  updated_at: string;
}

export interface IncidentSummary {
  incident: Incident;
  alert_count: number;
}

export interface SnapshotRef {
  snapshot_id: string;
  tool_name: string;
  args_hash: string;
  uri: string;
}

export interface Hypothesis {
  label: string;
  claim: string;
  status: "PROPOSED" | "SUPPORTED" | "REFUTED" | "INCONCLUSIVE";
  supporting: string[];
  refuting: string[];
  confidence: number;
}

export interface Fact {
  statement: string;
  evidence: string[];
}

export interface Conclusion {
  outcome: string;
  root_cause_service: string | null;
  summary: string;
  observed_facts: Fact[];
  ruled_out: Fact[];
  gaps: string[];
  confidence: number;
}

export interface InvestigationResult {
  status: string;
  reason: string;
  hypotheses: Hypothesis[];
  conclusion: Conclusion | null;
  verification: {
    violations: { kind: string; detail: string }[];
    references_checked: number;
  } | null;
  usage: { steps: number; tool_calls: number; tokens: number };
  cost_usd: number | null;
  tool_errors: string[];
  manifest: SnapshotRef[];
}

export interface Proposal {
  proposal_id: string;
  draft: {
    action_type: string;
    target_service: string;
    environment: string;
    rollback_plan: string;
    diff_payload: Record<string, unknown>;
  };
  opa_decision: { allowed: boolean; violations: string[] };
  approval_status: string;
  approver_id: string | null;
  rationale: string;
  expires_at: string;
}

export interface AuditEntry {
  event_type: string;
  detail: Record<string, unknown>;
  recorded_at: string;
}

export interface IncidentDetail {
  incident: Incident;
  alert_count: number;
  investigation: { result: InvestigationResult } | null;
  proposal: Proposal | null;
  audit: AuditEntry[];
}

export interface SnapshotView {
  snapshot_id: string;
  tool_name: string;
  sha256: string;
  content: string;
}
