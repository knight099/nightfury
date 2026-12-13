"use client";

import { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { api, type QuickActionView } from "@/lib/api";

type Action = "acknowledge" | "false_alarm" | "siren";

/**
 * One-tap response page opened from a WhatsApp/SMS/email alert. No login:
 * the signed link is the credential. Opening it changes nothing (chat apps
 * prefetch links); only pressing a button does.
 */
export default function QuickActionPage() {
  const params = useParams<{ token: string }>();
  const token = params?.token ?? "";
  const [view, setView] = useState<QuickActionView | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [done, setDone] = useState("");

  useEffect(() => {
    if (!token) return;
    api
      .getQuickAction(token)
      .then(setView)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : "Link expired or invalid"));
  }, [token]);

  const run = async (action: Action, output?: string, label?: string) => {
    setBusy(action + (output ?? ""));
    setError("");
    try {
      setView(await api.doQuickAction(token, action, output));
      setDone(label ?? "Done");
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Something went wrong");
    } finally {
      setBusy(null);
    }
  };

  if (error && !view) {
    return (
      <Shell>
        <p className="text-[15px] text-[var(--tk-1)]">This link has expired or is invalid.</p>
        <p className="text-[13px] text-[var(--tk-2)] mt-2">Open the Nightwatch dashboard to respond.</p>
      </Shell>
    );
  }
  if (!view) {
    return (
      <Shell>
        <p className="text-[13px] text-[var(--tk-2)]">Loading…</p>
      </Shell>
    );
  }

  const closed = view.status === "dismissed" || view.status === "resolved";

  return (
    <Shell>
      <div className="flex items-center gap-2 mb-1">
        <span className="text-[11px] font-bold uppercase tracking-wide text-[var(--tk-3)]">{view.severity}</span>
        <span className="text-[12px] text-[var(--tk-2)]">{new Date(view.timestamp).toLocaleString()}</span>
      </div>
      <h1 className="text-[22px] font-bold capitalize">{view.event_type.replace(/_/g, " ")}</h1>
      {view.camera_name && <p className="text-[13px] text-[var(--tk-2)]">{view.camera_name}</p>}

      {view.snapshot_url && (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={view.snapshot_url} alt="" className="w-full rounded-[10px] mt-4 border border-[var(--tk-4)]" />
      )}
      {view.description && <p className="text-[14px] mt-3 leading-relaxed">{view.description}</p>}

      <p className="text-[12px] text-[var(--tk-2)] mt-4">
        Status: <span className="capitalize text-[var(--tk-1)]">{view.status}</span>
      </p>

      <div className="grid gap-2 mt-4">
        <button
          onClick={() => run("acknowledge", undefined, "Acknowledged")}
          disabled={!!busy || view.status !== "new"}
          className="h-12 rounded-[10px] bg-[var(--tk-5)] text-white font-semibold disabled:opacity-40"
        >
          {view.status === "new" ? "Acknowledge" : "Acknowledged"}
        </button>
        <button
          onClick={() => run("false_alarm", undefined, "Marked as false alarm")}
          disabled={!!busy || closed}
          className="h-12 rounded-[10px] bg-[var(--tk-6)] border border-[var(--tk-7)] text-[var(--tk-1)] font-semibold disabled:opacity-40"
        >
          False alarm
        </button>
        {view.sirens.map((name) => (
          <button
            key={name}
            onClick={() => run("siren", name, `Siren "${name}" triggered`)}
            disabled={!!busy}
            className="h-12 rounded-[10px] bg-[var(--tk-8)] border border-[var(--tk-9)] text-[var(--tk-3)] font-semibold disabled:opacity-40"
          >
            Sound siren: {name}
          </button>
        ))}
      </div>

      {done && <p className="text-[13px] text-[var(--tk-10)] mt-3">{done}</p>}
      {error && <p className="text-[13px] text-[var(--tk-3)] mt-3">{error}</p>}
    </Shell>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <main className="min-h-dvh bg-[var(--tk-11)] text-[var(--tk-1)] px-4 py-8 flex justify-center">
      <div className="w-full max-w-md">
        <p className="text-[12px] font-semibold tracking-widest text-[var(--tk-5)] mb-4">NIGHTWATCH</p>
        {children}
      </div>
    </main>
  );
}
