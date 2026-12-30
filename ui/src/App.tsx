import { useState, type FormEvent } from "react";
import { createApi, type Api } from "./api";
import { IncidentDetailView } from "./components/IncidentDetailView";
import { IncidentList } from "./components/IncidentList";
import { Failure } from "./components/ui";

export function App() {
  // Held in component state only, so a reload forgets it.
  const [api, setApi] = useState<Api | null>(null);
  const [error, setError] = useState<string>();
  const [selected, setSelected] = useState<string | null>(null);

  function signOut(message?: string) {
    setApi(null);
    setSelected(null);
    setError(message);
  }

  async function signIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = String(new FormData(event.currentTarget).get("token") ?? "").trim();
    if (!token) return;
    const client = createApi(token, () => signOut("Token rejected."));
    try {
      await client.listIncidents();
      setError(undefined);
      setApi(client);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "request failed");
    }
  }

  if (!api) {
    return (
      <main className="mx-auto mt-24 max-w-sm p-4">
        <h1 className="mb-3 text-xl font-semibold">Incident triage console</h1>
        <form onSubmit={(event) => void signIn(event)} className="space-y-2">
          <label className="block text-sm">
            Approver token
            <input
              name="token"
              type="password"
              autoComplete="off"
              className="block w-full rounded border border-slate-300 p-2"
            />
          </label>
          <button type="submit" className="rounded bg-slate-900 px-3 py-1 text-white">
            Continue
          </button>
        </form>
        <p className="mt-2 text-xs text-slate-500">Kept in memory only. Reloading forgets it.</p>
        <Failure message={error} />
      </main>
    );
  }
  return (
    <main className="mx-auto max-w-6xl p-4">
      <header className="mb-4 flex items-center justify-between">
        <h1 className="text-xl font-semibold">Incident triage console</h1>
        <button type="button" onClick={() => signOut()} className="text-sm underline">
          Forget token
        </button>
      </header>
      <div className="grid gap-4 md:grid-cols-[18rem_minmax(0,1fr)]">
        <IncidentList api={api} selected={selected} onSelect={setSelected} />
        {selected ? (
          <IncidentDetailView key={selected} api={api} incidentId={selected} />
        ) : (
          <p className="text-sm text-slate-500">Choose an incident.</p>
        )}
      </div>
    </main>
  );
}
