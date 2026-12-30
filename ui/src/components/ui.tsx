import type { ReactNode } from "react";

export function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="rounded border border-slate-200 bg-white p-4">
      <h2 className="mb-2 text-sm font-semibold tracking-wide text-slate-500 uppercase">{title}</h2>
      {children}
    </section>
  );
}

export function Badge({ text }: { text: string }) {
  const tone = /APPROVED|ALLOWED|SUPPORTED|^matches/.test(text)
    ? "bg-emerald-100 text-emerald-900"
    : /BLOCKED|REJECTED|REFUTED|MISMATCH/.test(text)
      ? "bg-rose-100 text-rose-900"
      : /AWAITING|NEEDS|PENDING/.test(text)
        ? "bg-amber-100 text-amber-900"
        : "bg-slate-100 text-slate-800";
  return <span className={`rounded px-2 py-0.5 text-xs font-medium ${tone}`}>{text}</span>;
}

export function Failure({ message }: { message: string | undefined }) {
  return message ? (
    <p role="alert" className="text-sm text-rose-700">
      {message}
    </p>
  ) : null;
}
