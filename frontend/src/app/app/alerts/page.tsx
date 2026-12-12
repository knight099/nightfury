"use client";

import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { Plus, Trash2, ToggleLeft, ToggleRight } from "lucide-react";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";
import { Skeleton } from "@/components/ui/Skeleton";
import {
  Page,
  PageHeader,
  Card,
  Btn,
  EmptyState,
  Field,
  Pill,
  inputClass,
} from "@/components/v2/ui";
import type { AlertRule, EscalationRung, NotifyContact } from "@/types";

export default function AlertsPageV2() {
  const queryClient = useQueryClient();
  const { user } = useAuthStore();
  const [showAdd, setShowAdd] = useState(false);
  const [showDeleted, setShowDeleted] = useState(false);
  const isSuperAdmin = user?.role === "super_admin";
  const canManage = isSuperAdmin || user?.role === "owner" || user?.role === "admin";

  const { data: rules, isLoading, isError, error } = useQuery({
    queryKey: ["alert-rules", showDeleted],
    queryFn: () => api.getAlertRules({ include_deleted: showDeleted }),
  });

  const invalidate = () => queryClient.invalidateQueries({ queryKey: ["alert-rules"] });

  const toggleMutation = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      api.updateAlertRule(id, { enabled }),
    onSuccess: invalidate,
  });
  const goLiveMutation = useMutation({
    mutationFn: (id: string) => api.updateAlertRule(id, { mode: "live" }),
    onSuccess: invalidate,
  });
  const deleteMutation = useMutation({
    mutationFn: (id: string) => api.deleteAlertRule(id),
    onSuccess: invalidate,
  });
  const restoreMutation = useMutation({
    mutationFn: (id: string) => api.restoreAlertRule(id),
    onSuccess: invalidate,
  });

  return (
    <Page>
      <PageHeader
        title="Alerts"
        subtitle="Rules decide when a detection reaches a person. Unacknowledged events climb the escalation ladder to the next contact."
        action={
          canManage ? (
            <Btn variant="primary" onClick={() => setShowAdd(true)} className="inline-flex items-center gap-2 shrink-0">
              <Plus size={15} /> New rule
            </Btn>
          ) : undefined
        }
      />

      {isSuperAdmin && (
        <label className="flex items-center gap-2 text-[12px] text-[oklch(55%_0.01_265)] mb-4">
          <input
            type="checkbox"
            checked={showDeleted}
            onChange={(e) => setShowDeleted(e.target.checked)}
            className="rounded"
          />
          Show deleted
        </label>
      )}

      {showAdd && canManage && <AddRuleForm onClose={() => setShowAdd(false)} />}

      <div className="space-y-3 mt-4">
        {isLoading &&
          Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-24 rounded-[14px]" />)}

        {isError && (
          <div className="p-6 text-sm text-center text-[oklch(70.4%_0.191_22.216)] border border-[oklch(70.4%_0.191_22.216)] rounded-[14px] bg-[oklch(18%_0.2_22)]">
            Failed to load alert rules: {(error as Error).message}
          </div>
        )}

        {!isLoading && !isError && (!rules || rules.length === 0) && (
          <EmptyState
            title="Get notified when it matters"
            hint="Create a rule to receive a WhatsApp or email the moment a camera sees something — like a person at night, or a vehicle in the driveway."
          />
        )}

        {rules?.map((rule: AlertRule) => (
          <Card key={rule.id}>
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-3">
                {canManage ? (
                  <button
                    onClick={() => toggleMutation.mutate({ id: rule.id, enabled: !rule.enabled })}
                    className={rule.enabled ? "text-[oklch(79.2%_0.209_151.711)]" : "text-[oklch(42%_0.01_265)]"}
                    aria-label={rule.enabled ? "Disable rule" : "Enable rule"}
                  >
                    {rule.enabled ? <ToggleRight size={20} /> : <ToggleLeft size={20} />}
                  </button>
                ) : (
                  <span className={rule.enabled ? "text-[oklch(79.2%_0.209_151.711)]" : "text-[oklch(42%_0.01_265)]"}>
                    {rule.enabled ? <ToggleRight size={20} /> : <ToggleLeft size={20} />}
                  </span>
                )}
                <span
                  className={`text-[14px] font-semibold ${
                    !rule.enabled ? "text-[oklch(42%_0.01_265)]" : "text-[oklch(97%_0.005_265)]"
                  }`}
                >
                  {rule.name}
                </span>
                {rule.deleted_at && <Pill tone="red">deleted</Pill>}
                {rule.mode === "shadow" && !rule.deleted_at && (
                  <Pill tone="amber">
                    Testing silently · would have alerted {rule.shadow_matches_7d ?? 0}× in 7 days
                  </Pill>
                )}
              </div>
              {rule.deleted_at
                ? canManage && (
                    <Btn onClick={() => restoreMutation.mutate(rule.id)}>Restore</Btn>
                  )
                : canManage && (
                    <div className="flex items-center gap-2">
                    {rule.mode === "shadow" && (
                      <Btn onClick={() => goLiveMutation.mutate(rule.id)}>Go live</Btn>
                    )}
                    <button
                      onClick={() => deleteMutation.mutate(rule.id)}
                      className="p-2 text-[oklch(42%_0.01_265)] hover:text-[oklch(70.4%_0.191_22.216)] transition-colors"
                      aria-label="Delete rule"
                    >
                      <Trash2 size={15} />
                    </button>
                    </div>
                  )}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 text-[12px] text-[oklch(72%_0.01_265)]">
              <div>Events: {rule.event_types.length ? rule.event_types.join(", ") : "All"}</div>
              <div>Min severity: {rule.min_severity}</div>
              <div>Quiet time: {rule.cooldown_seconds}s between alerts</div>
              <div>Channels: {rule.notify_channels.join(", ")}</div>
              <div>Contacts: {rule.notify_contacts.length}</div>
              {rule.time_window && (
                <div>
                  Window: {rule.time_window.start}–{rule.time_window.end}
                </div>
              )}
            </div>
          </Card>
        ))}
      </div>
    </Page>
  );
}

