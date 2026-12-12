"use client";

import { use, useState } from "react";
import Link from "next/link";
import { useQuery, useQueryClient, useMutation } from "@tanstack/react-query";
import { ArrowLeft, Camera as CameraIcon, ListChecks, Scan, Send, Sparkles } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import type { Camera } from "@/types";
import { ActivityRow } from "@/components/v2/ActivityRow";
import { SequenceEditor } from "@/components/cameras/SequenceEditor";
import { ZonesEditor } from "@/components/cameras/ZonesEditor";

export default function AgentPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  return <AgentWorkspace key={id} id={id} />;
}

function AgentWorkspace({ id }: { id: string }) {
  const role = useAuthStore((s) => s.user?.role);
  const manage = role && ["super_admin", "owner", "admin"].includes(role);
  const agents = useQuery({
    queryKey: ["agents"],
    queryFn: () => api.listAgents(),
    refetchInterval: 15000,
  });
  const agent = agents.data?.agents.find((a) => a.id === id);
  const cameras = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    enabled: !!agent,
    refetchInterval: 30000,
  });
  const assigned = cameras.data?.filter((c) => c.agent_id === id) ?? [];
  const [tab, setTab] = useState("Events");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState("");
  const current = assigned.find((c) => c.id === selected) ?? assigned[0];
  const events = useQuery({
    queryKey: ["events", "agent", id, page],
    queryFn: () => api.getEvents({ agent_id: id, page, per_page: 10 }),
    enabled: !!agent && tab === "Events",
    refetchInterval: page === 1 ? 15000 : false,
  });
  return (
    <div className="nw-page">
      <Link href="/app/agents" className="nw-text mb-6">
        <ArrowLeft size={16} />
        All agents
      </Link>
      {agents.isLoading ? (
        "Loading agent…"
      ) : agents.isError ? (
        <button className="nw-btn" onClick={() => agents.refetch()}>
          Retry loading agent
        </button>
      ) : !agent ? (
        "Agent unavailable or outside your workspace."
      ) : (
        <>
          <header className="nw-head">
            <div className="min-w-0 break-all">
              <div className="nw-kicker">Edge agent · {agent.status}</div>
              <h1>{agent.machine_id}</h1>
              <small>
                {cameras.data && `${assigned.length} assigned cameras · `}
                {agent.last_seen_at
                  ? "Last seen " + new Date(agent.last_seen_at).toLocaleString()
                  : "No check-in yet"}
              </small>
            </div>
            <div className="nw-chips">
              {["Events", "Workflow"].map((name) => (
                <button key={name} aria-pressed={name === tab} onClick={() => setTab(name)}>
                  {name}
                </button>
              ))}
            </div>
          </header>
          <div className="grid lg:grid-cols-[minmax(0,1.5fr)_minmax(290px,1fr)] gap-6 items-start">
            <section className="min-w-0">
              {tab === "Events" ? (
                <>
                  <div className="nw-sub">
                    <h2>
                      Event history <span>{events.data?.total}</span>
                    </h2>
                  </div>
                  <div className="nw-panel overflow-hidden">
                    {events.isError ? (
                      <button className="nw-btn m-4" onClick={() => events.refetch()}>
                        Retry events
                      </button>
                    ) : events.isLoading ? (
                      <p className="p-5">Loading events…</p>
                    ) : !events.data?.events.length ? (
                      <p className="p-5">No events on this page.</p>
                    ) : (
                      events.data.events.map((e) => (
                        <ActivityRow
                          key={e.id}
                          event={e}
                          cameraName={
                            cameras.data?.find((c) => c.id === e.camera_id)?.name ?? "Camera unavailable"
                          }
                        />
                      ))
                    )}
                  </div>
                  <small>
                    Older events without a recorded source use the current camera assignment.
                  </small>
                  {(page > 1 || (events.data?.pages ?? 0) > 1) && (
                    <div className="flex justify-between items-center mt-4">
                      <button className="nw-btn" disabled={page === 1} onClick={() => setPage(page - 1)}>
                        Previous
                      </button>
                      <small>Page {page}</small>
                      <button
                        className="nw-btn"
                        disabled={!events.data || page >= events.data.pages}
                        onClick={() => setPage(page + 1)}
                      >
                        Next
                      </button>
                    </div>
                  )}
                </>
              ) : (
                <>
                  <div className="nw-sub">
                    <h2>Camera workflow</h2>
                  </div>
                  {cameras.isError ? (
                    <button className="nw-btn" onClick={() => cameras.refetch()}>
                      Retry cameras
                    </button>
                  ) : cameras.isLoading ? (
                    "Loading cameras…"
                  ) : !current ? (
                    <div className="nw-panel p-5">
                      No cameras assigned.{" "}
                      <Link className="nw-text" href="/app/agents">
                        Check device setup →
                      </Link>
                    </div>
                  ) : (
                    <>
                      <label className="block text-sm mb-4">
                        Assigned camera
                        <select
                          className="nw-input mt-2 w-full"
                          value={current.id}
                          onChange={(e) => setSelected(e.target.value)}
                        >
                          {assigned.map((c) => (
                            <option key={c.id} value={c.id}>
                              {c.name}
                            </option>
                          ))}
                        </select>
                      </label>
                      <Tasks camera={current} agentId={id} key={current.id} manage={!!manage} />
                    </>
                  )}
                </>
              )}
            </section>
            <AgentChat
              id={id}
              onWorkflow={() => {
                setTab("Workflow");
                window.scrollTo({ top: 0 });
              }}
              manage={!!manage && tab !== "Workflow"}
            />
          </div>
        </>
      )}
    </div>
  );
}

