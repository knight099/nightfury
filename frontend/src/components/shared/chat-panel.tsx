"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, ChevronLeft, Send, Plus, X } from "lucide-react";
import { api } from "@/lib/api";
import { useEventsSocket } from "@/lib/useEventsSocket";
import { useChatContextStore } from "@/lib/chatContext";
import { useChatPanelState } from "@/lib/chatPanelState";
import { useChatSeedStore } from "@/lib/chatSeed";
import { useAuthStore } from "@/lib/store";
import type { ChatMessage, Event, Camera } from "@/types";

const SEVERITY_COLOR: Record<string, string> = {
  low: "#4ADE80",
  medium: "#FBBF24",
  high: "#F97316",
  critical: "#EF4444",
};

function relativeTime(iso: string): string {
  const ts = new Date(iso).getTime();
  if (Number.isNaN(ts)) return "";
  const diff = Math.max(0, Date.now() - ts);
  const s = Math.floor(diff / 1000);
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  return `${d}d ago`;
}

export function ChatSidePanel() {
  const token = useAuthStore((s) => s.token);
  const { collapsed, toggle, hydrate } = useChatPanelState();
  const { cameraId, eventId, setCameraContext, setEventContext } = useChatContextStore();

  const [tab, setTab] = useState<"events" | "ask">("events");
  const [liveEvents, setLiveEvents] = useState<Event[]>([]);
  const [unread, setUnread] = useState(0);
  const seededRef = useRef(false);

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    hydrate();
  }, [hydrate]);

  useEffect(() => {
    setMessages([]);
    setCurrentConversationId(null);
    setChatError(null);
  }, [cameraId, eventId]);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        toggle();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [toggle]);

  useEffect(() => {
    if (!collapsed) setUnread(0);
  }, [collapsed]);

  useEffect(() => {
    if (collapsed) return;
    const seed = useChatSeedStore.getState().consume();
    if (!seed) return;
    setTab("ask");
    setMessages(seed.seedMessages);
    setCurrentConversationId(seed.conversationId);
  }, [collapsed]);

  const { data: camerasData } = useQuery({
    queryKey: ["cameras"],
    queryFn: () => api.getCameras(),
    staleTime: Infinity,
    enabled: !!token,
  });

  const cameraNameById = useMemo(() => {
    const map: Record<string, string> = {};
    (camerasData || []).forEach((c: Camera) => {
      map[c.id] = c.name;
    });
    return map;
  }, [camerasData]);

  const { data: seedEvents } = useQuery({
    queryKey: ["events", { per_page: "20" }],
    queryFn: () => api.getEvents({ per_page: "20" }),
    enabled: !!token,
  });

  useEffect(() => {
    if (seededRef.current) return;
    if (!seedEvents?.events) return;
    seededRef.current = true;
    setLiveEvents((prev) => {
      const existing = new Set(prev.map((e) => e.id));
      const merged = [...prev];
      for (const ev of seedEvents.events) {
        if (!existing.has(ev.id)) merged.push(ev);
      }
      merged.sort((a, b) => new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime());
      return merged.slice(0, 50);
    });
  }, [seedEvents]);

  const handleNewEvent = useCallback((event: Event) => {
    setLiveEvents((prev) => {
      if (prev.some((e) => e.id === event.id)) return prev;
      return [event, ...prev].slice(0, 50);
    });
    if (useChatPanelState.getState().collapsed) {
      setUnread((u) => Math.min(u + 1, 99));
    }
  }, []);

  const { connected } = useEventsSocket(handleNewEvent);

  useEffect(() => {
    if (tab === "ask") {
      messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [messages, tab]);

  const contextLabel = (() => {
    if (eventId) return "About this event";
    if (cameraId) {
      const name = cameraNameById[cameraId];
      return name ? `About camera ${name}` : "About camera";
    }
    return "General";
  })();

  const clearContext = () => {
    setCameraContext(null);
    setEventContext(null);
  };

  const startNewConversation = () => {
    setMessages([]);
    setCurrentConversationId(null);
    setChatError(null);
  };

  const sendMessage = async () => {
    const content = input.trim();
    if (!content || sending) return;
    setChatError(null);
    setSending(true);

    const tempId = `temp-${Date.now()}`;
    const now = new Date().toISOString();
    const userMsg: ChatMessage = {
      id: tempId,
      role: "user",
      content,
      conversation_id: currentConversationId ?? "",
      created_at: now,
      camera_id: cameraId,
      event_id: eventId,
    };
    setMessages((prev) => [...prev, userMsg]);
    setInput("");

    try {
      const reply = await api.chatSend({
        message: content,
        conversation_id: currentConversationId ?? undefined,
        camera_id: cameraId ?? undefined,
        event_id: eventId ?? undefined,
      });
      setCurrentConversationId(reply.conversation_id);
      setMessages((prev) => [...prev, reply]);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Request failed";
      if (/429/.test(msg) || /quota/i.test(msg)) {
        setChatError("Daily AI quota reached.");
      } else if (/503/.test(msg) || /unavailable/i.test(msg)) {
        setChatError("AI is temporarily unavailable, try again.");
      } else {
        setChatError(msg);
      }
    } finally {
      setSending(false);
    }
  };

  const handleKey = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  };

  if (!token) return null;

  if (collapsed) {
    return (
      <button
        onClick={toggle}
        aria-label="Open chat panel"
        className="hidden lg:flex fixed right-0 top-1/2 -translate-y-1/2 z-40 w-8 h-24 bg-[var(--tk-16)] border border-r-0 border-[var(--tk-14)] rounded-l-md flex-col items-center justify-center gap-1 hover:bg-[var(--tk-6)] transition-colors"
      >
        <ChevronLeft size={16} className="text-[var(--tk-13)]" />
        {unread > 0 && (
          <span className="text-[10px] px-1.5 py-0.5 bg-[var(--tk-5)] text-white rounded-full font-mono">
            {unread > 99 ? "99+" : unread}
          </span>
        )}
      </button>
    );
  }

  return (
    <aside className="fixed inset-0 lg:inset-auto lg:right-0 lg:top-0 h-dvh lg:h-screen w-full lg:w-[360px] bg-[var(--tk-16)] lg:border-l border-[var(--tk-14)] z-50 lg:z-40 flex flex-col pb-safe">
      <div className="flex items-center justify-between px-3 py-2 border-b border-[var(--tk-14)]">
        <div className="flex items-center gap-2">
          <span className="text-sm font-semibold text-[var(--tk-1)]">
            {tab === "events" ? "Events" : "Ask"}
          </span>
          {tab === "events" && (
            <span className="flex items-center gap-1 text-[10px] text-[var(--tk-13)]">
              <span
                className="inline-block w-1.5 h-1.5 rounded-full"
                style={{ backgroundColor: connected ? "#4ADE80" : "#666666" }}
              />
              {connected ? "live" : "reconnecting"}
            </span>
          )}
        </div>
        <div className="flex items-center gap-1">
          {tab === "ask" && (
            <button
              onClick={startNewConversation}
              title="New conversation"
              className="p-1 rounded text-[var(--tk-13)] hover:text-[var(--tk-1)] hover:bg-[var(--tk-6)] transition-colors"
            >
              <Plus size={14} />
            </button>
          )}
          <button
            onClick={toggle}
            aria-label="Collapse chat panel"
            className="p-1 rounded text-[var(--tk-13)] hover:text-[var(--tk-1)] hover:bg-[var(--tk-6)] transition-colors"
          >
            <ChevronRight size={16} />
          </button>
        </div>
      </div>

      <div className="flex border-b border-[var(--tk-14)]">
        <button
          onClick={() => setTab("events")}
          className={`flex-1 py-2 text-xs font-medium transition-colors ${
            tab === "events"
              ? "text-[var(--tk-1)] border-b-2 border-[var(--tk-5)]"
              : "text-[var(--tk-13)] hover:text-[var(--tk-1)]"
          }`}
        >
          Events
        </button>
        <button
          onClick={() => setTab("ask")}
          className={`flex-1 py-2 text-xs font-medium transition-colors ${
            tab === "ask"
              ? "text-[var(--tk-1)] border-b-2 border-[var(--tk-5)]"
              : "text-[var(--tk-13)] hover:text-[var(--tk-1)]"
          }`}
        >
          Ask
        </button>
      </div>

      {tab === "events" ? (
        <div className="flex-1 overflow-y-auto">
          {liveEvents.length === 0 ? (
            <div className="p-4 text-xs text-[var(--tk-12)] text-center">
              No events yet — they&apos;ll appear here when detected.
            </div>
          ) : (
            <ul className="divide-y divide-[var(--tk-14)]">
              {liveEvents.map((ev) => {
                const name = cameraNameById[ev.camera_id];
                const color = SEVERITY_COLOR[ev.severity] || "#A3A3A3";
                return (
                  <li key={ev.id}>
                    <Link
                      href={`/events/${ev.id}`}
                      className="block px-3 py-2 hover:bg-[var(--tk-6)] transition-colors"
                    >
                      <div className="flex items-center gap-2">
                        <span
                          className="inline-block w-2 h-2 rounded-full flex-shrink-0"
                          style={{ backgroundColor: color }}
                        />
                        <span className="text-xs font-medium text-[var(--tk-1)] capitalize truncate">
                          {ev.event_type.replace(/_/g, " ")}
                        </span>
                        <span className="ml-auto text-[10px] text-[var(--tk-12)] flex-shrink-0">
                          {relativeTime(ev.timestamp)}
                        </span>
                      </div>
                      <div className="mt-0.5 pl-4 text-[11px] text-[var(--tk-13)] truncate">
                        {name || ev.camera_id.slice(0, 8)}
                      </div>
                    </Link>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      ) : (
        <div className="flex-1 flex flex-col min-h-0">
          <div className="px-3 py-2 border-b border-[var(--tk-14)] flex items-center justify-between gap-2">
            <span className="text-[11px] px-2 py-0.5 rounded-full bg-[var(--tk-6)] border border-[var(--tk-14)] text-[var(--tk-13)] truncate">
              {contextLabel}
            </span>
            {(cameraId || eventId) && (
              <button
                onClick={clearContext}
                className="text-[10px] text-[var(--tk-13)] hover:text-[var(--tk-1)] flex items-center gap-1"
              >
                <X size={10} /> Clear
              </button>
            )}
          </div>

          <div className="flex-1 overflow-y-auto p-3 space-y-2">
            {messages.length === 0 ? (
              <div className="text-xs text-[var(--tk-12)] text-center pt-8">
                Ask Gemini anything about your cameras or events.
              </div>
            ) : (
              messages.map((m) => (
                <div
                  key={m.id}
                  className={`flex ${m.role === "user" ? "justify-end" : "justify-start"}`}
                >
                  <div
                    className={`max-w-[85%] px-3 py-2 rounded-lg text-xs whitespace-pre-wrap break-words ${
                      m.role === "user"
                        ? "bg-[var(--tk-6)] border border-[var(--tk-5)] text-[var(--tk-1)]"
                        : "bg-[var(--tk-6)] border border-[var(--tk-14)] text-[var(--tk-1)]"
                    }`}
                  >
                    {m.content}
                  </div>
                </div>
              ))
            )}
            {sending && (
              <div className="flex justify-start">
                <div className="px-3 py-2 rounded-lg text-xs bg-[var(--tk-6)] border border-[var(--tk-14)] text-[var(--tk-13)]">
                  Thinking…
                </div>
              </div>
            )}
            <div ref={messagesEndRef} />
          </div>

          <div className="border-t border-[var(--tk-14)] p-2 space-y-1">
            {chatError && (
              <p className="text-[11px] text-red-400 px-1">{chatError}</p>
            )}
            <div className="flex items-end gap-2">
              <textarea
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKey}
                disabled={sending}
                rows={1}
                placeholder="Ask a question…"
                className="flex-1 resize-none bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md px-2 py-1.5 text-xs text-[var(--tk-1)] placeholder:text-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)] max-h-24"
                style={{ minHeight: "32px" }}
              />
              <button
                onClick={sendMessage}
                disabled={sending || !input.trim()}
                className="p-1.5 bg-[var(--tk-5)] hover:bg-[var(--tk-15)] disabled:opacity-40 disabled:cursor-not-allowed rounded-md text-white transition-colors"
                aria-label="Send"
              >
                <Send size={14} />
              </button>
            </div>
          </div>
        </div>
      )}
    </aside>
  );
}