interface RuleTemplate {
  id: string;
  title: string;
  description: string;
  emoji: string;
  group: string;
  suggestSiren?: boolean;
  suggestCall?: boolean;
  rule: {
    name: string;
    event_types: string[];
    min_severity: string;
    cooldown_seconds: number;
    time_window: { start: string; end: string; days: string[] } | null;
  };
}

// A template that names event types matches on the type alone (min severity
// "low"), so changing the severities the edge box assigns can never silently
// stop it firing. Only type-agnostic templates ("Anything critical") use
// severity as the filter.
const RULE_TEMPLATES: RuleTemplate[] = [
  {
    id: "person-night",
    title: "Person at night",
    description: "Someone shows up between 10 PM and 6 AM",
    emoji: "🌙",
    group: "Home & shop",
    rule: {
      name: "Person at night",
      event_types: ["person"],
      min_severity: "low",
      cooldown_seconds: 300,
      time_window: { start: "22:00", end: "06:00", days: [] },
    },
  },
  {
    id: "vehicle",
    title: "Vehicle arrives",
    description: "A car or bike enters the camera view",
    emoji: "🚗",
    group: "Home & shop",
    rule: {
      name: "Vehicle arrives",
      event_types: ["vehicle"],
      min_severity: "low",
      cooldown_seconds: 300,
      time_window: null,
    },
  },
  {
    id: "intrusion",
    title: "Intrusion",
    description: "Someone enters a restricted area",
    emoji: "🚨",
    group: "Home & shop",
    rule: {
      name: "Intrusion alert",
      event_types: ["intrusion"],
      min_severity: "low",
      cooldown_seconds: 60,
      time_window: null,
    },
  },
  {
    id: "critical",
    title: "Anything critical",
    description: "Only the most serious events, any type",
    emoji: "⚠️",
    group: "Home & shop",
    rule: {
      name: "Critical events",
      event_types: [],
      min_severity: "critical",
      cooldown_seconds: 60,
      time_window: null,
    },
  },
  {
    id: "factory-restricted",
    title: "Restricted area",
    description: "Person enters a danger zone (draw the zone on the camera). Sound the siren.",
    emoji: "⛔",
    group: "Factory & warehouse",
    suggestSiren: true,
    rule: {
      name: "Restricted area entry",
      event_types: ["intrusion"],
      min_severity: "low",
      cooldown_seconds: 60,
      time_window: null,
    },
  },
  {
    id: "factory-after-hours",
    title: "After-hours person",
    description: "Anyone on site between 8 PM and 6 AM. Call if nobody responds.",
    emoji: "🏭",
    group: "Factory & warehouse",
    suggestCall: true,
    rule: {
      name: "After-hours person on site",
      event_types: ["person"],
      min_severity: "low",
      cooldown_seconds: 300,
      time_window: { start: "20:00", end: "06:00", days: [] },
    },
  },
  {
    id: "factory-dock",
    title: "Truck at dock",
    description: "A vehicle arrives at the loading dock (draw the dock zone).",
    emoji: "🚚",
    group: "Factory & warehouse",
    rule: {
      name: "Vehicle at loading dock",
      event_types: ["vehicle"],
      min_severity: "low",
      cooldown_seconds: 600,
      time_window: null,
    },
  },
  {
    id: "factory-night-vehicle",
    title: "Vehicle after hours",
    description: "A vehicle on site between 9 PM and 6 AM.",
    emoji: "🌃",
    group: "Factory & warehouse",
    suggestCall: true,
    rule: {
      name: "After-hours vehicle",
      event_types: ["vehicle"],
      min_severity: "low",
      cooldown_seconds: 600,
      time_window: { start: "21:00", end: "06:00", days: [] },
    },
  },
  {
    id: "factory-animal",
    title: "Animal on premises",
    description: "Dog, cow or other animal inside the site.",
    emoji: "🐕",
    group: "Factory & warehouse",
    rule: {
      name: "Animal on premises",
      event_types: ["animal"],
      min_severity: "low",
      cooldown_seconds: 900,
      time_window: null,
    },
  },
  {
    id: "factory-person-down",
    title: "Possible person down",
    description:
      "Someone lying still on the floor for 10 seconds. An estimate from body pose, not a validated fall detector. Turn on \"person down\" for the camera.",
    emoji: "🧍",
    group: "Factory & warehouse",
    suggestCall: true,
    rule: {
      name: "Possible person down",
      event_types: ["person_down"],
      min_severity: "low",
      cooldown_seconds: 300,
      time_window: null,
    },
  },
  {
    id: "crowd",
    title: "Crowd over limit",
    description: "More people in a zone than the limit you set in the zone editor (estimate).",
    emoji: "👥",
    group: "Factory & warehouse",
    rule: {
      name: "Crowd over limit",
      event_types: ["crowd_spike"],
      min_severity: "low",
      cooldown_seconds: 600,
      time_window: null,
    },
  },
];