function AgentChat({ id, onWorkflow, manage }: { id: string; onWorkflow: () => void; manage: boolean }) {
  const [draft, setDraft] = useState("");
  const [conversation, setConversation] = useState<string>();
  const [turns, setTurns] = useState<{ question: string; answer: string }[]>([]);
  const send = useMutation({
    mutationFn: (message: string) =>
      api.chatSend({ agent_id: id, conversation_id: conversation, message }),
    onSuccess: (reply, question) => {
      setConversation(reply.conversation_id);
      setTurns((prev) => [...prev, { question, answer: reply.content }]);
      setDraft("");
    },
  });
  return (
    <section className="nw-panel p-5 min-w-0">
      <div className="nw-kicker flex items-center gap-2">
        <Sparkles size={16} />
        Agent chat
      </div>
      <p>Ask about this agent’s 25 most recent events. Chat answers are read-only.</p>
      <div className="my-4 grid gap-3 text-sm break-words" aria-live="polite">
        {turns.map((t, i) => (
          <div key={i} className="min-w-0">
            <div className="rounded-xl bg-white/10 p-3 mb-2">{t.question}</div>
            <div className="whitespace-pre-wrap leading-relaxed">{t.answer}</div>
          </div>
        ))}
        {send.isPending && <span role="status">Checking events…</span>}
        {send.isError && (
          <span role="alert" className="text-red-300">
            {send.error.message}
          </span>
        )}
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (draft.trim() && !send.isPending) send.mutate(draft.trim());
        }}
        className="flex gap-2"
      >
        <input
          className="nw-input flex-1"
          aria-label="Ask about events"
          placeholder="What needs attention?"
          maxLength={2000}
          value={draft}
          disabled={send.isPending}
          onChange={(e) => setDraft(e.target.value)}
        />
        <button
          className="nw-btn primary"
          aria-label="Send question"
          disabled={send.isPending || !draft.trim()}
        >
          <Send size={16} />
        </button>
      </form>
      {manage && (
        <button className="nw-text mt-5" onClick={onWorkflow}>
          <ListChecks size={16} />
          Change tasks or draft a workflow →
        </button>
      )}
    </section>
  );
}

