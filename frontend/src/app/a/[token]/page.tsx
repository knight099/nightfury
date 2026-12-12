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
        <p className="text-[15px] text-[#F5F5F5]">This link has expired or is invalid.</p>
        <p className="text-[13px] text-[#9A9A9A] mt-2">Open the Nightwatch dashboard to respond.</p>
      </Shell>
    );
  }
  if (!view) {
    return (
      <Shell>
        <p className="text-[13px] text-[#9A9A9A]">Loading…</p>
      </Shell>
    );
  }

  const closed = view.status === "dismissed" || view.status === "resolved";

  return (
    <Shell>
      <div className="flex items-center gap-2 mb-1">
        <span className="text-[11px] font-bold uppercase tracking-wide text-[#FF6B6B]">{view.severity}</span>
        <span className="text-[12px] text-[#9A9A9A]">{new Date(view.timestamp).toLocaleString()}</span>
      </div>
      <h1 className="text-[22px] font-bold capitalize">{view.event_type.replace(/_/g, " ")}</h1>
      {view.camera_name && <p className="text-[13px] text-[#9A9A9A]">{view.camera_name}</p>}

      {view.snapshot_url && (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={view.snapshot_url} alt="" className="w-full rounded-[10px] mt-4 border border-[#222]" />
      )}
      {view.description && <p className="text-[14px] mt-3 leading-relaxed">{view.description}</p>}

      <p className="text-[12px] text-[#9A9A9A] mt-4">
        Status: <span className="capitalize text-[#F5F5F5]">{view.status}</span>
      </p>

      <div className="grid gap-2 mt-4">
        <button
          onClick={() => run("acknowledge", undefined, "Acknowledged")}
          disabled={!!busy || view.status !== "new"}
          className="h-12 rounded-[10px] bg-[#1E90FF] text-white font-semibold disabled:opacity-40"
        >
          {view.status === "new" ? "Acknowledge" : "Acknowledged"}
        </button>
        <button
          onClick={() => run("false_alarm", undefined, "Marked as false alarm")}
          disabled={!!busy || closed}
          className="h-12 rounded-[10px] bg-[#1A1A1A] border border-[#333] text-[#F5F5F5] font-semibold disabled:opacity-40"
        >
          False alarm
        </button>
        {view.sirens.map((name) => (
          <button
            key={name}
            onClick={() => run("siren", name, `Siren "${name}" triggered`)}
            disabled={!!busy}
            className="h-12 rounded-[10px] bg-[#3A1212] border border-[#FF6B6B55] text-[#FF6B6B] font-semibold disabled:opacity-40"
          >
            Sound siren: {name}
          </button>
        ))}
      </div>

      {done && <p className="text-[13px] text-[#4ADE80] mt-3">{done}</p>}
      {error && <p className="text-[13px] text-[#FF6B6B] mt-3">{error}</p>}
    </Shell>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <main className="min-h-dvh bg-[#0D0D0D] text-[#F5F5F5] px-4 py-8 flex justify-center">
      <div className="w-full max-w-md">
        <p className="text-[12px] font-semibold tracking-widest text-[#1E90FF] mb-4">NIGHTWATCH</p>
        {children}
      </div>
    </main>
  );
}