const QUIET_TIME_OPTIONS = [
  { value: 60, label: "1 minute" },
  { value: 300, label: "5 minutes" },
  { value: 900, label: "15 minutes" },
  { value: 3600, label: "1 hour" },
];

// Channels that send to the phone/email typed in "Send alerts to".
const CHANNELS = [
  { id: "whatsapp", label: "WhatsApp" },
  { id: "sms", label: "SMS" },
  { id: "call", label: "Phone call" },
  { id: "email", label: "Email" },
  { id: "webhook", label: "Webhook (Zapier, Make, n8n…)" },
];

const CALL_IF_UNACKED_OPTIONS = [
  { value: 0, label: "Off" },
  { value: 120, label: "after 2 minutes" },
  { value: 300, label: "after 5 minutes" },
  { value: 600, label: "after 10 minutes" },
];

function AddRuleForm({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [template, setTemplate] = useState<RuleTemplate | null>(null);
  const [name, setName] = useState("");
  const [minSeverity, setMinSeverity] = useState("medium");
  const [channels, setChannels] = useState<string[]>(["whatsapp"]);
  const [contactValue, setContactValue] = useState("");
  const [cooldown, setCooldown] = useState(300);
  const [siren, setSiren] = useState("");
  const [plain, setPlain] = useState("");
  const [callAfter, setCallAfter] = useState(0);
  const [callNumber, setCallNumber] = useState("");
  const [shadow, setShadow] = useState(false);

  const applyTemplate = (t: RuleTemplate) => {
    setTemplate(t);
    setName(t.rule.name);
    setMinSeverity(t.rule.min_severity);
    setCooldown(t.rule.cooldown_seconds);
    if (t.suggestCall && callAfter === 0) setCallAfter(300);
  };

  const contacts: NotifyContact[] = [
    ...channels.map((ch) => ({ type: ch as NotifyContact["type"], value: contactValue.trim() })),
    ...(siren.trim() ? [{ type: "siren" as const, value: siren.trim() }] : []),
  ];
  const escalation: EscalationRung[] =
    callAfter > 0 && callNumber.trim()
      ? [{ after_seconds: callAfter, channels: ["call"], contacts: [{ type: "call", value: callNumber.trim() }] }]
      : [];
  const hasTarget = (channels.length > 0 && contactValue.trim() !== "") || siren.trim() !== "";

  const createMutation = useMutation({
    mutationFn: () =>
      api.createAlertRule({
        name,
        min_severity: minSeverity,
        notify_channels: contacts.map((c) => c.type),
        notify_contacts: contacts,
        escalation,
        mode: shadow ? "shadow" : "live",
        cooldown_seconds: cooldown,
        ...(template && {
          event_types: template.rule.event_types,
          time_window: template.rule.time_window,
        }),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["alert-rules"] });
      onClose();
    },
  });

  return (
    <Card className="space-y-5">
      <div className="text-[15px] font-semibold">New alert</div>

      <div className="flex gap-2">
        <input
          placeholder='Or describe it: "call me if anyone is near the boiler after 9pm"'
          value={plain}
          onChange={(e) => setPlain(e.target.value)}
          className={inputClass}
        />
        <a
          href={`/app/chat?q=${encodeURIComponent(plain.trim() ? `Create an alert rule: ${plain.trim()}` : "")}`}
          aria-disabled={!plain.trim()}
          className={`shrink-0 px-3 py-2 rounded-md text-[13px] border border-[oklch(30%_0.01_265)] transition-colors ${plain.trim() ? "hover:bg-[oklch(24%_0.01_265)]" : "pointer-events-none opacity-50"}`}
        >
          Ask assistant
        </a>
      </div>

      <div>
        <p className="text-[12px] text-[oklch(55%_0.01_265)] mb-2.5">
          Start from a template, or fill in the details yourself:
        </p>
        {Array.from(new Set(RULE_TEMPLATES.map((t) => t.group))).map((group) => (
        <div key={group} className="mb-3">
        <div className="text-[11px] uppercase tracking-[0.04em] text-[oklch(55%_0.01_265)] mb-1.5">{group}</div>
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
          {RULE_TEMPLATES.filter((t) => t.group === group).map((t) => (
            <button
              key={t.id}
              onClick={() => applyTemplate(t)}
              className={`text-left p-3 rounded-[10px] border transition-colors ${
                template?.id === t.id
                  ? "border-[oklch(85%_0.16_84)] bg-[oklch(85%_0.16_84)]/10"
                  : "border-[oklch(24%_0.02_265)] bg-[oklch(15%_0.015_265)] hover:border-[oklch(34%_0.02_265)]"
              }`}
            >
              <div className="text-lg mb-1">{t.emoji}</div>
              <div className="text-[12px] font-semibold text-[oklch(97%_0.005_265)]">{t.title}</div>
              <div className="mt-0.5 text-[11px] text-[oklch(55%_0.01_265)] leading-snug">
                {t.description}
              </div>
            </button>
          ))}
        </div>
        </div>
        ))}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <Field label="Alert name">
          <input
            placeholder="e.g. Person at front gate"
            value={name}
            onChange={(e) => setName(e.target.value)}
            className={inputClass}
          />
        </Field>
        <Field label="Alert me about">
          <select
            value={minSeverity}
            onChange={(e) => setMinSeverity(e.target.value)}
            className={inputClass}
          >
            <option value="low">Everything (most alerts)</option>
            <option value="medium">Normal and serious events</option>
            <option value="high">Serious events only</option>
            <option value="critical">Critical events only (fewest alerts)</option>
          </select>
        </Field>
        <Field label="Send alerts to (phone or email)">
          <input
            placeholder="+91 98765 43210 or you@example.com"
            value={contactValue}
            onChange={(e) => setContactValue(e.target.value)}
            className={inputClass}
          />
        </Field>
        <Field label="Quiet time between repeat alerts">
          <select
            value={cooldown}
            onChange={(e) => setCooldown(Number(e.target.value))}
            className={inputClass}
          >
            {QUIET_TIME_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </Field>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <Field label={template?.suggestSiren ? "Siren on edge box (recommended)" : "Siren on edge box (optional)"}>
          <input
            placeholder="e.g. dock-1 — name set in NW_OUTPUTS on the box"
            value={siren}
            onChange={(e) => setSiren(e.target.value)}
            className={inputClass}
          />
        </Field>
        <Field label="If nobody acknowledges, call">
          <div className="flex gap-2">
            <input
              placeholder="+91 98765 43210"
              value={callNumber}
              onChange={(e) => setCallNumber(e.target.value)}
              className={inputClass}
            />
            <select
              value={callAfter}
              onChange={(e) => setCallAfter(Number(e.target.value))}
              className={inputClass}
            >
              {CALL_IF_UNACKED_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
          </div>
        </Field>
      </div>

      <label className="flex items-start gap-2 text-[12px] text-[oklch(72%_0.01_265)]">
        <input type="checkbox" checked={shadow} onChange={(e) => setShadow(e.target.checked)} className="mt-0.5" />
        <span>
          Test silently first — record every match but send nothing, so you can see how often it would fire before
          it reaches anyone. Leave off for intrusion alerts you need now.
        </span>
      </label>

      <div>
        <span className="block text-[11px] uppercase tracking-[0.04em] text-[oklch(55%_0.01_265)] mb-2">
          How should we reach you?
        </span>
        <div className="flex flex-wrap gap-2">
          {CHANNELS.map((ch) => (
            <button
              key={ch.id}
              type="button"
              onClick={() =>
                setChannels(
                  channels.includes(ch.id)
                    ? channels.filter((x) => x !== ch.id)
                    : [...channels, ch.id]
                )
              }
              className={`px-3 py-2 rounded-full text-[12px] border transition-colors ${
                channels.includes(ch.id)
                  ? "border-[oklch(85%_0.16_84)] bg-[oklch(85%_0.16_84)]/10 text-[oklch(85%_0.16_84)]"
                  : "border-[oklch(24%_0.02_265)] bg-[oklch(15%_0.015_265)] text-[oklch(72%_0.01_265)] hover:text-[oklch(97%_0.005_265)]"
              }`}
            >
              {ch.label}
            </button>
          ))}
        </div>
      </div>

      {createMutation.isError && (
        <p className="text-[12px] text-[oklch(70.4%_0.191_22.216)]">
          {(createMutation.error as Error).message}
        </p>
      )}

      <div className="flex gap-2">
        <Btn
          variant="primary"
          onClick={() => createMutation.mutate()}
          disabled={!name || !hasTarget || createMutation.isPending}
        >
          {createMutation.isPending ? "Creating…" : "Create alert"}
        </Btn>
        <Btn onClick={onClose}>Cancel</Btn>
      </div>
    </Card>
  );
}
