"use client";

import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { Btn, Pill } from "@/components/v2/ui";
import type { AssistantProposal } from "@/types";

const KIND_LABEL: Record<AssistantProposal["kind"], string> = {
  alert_rule: "Alert task",
  camera_connection: "Camera map link",
  camera_map: "Camera map",
  webhook_connection: "Custom connection",
  rule_change: "Alert task change",
  node_claim: "Add edge boxes",
  node_site: "Place edge box",
  node_scan: "Network scan",
  node_pin: "Camera placement",
  setup_run: "Agentic setup",
  agent_spec: "Agent",
};

const RISK_TONE = { low: "neutral", medium: "amber", high: "red" } as const;

const INVALIDATE = [
  "alert-rules",
  "camera-connections",
  "fleet",
  "agents",
  "setup-runs",
  "cameras",
  "assistant-proposals",
];

function payloadDetails(payload: Record<string, unknown>): [string, string][] {
  return Object.entries(payload)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : String(v)]);
}

/**
 * Renders one proposal from the assistant (a proposed alert rule or camera
 * connection). `proposal.summary` is the server-templated sentence and is
 * rendered verbatim as the headline — never re-derive card text from
 * `payload` on the client, that reintroduces the exact divergence (card says
 * one thing, system does another) the server-side template exists to
 * prevent. Payload fields are shown only as supplementary detail below it.
 */
export function ProposalCard({
  proposal,
  onApplied,
}: {
  proposal: AssistantProposal;
  onApplied?: () => void;
}) {
  const qc = useQueryClient();
  const [armed, setArmed] = useState(false);
  const [done, setDone] = useState<"applied" | "rejected" | null>(null);
  const risk = proposal.risk ?? "low";

  const applyMutation = useMutation({
    mutationFn: () => api.applyProposal(proposal.id),
    onSuccess: () => {
      INVALIDATE.forEach((key) => qc.invalidateQueries({ queryKey: [key] }));
      setDone("applied");
      onApplied?.();
    },
  });

  const rejectMutation = useMutation({
    mutationFn: () => api.rejectProposal(proposal.id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["assistant-proposals"] });
      setDone("rejected");
      onApplied?.();
    },
  });

  const confirm = () => {
    if (risk === "high" && !armed) {
      setArmed(true);
      return;
    }
    applyMutation.mutate();
  };

  const isPending = applyMutation.isPending || rejectMutation.isPending;
  const details = payloadDetails(proposal.payload);
  const status = done ?? proposal.status;
  const isReadOnly = status !== "pending";

  return (
    <div
      className="rounded-[14px] border bg-[var(--tk-58)] p-4"
      style={{
        borderColor: isReadOnly
          ? "var(--tk-61)"
          : risk === "high"
            ? "var(--tk-30)"
            : "var(--tk-gold-fill)",
      }}
    >
      <div className="flex items-start justify-between gap-3 mb-2">
        <div className="text-[11px] uppercase tracking-[0.04em] text-[var(--tk-22)]">
          {KIND_LABEL[proposal.kind] ?? proposal.kind}
        </div>
        {isReadOnly ? (
          <Pill tone={status === "applied" ? "green" : status === "rejected" ? "red" : "amber"}>
            {status}
          </Pill>
        ) : (
          <Pill tone={RISK_TONE[risk]}>{risk} risk</Pill>
        )}
      </div>

      <div className="text-[14px] text-[var(--tk-42)] leading-relaxed mb-3">
        {proposal.summary}
      </div>

      {details.length > 0 && (
        <div className="text-[12.5px] text-[var(--tk-22)] space-y-1 mb-4">
          {details.map(([key, value]) => (
            <div key={key} className="flex gap-2">
              <span className="text-[var(--tk-28)]">{key}:</span>
              <span className="truncate">{value}</span>
            </div>
          ))}
        </div>
      )}

      {(applyMutation.isError || rejectMutation.isError) && (
        <div className="text-[12.5px] text-[var(--tk-30)] mb-3">
          {(applyMutation.error ?? rejectMutation.error) instanceof Error
            ? (applyMutation.error ?? rejectMutation.error)!.message
            : "Something went wrong."}
        </div>
      )}

      {armed && !isReadOnly && (
        <div className="text-[12.5px] text-[var(--tk-30)] mb-3">
          This takes effect for real as soon as you confirm. Read the card once more.
        </div>
      )}

      {!isReadOnly && (
        <div className="flex gap-2">
          <Btn variant="primary" disabled={isPending} onClick={confirm}>
            {applyMutation.isPending
              ? "Applying…"
              : armed
                ? "Yes, do it"
                : "Apply"}
          </Btn>
          <Btn
            variant="ghost"
            disabled={isPending}
            onClick={() => rejectMutation.mutate()}
          >
            {rejectMutation.isPending ? "Dismissing…" : "Dismiss"}
          </Btn>
        </div>
      )}
    </div>
  );
}
