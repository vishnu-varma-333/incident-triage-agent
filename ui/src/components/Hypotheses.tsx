import { visible } from "../text";
import type { Fact, InvestigationResult, SnapshotRef } from "../types";
import { Badge, Panel } from "./ui";

interface RefsProps {
  aliases: string[];
  manifest: SnapshotRef[];
  onOpen: (ref: SnapshotRef) => void;
}

/** Alias E<n> is the n-th manifest entry, the same rule the ledger uses. */
function Refs({ aliases, manifest, onOpen }: RefsProps) {
  if (aliases.length === 0) return <span className="text-slate-400">none</span>;
  return (
    <>
      {aliases.map((alias, index) => {
        const match = /^E([1-9]\d{0,5})$/.exec(alias);
        const ref = match ? manifest[Number(match[1]) - 1] : undefined;
        return ref ? (
          <button
            key={index}
            type="button"
            title={ref.tool_name}
            onClick={() => onOpen(ref)}
            className="mr-1 rounded border border-slate-300 px-1 font-mono text-xs hover:bg-slate-100"
          >
            {alias}
          </button>
        ) : (
          <span key={index} className="mr-1 text-xs text-rose-700">
            {visible(alias)} (not recorded)
          </span>
        );
      })}
    </>
  );
}

interface Props {
  result: InvestigationResult;
  onOpen: (ref: SnapshotRef) => void;
}

export function Hypotheses({ result, onOpen }: Props) {
  const { manifest, conclusion, verification } = result;
  const facts = (title: string, entries: Fact[]) =>
    entries.length > 0 && (
      <div className="mt-2">
        <h3 className="text-sm font-medium">{title}</h3>
        <ul className="list-disc pl-5 text-sm">
          {entries.map((fact, index) => (
            <li key={index}>
              {visible(fact.statement)}{" "}
              <Refs aliases={fact.evidence} manifest={manifest} onOpen={onOpen} />
            </li>
          ))}
        </ul>
      </div>
    );
  return (
    <>
      <Panel title="Hypotheses">
        {result.hypotheses.length === 0 && <p className="text-sm">None survived verification.</p>}
        <ul className="space-y-2">
          {result.hypotheses.map((h, index) => (
            <li key={index} className="rounded border border-slate-200 p-2 text-sm">
              <Badge text={h.status} /> <strong>{visible(h.label)}</strong>{" "}
              <span className="text-slate-500">confidence {h.confidence.toFixed(2)}</span>
              <p>{visible(h.claim)}</p>
              <p>
                Supporting: <Refs aliases={h.supporting} manifest={manifest} onOpen={onOpen} />
              </p>
              <p>
                Refuting: <Refs aliases={h.refuting} manifest={manifest} onOpen={onOpen} />
              </p>
            </li>
          ))}
        </ul>
      </Panel>
      <Panel title="Conclusion and verification">
        {conclusion ? (
          <>
            <p className="text-sm">{visible(conclusion.summary)}</p>
            {facts("Observed facts", conclusion.observed_facts)}
            {facts("Ruled out", conclusion.ruled_out)}
            {conclusion.gaps.length > 0 && (
              <p className="mt-2 text-sm">Gaps: {visible(conclusion.gaps.join("; "))}</p>
            )}
          </>
        ) : (
          <p className="text-sm">No verified conclusion is shown.</p>
        )}
        {verification && (
          <div className="mt-2 text-sm">
            <p>
              {verification.references_checked} references checked,{" "}
              {verification.violations.length} blocked.
            </p>
            <ul className="text-rose-700">
              {verification.violations.map((v, index) => (
                <li key={index}>
                  Blocked ({visible(v.kind)}): {visible(v.detail)}
                </li>
              ))}
            </ul>
          </div>
        )}
      </Panel>
      <Panel title="Recorded evidence">
        <ul className="space-y-1 text-sm">
          {manifest.map((ref, index) => (
            <li key={ref.snapshot_id}>
              <button type="button" onClick={() => onOpen(ref)} className="text-left underline">
                E{index + 1} {visible(ref.tool_name)}{" "}
                <span className="font-mono text-xs">{ref.snapshot_id.slice(0, 12)}</span>
              </button>
            </li>
          ))}
        </ul>
      </Panel>
    </>
  );
}
