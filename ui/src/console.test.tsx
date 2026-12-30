import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createApi, type Api } from "./api";
import { App } from "./App";
import { IncidentList } from "./components/IncidentList";
import { Hypotheses } from "./components/Hypotheses";
import { ProposalPanel } from "./components/ProposalPanel";
import { SnapshotViewer } from "./components/SnapshotViewer";
import { sha256Hex, visible } from "./text";
import type { InvestigationResult, Proposal, SnapshotRef } from "./types";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const HOSTILE = '<img src=x onerror="alert(1)"> <a href="https://evil.example">click</a>';
const ref: SnapshotRef = {
  snapshot_id: "a".repeat(64),
  tool_name: "telemetry.query_logs",
  args_hash: "b".repeat(64),
  uri: "s3://x",
};

function fakeApi(changes: Partial<Api> = {}): Api {
  return {
    listIncidents: vi.fn(async () => []),
    getIncident: vi.fn(),
    getSnapshot: vi.fn(),
    decide: vi.fn(async () => {}),
    ...changes,
  };
}

function proposal(changes: Partial<Proposal> = {}): Proposal {
  return {
    proposal_id: "p-1",
    draft: {
      action_type: "disable_feature_flag",
      target_service: "checkout-api",
      environment: "prod",
      rollback_plan: "restore the percentage",
      diff_payload: { flag: "fast_checkout_v2" },
    },
    opa_decision: { allowed: true, violations: [] },
    approval_status: "PENDING",
    approver_id: null,
    rationale: "",
    expires_at: new Date(Date.now() + 600_000).toISOString(),
    ...changes,
  };
}

function panel(api: Api, shown: Proposal, status = "AWAITING_APPROVAL") {
  return <ProposalPanel api={api} incidentId="i-1" incidentStatus={status} proposal={shown} />;
}

const button = (name: string) => screen.queryByRole("button", { name });

describe("approval", () => {
  it.each(["approve", "reject"] as const)("needs a confirmation to %s", async (verdict) => {
    const api = fakeApi();
    render(panel(api, proposal()));
    fireEvent.click(button(verdict === "approve" ? "Approve" : "Reject")!);
    expect(api.decide).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Rationale (optional)"), { target: { value: "ok" } });
    await act(async () => fireEvent.click(button(`Confirm ${verdict}`)!));
    expect(api.decide).toHaveBeenCalledExactlyOnceWith("i-1", verdict, "p-1", "ok");
    expect(screen.getByRole("status").textContent).toContain("submitted");
    expect(button("Approve")).toBeNull();
  });

  it("can be cancelled", () => {
    const api = fakeApi();
    render(panel(api, proposal()));
    fireEvent.click(button("Approve")!);
    fireEvent.click(button("Cancel")!);
    expect(button("Confirm approve")).toBeNull();
    expect(api.decide).not.toHaveBeenCalled();
  });

  it("drops a pending confirmation when the proposal changes", () => {
    const api = fakeApi();
    const view = render(panel(api, proposal()));
    fireEvent.click(button("Approve")!);
    view.rerender(panel(api, proposal({ proposal_id: "p-2" })));
    expect(button("Confirm approve")).toBeNull();
  });

  it.each([
    ["blocked by policy", proposal({ opa_decision: { allowed: false, violations: ["x"] } })],
    ["already decided", proposal({ approval_status: "APPROVED" })],
    ["expired", proposal({ expires_at: "2000-01-01T00:00:00Z" })],
  ])("offers nothing when %s", (_, shown) => {
    render(panel(fakeApi(), shown));
    expect(button("Approve")).toBeNull();
    expect(button("Reject")).toBeNull();
  });

  it("offers nothing unless the incident awaits approval", () => {
    render(panel(fakeApi(), proposal(), "POLICY_BLOCKED"));
    expect(button("Approve")).toBeNull();
  });

  it("shows why a decision failed", async () => {
    const decide = vi.fn(async () => {
      throw new Error("409: proposal has expired");
    });
    render(panel(fakeApi({ decide }), proposal()));
    fireEvent.click(button("Approve")!);
    await act(async () => fireEvent.click(button("Confirm approve")!));
    expect(screen.getByRole("alert").textContent).toContain("expired");
  });
});

