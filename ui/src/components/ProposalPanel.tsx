import { useEffect, useState } from "react";
import type { Api, Verdict } from "../api";
import { visible, when } from "../text";
import type { Proposal } from "../types";
import { Badge, Failure, Panel } from "./ui";

interface Props {
  api: Api;
  incidentId: string;
  incidentStatus: string;
  proposal: Proposal;
}

function useNow(): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

export function ProposalPanel({ api, incidentId, incidentStatus, proposal }: Props) {
  // What the person confirms is bound to the proposal they were looking at when they clicked.
  const [asked, setAsked] = useState<{ verdict: Verdict; proposalId: string } | null>(null);
  const [sent, setSent] = useState<string | null>(null);
  const [rationale, setRationale] = useState("");
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const now = useNow();

  const { draft, opa_decision: opa, proposal_id: id } = proposal;
  const left = Math.max(0, Math.floor((Date.parse(proposal.expires_at) - now) / 1000));
  const open =
    incidentStatus === "AWAITING_APPROVAL" &&
    proposal.approval_status === "PENDING" &&
    opa.allowed &&
    left > 0 &&
    sent !== id;

  async function confirm(verdict: Verdict) {
    setBusy(true);
    setError(undefined);
    try {
      await api.decide(incidentId, verdict, id, rationale);
      setSent(id);
      setAsked(null);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel title="Proposal">
      <p className="text-sm">
        <Badge text={opa.allowed ? "OPA: ALLOWED" : "OPA: BLOCKED"} />{" "}
        <Badge text={proposal.approval_status} />
      </p>
      {opa.violations.length > 0 && (
        <p className="text-sm text-rose-700">Violations: {visible(opa.violations.join(", "))}</p>
      )}
      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 text-sm">
        <dt className="text-slate-500">Action</dt>
        <dd>{visible(draft.action_type)}</dd>
        <dt className="text-slate-500">Target</dt>
        <dd>
          {visible(draft.target_service)} ({visible(draft.environment)})
        </dd>
        <dt className="text-slate-500">Plan and rollback</dt>
        <dd>{visible(draft.rollback_plan)}</dd>
        <dt className="text-slate-500">Change</dt>
        <dd className="font-mono text-xs break-all">
          {visible(JSON.stringify(draft.diff_payload))}
        </dd>
        {proposal.approver_id && (
          <>
            <dt className="text-slate-500">Decided by</dt>
            <dd>{visible(proposal.approver_id)}</dd>
          </>
        )}
        {proposal.rationale && (
          <>
            <dt className="text-slate-500">Rationale</dt>
            <dd>{visible(proposal.rationale)}</dd>
          </>
        )}
        <dt className="text-slate-500">Expires</dt>
        <dd>
          {when(proposal.expires_at)}
          {proposal.approval_status === "PENDING" &&
            opa.allowed &&
            ` (${Math.floor(left / 60)}m ${left % 60}s left)`}
        </dd>
      </dl>
      <p className="mt-2 text-xs text-slate-500">
        A decision is recorded only. Nothing in this system executes a remediation.
      </p>
      {sent === id && proposal.approval_status === "PENDING" && (
        <p role="status" className="text-sm">
          Decision submitted. Waiting for the workflow to record it.
        </p>
      )}
      {open && asked?.proposalId !== id && (
        <div className="mt-2 flex gap-2">
          <button
            type="button"
            onClick={() => setAsked({ verdict: "approve", proposalId: id })}
            className="rounded bg-emerald-700 px-3 py-1 text-sm text-white"
          >
            Approve
          </button>
          <button
            type="button"
            onClick={() => setAsked({ verdict: "reject", proposalId: id })}
            className="rounded bg-rose-700 px-3 py-1 text-sm text-white"
          >
            Reject
          </button>
        </div>
      )}
      {open && asked?.proposalId === id && (
        <div className="mt-2 rounded border border-amber-400 p-3 text-sm">
          <p>
            Confirm: <strong>{asked.verdict}</strong> {visible(draft.action_type)} on{" "}
            {visible(draft.target_service)}?
          </p>
          <label className="block">
            Rationale (optional)
            <textarea
              value={rationale}
              maxLength={2000}
              onChange={(e) => setRationale(e.target.value)}
              className="block w-full rounded border border-slate-300 p-1"
            />
          </label>
          <div className="mt-2 flex gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => void confirm(asked.verdict)}
              className="rounded bg-slate-900 px-3 py-1 text-white disabled:opacity-50"
            >
              Confirm {asked.verdict}
            </button>
            <button type="button" onClick={() => setAsked(null)} className="px-3 py-1">
              Cancel
            </button>
          </div>
        </div>
      )}
      <Failure message={error} />
    </Panel>
  );
}