const options = [
  "person",
  "vehicle",
  "intrusion",
  "loitering",
  "crowd_spike",
  "occupancy_count",
  "person_down",
  "fire_smoke",
  "ppe_violation",
  "object_left",
];
function Tasks({ camera, agentId, manage }: { camera: Camera; agentId: string; manage: boolean }) {
  const cache = useQueryClient();
  const [edit, setEdit] = useState<"zones" | "sequence" | null>(null);
  const [draft, setDraft] = useState<string[]>();
  const enabled = draft ?? camera.enabled_events;
  const save = useMutation({
    mutationFn: () => api.updateCamera(camera.id, { enabled_events: enabled }, agentId),
    onSuccess: async () => {
      await cache.invalidateQueries({ queryKey: ["cameras"] });
      setDraft(undefined);
    },
  });
  return (
    <div className="nw-panel p-5">
      <Link className="nw-text" href={`/app/cameras/${camera.id}`}>
        <CameraIcon size={16} />
        Open camera →
      </Link>
      <h3 className="font-semibold mt-5">Detection tasks</h3>
      <div className="nw-chips my-4">
        {Array.from(new Set([...options, ...camera.enabled_events])).map((task) => (
          <button
            key={task}
            disabled={!manage || save.isPending}
            aria-pressed={enabled.includes(task)}
            onClick={() => {
              save.reset();
              setDraft(enabled.includes(task) ? enabled.filter((t) => t !== task) : [...enabled, task]);
            }}
          >
            {task.replaceAll("_", " ")}
          </button>
        ))}
      </div>
      {enabled.includes("person_down") && (
        <small className="block mb-3">
          Person down is an estimate from body pose, not a validated fall detector. Anyone lying on a
          bench or sofa will trigger it; use it where nobody should be lying down.
        </small>
      )}
      {(enabled.includes("crowd_spike") || enabled.includes("occupancy_count")) && (
        <small className="block mb-3">
          People counts are estimates: people standing close together count as fewer. Set a crowd
          limit per zone in the zone editor.
        </small>
      )}
      {manage ? (
        <button
          className="nw-btn primary"
          disabled={!draft || !enabled.length || save.isPending}
          onClick={() => save.mutate()}
        >
          {save.isPending ? "Saving…" : "Save tasks"}
        </button>
      ) : (
        <small>Only administrators can change this workflow.</small>
      )}
      {!enabled.length && manage && <small>Select at least one task to save.</small>}
      {save.isSuccess && (
        <small role="status">
          Saved. The agent will pick up changes on its next configuration check.
        </small>
      )}
      {save.isError && <p role="alert">{save.error.message}</p>}
      <div className="border-t border-white/10 mt-6 pt-5">
        <h3 className="font-semibold">Workflow steps</h3>
        {camera.step_sequence.length ? (
          camera.step_sequence.map((step, i) => (
            <p key={i}>
              {i + 1}. {step.name} · {step.zone}
            </p>
          ))
        ) : (
          <p>No sequence configured.</p>
        )}
        {manage && (
          <>
            <p>
              Draw zones, then describe the workflow in chat or add steps manually. Review the draft
              before saving.
            </p>
            <div className="flex flex-wrap gap-2 mt-4">
              <button className="nw-btn" onClick={() => setEdit("zones")}>
                <Scan size={16} />
                Edit zones
              </button>
              <button className="nw-btn" onClick={() => setEdit("sequence")}>
                <Sparkles size={16} />
                Edit workflow
              </button>
            </div>
            {edit === "zones" && (
              <ZonesEditor expectedAgentId={agentId} camera={camera} onClose={() => setEdit(null)} />
            )}
            {edit === "sequence" && (
              <SequenceEditor expectedAgentId={agentId} camera={camera} onClose={() => setEdit(null)} />
            )}
          </>
        )}
      </div>
    </div>
  );
}