describe("untrusted content", () => {
  async function view(content: string, id: string) {
    const getSnapshot = vi.fn(async () => ({
      snapshot_id: id,
      tool_name: ref.tool_name,
      sha256: id,
      content,
    }));
    const rendered = render(
      <SnapshotViewer
        api={fakeApi({ getSnapshot })}
        incidentId="i-1"
        snapshot={{ ...ref, snapshot_id: id }}
      />,
    );
    await screen.findByRole("checkbox");
    return rendered.container;
  }

  it("shows snapshot markup as text and checks the hash itself", async () => {
    const content = JSON.stringify({ body: HOSTILE });
    const container = await view(content, (await sha256Hex(content))!);
    expect(container.querySelector("pre")!.textContent).toContain("<img src=x");
    expect(container.querySelector("img, a, script, iframe")).toBeNull();
    expect(screen.getByText(/^matches/)).toBeTruthy();
    fireEvent.click(screen.getByRole("checkbox"));
    expect(container.querySelector("pre")!.textContent).toBe(content);
  });

  it("flags content that does not hash to the recorded ID", async () => {
    // The reply's own sha256 field agrees with its ID; the bytes do not.
    await view('{"tampered":true}', ref.snapshot_id);
    expect(screen.getByText(/MISMATCH/)).toBeTruthy();
  });

  it("renders model text as text and resolves evidence aliases", () => {
    const result: InvestigationResult = {
      status: "POLICY_CHECK",
      reason: "r",
      hypotheses: [
        {
          label: HOSTILE,
          claim: HOSTILE,
          status: "SUPPORTED",
          supporting: ["E1"],
          refuting: ["E7"],
          confidence: 0.5,
        },
      ],
      conclusion: null,
      verification: { references_checked: 1, violations: [{ kind: "k", detail: HOSTILE }] },
      usage: { steps: 1, tool_calls: 1, tokens: 0 },
      cost_usd: 0,
      tool_errors: [],
      manifest: [ref],
    };
    const onOpen = vi.fn();
    const { container } = render(<Hypotheses result={result} onOpen={onOpen} />);
    expect(container.querySelector("img, a, script")).toBeNull();
    expect(container.textContent).toContain("E7 (not recorded)");
    fireEvent.click(button("E1")!);
    expect(onOpen).toHaveBeenCalledWith(ref);
  });

  it("escapes invisible and direction-changing characters", () => {
    expect(visible("a\u202Eb\u200Bc\u0000\n")).toBe("a\\u{202e}b\\u{200b}c\\u{0000}\n");
  });
});

describe("token", () => {
  it("is sent as a header, kept out of storage and URLs, and dropped on 401", async () => {
    const calls: [string, RequestInit][] = [];
    let status = 200;
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      calls.push([url, init]);
      return new Response(status === 200 ? "[]" : '{"detail":"no"}', { status });
    });
    const stored = vi.spyOn(Storage.prototype, "setItem");
    render(<App />);
    fireEvent.change(screen.getByLabelText("Approver token"), { target: { value: "s3cret" } });
    await act(async () => fireEvent.click(button("Continue")!));
    expect(button("Forget token")).toBeTruthy();
    for (const [url, init] of calls) {
      expect(url).toBe("/api/incidents");
      expect(init.headers).toMatchObject({ Authorization: "Bearer s3cret" });
    }
    expect(stored).not.toHaveBeenCalled();
    expect(document.cookie).toBe("");

    cleanup();
    status = 401;
    const rejected = vi.fn();
    await expect(createApi("bad", rejected).listIncidents()).rejects.toThrow("401: no");
    expect(rejected).toHaveBeenCalledOnce();
  });

  it("polls the incident list", async () => {
    vi.useFakeTimers();
    const api = fakeApi();
    render(<IncidentList api={api} selected={null} onSelect={() => {}} />);
    await act(async () => vi.advanceTimersByTimeAsync(7000));
    expect(api.listIncidents).toHaveBeenCalledTimes(3);
  });
});
