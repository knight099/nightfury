"use client";

import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { ReidSettingCard } from "@/components/reid/ReidSettingCard";
import {
  Building2,
  Grid3x3,
  Server,
  FileText,
  Video,
  BarChart3,
  Bot,
  MessageSquare,
} from "lucide-react";
import { isNewUiEnabled } from "@/lib/flags";
import { useAuthStore } from "@/lib/store";
import { api } from "@/lib/api";
import { Skeleton } from "@/components/ui/Skeleton";

const MORE_LINKS = [
  {
    href: "/app/sites",
    label: "Sites",
    icon: Building2,
    description: "Manage locations and site details",
  },
  {
    href: "/app/agents",
    label: "Agents",
    icon: Bot,
    description: "Edge boxes and their pairing status",
  },
  { href: "/app/wall", label: "Video wall", icon: Grid3x3, description: "Multi-camera live view" },
  { href: "/app/fleet", label: "Fleet", icon: Server, description: "Appliance capacity and coverage" },
  {
    href: "/app/digests",
    label: "Digests",
    icon: FileText,
    description: "Scheduled and on-demand recaps",
  },
  {
    href: "/app/test-camera",
    label: "Test AI",
    icon: Video,
    description: "Try detection against a sample clip",
  },
  { href: "/app/usage", label: "Usage", icon: BarChart3, description: "AI spend and call volume" },
  {
    href: "/app/chat",
    label: "Ask (classic)",
    icon: MessageSquare,
    description: "The standalone Q&A page, scoped to a camera or event",
  },
];

export default function SettingsPageV2() {
  const { user } = useAuthStore();
  const owner = user?.role === "owner" || user?.role === "super_admin";
  const [tab, setTab] = useState("Workspace");
  const queryClient = useQueryClient();
  const [newNumber, setNewNumber] = useState("");

  const {
    data: org,
    isLoading: orgLoading,
    isError: orgError,
    error: orgErrorObj,
  } = useQuery({
    queryKey: ["my-org"],
    queryFn: () => api.getMyOrg(),
  });

  const {
    data: team,
    isLoading: teamLoading,
    isError: teamError,
    error: teamErrorObj,
  } = useQuery({
    queryKey: ["team"],
    queryFn: () => api.getTeam(),
    enabled: tab === "Team",
  });

  const {
    data: contacts,
    isLoading: contactsLoading,
    isError: contactsError,
    error: contactsErrorObj,
  } = useQuery({
    queryKey: ["whatsapp-contacts"],
    queryFn: () => api.getWhatsAppAlertContacts(),
    enabled: tab === "Notifications",
  });

  const addContact = useMutation({
    mutationFn: (number: string) => api.addWhatsAppAlertContact(number),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["whatsapp-contacts"] });
      setNewNumber("");
    },
  });

  const deleteContact = useMutation({
    mutationFn: (id: string) => api.deleteWhatsAppAlertContact(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["whatsapp-contacts"] });
    },
  });

  if (tab === "Team" && (orgLoading || teamLoading)) {
    return (
      <div className="max-w-[1040px] mx-auto px-12 py-12">
        <Skeleton className="h-8 w-48 mb-6" />
        <Skeleton className="h-40 w-full mb-8" />
        <Skeleton className="h-40 w-full mb-8" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  return (
    <div className="nw-page">
      <header className="nw-head">
        <div>
          <div className="nw-kicker">{org?.name || "Workspace"}</div>
          <h1>Settings</h1>
        </div>
        <div className="flex gap-2 flex-wrap">
          {!isNewUiEnabled() && (
            <Link className="nw-btn" href="/dashboard">
              Classic dashboard
            </Link>
          )}
          <Link className="nw-btn" href="/app/guide">
            Setup guide →
          </Link>
        </div>
      </header>
      <div className="nw-chips mb-6">
        {["Workspace", "Team", "Notifications"].map((t) => (
          <button key={t} aria-pressed={t === tab} onClick={() => setTab(t)}>
            {t}
          </button>
        ))}
      </div>
      {tab === "Team" && (
        <section className="nw-panel p-6">
          {orgError && (
            <div className="bg-[var(--tk-31)] border border-[var(--tk-30)] rounded-lg px-4 py-3 mb-8 text-sm text-[var(--tk-30)]">
              {orgErrorObj instanceof Error ? orgErrorObj.message : "Could not load organization."}
            </div>
          )}

          <div className="text-base font-bold mb-3">Organization</div>
          {orgError ? (
            <div className="text-sm text-[var(--tk-22)] mb-8">Organization data unavailable</div>
          ) : (
            <div className="text-sm text-[var(--tk-38)] mb-8">{org?.name}</div>
          )}

          {teamError && (
            <div className="bg-[var(--tk-31)] border border-[var(--tk-30)] rounded-lg px-4 py-3 mb-8 text-sm text-[var(--tk-30)]">
              {teamErrorObj instanceof Error ? teamErrorObj.message : "Could not load team."}
            </div>
          )}

          <div className="text-base font-bold mb-3">Team</div>
          <div className="flex flex-col gap-2 mb-8">
            {teamError ? (
              <div className="text-sm text-[var(--tk-22)]">Team data unavailable</div>
            ) : (team ?? []).length > 0 ? (
              (team ?? []).map((member) => (
                <div key={member.id} className="text-sm text-[var(--tk-38)]">
                  {member.name} ({member.role})
                </div>
              ))
            ) : (
              <div className="text-sm text-[var(--tk-22)]">No team members yet.</div>
            )}
          </div>
        </section>
      )}
      {tab === "Notifications" && (
        <section className="nw-panel p-6">
          <Link className="nw-btn mb-6" href="/app/alerts">
            Manage alert rules →
          </Link>
          {deleteContact.isError && <p role="alert">{deleteContact.error.message}</p>}
          {contactsError && (
            <div className="bg-[var(--tk-31)] border border-[var(--tk-30)] rounded-lg px-4 py-3 mb-8 text-sm text-[var(--tk-30)]">
              {contactsErrorObj instanceof Error
                ? contactsErrorObj.message
                : "Could not load WhatsApp contacts."}
            </div>
          )}

          <div className="text-base font-bold mb-3">WhatsApp alert contacts</div>
          {contactsLoading ? (
            <div className="mb-8">
              <Skeleton className="h-6 w-full mb-2" />
              <Skeleton className="h-6 w-3/4" />
            </div>
          ) : (
            <div className="flex flex-col gap-2 mb-3">
              {contactsError ? (
                <div className="text-sm text-[var(--tk-22)]">Unable to load contacts</div>
              ) : (contacts ?? []).length > 0 ? (
                (contacts ?? []).map((c) => (
                  <div
                    key={c.id}
                    className="flex items-center justify-between text-sm text-[var(--tk-38)]"
                  >
                    <span>
                      {c.number} {c.enabled ? "" : "(disabled)"}
                    </span>
                    <button
                      hidden={!owner}
                      onClick={() =>
                        window.confirm(`Remove ${c.number} from alerts?`) && deleteContact.mutate(c.id)
                      }
                      disabled={deleteContact.isPending}
                      className="text-xs text-[var(--tk-30)] hover:text-[var(--tk-76)] disabled:opacity-50"
                    >
                      Remove
                    </button>
                  </div>
                ))
              ) : (
                <div className="text-sm text-[var(--tk-22)]">No WhatsApp contacts yet.</div>
              )}
            </div>
          )}

          {owner && (
            <form
              className="flex flex-wrap gap-2 mb-8"
              onSubmit={(e) => {
                e.preventDefault();
                if (newNumber.trim() && !addContact.isPending) addContact.mutate(newNumber.trim());
              }}
            >
              <input
                aria-label="WhatsApp number"
                type="tel"
                value={newNumber}
                onChange={(e) => setNewNumber(e.target.value)}
                placeholder="+91..."
                disabled={addContact.isPending}
                className="bg-[var(--tk-33)] border border-[var(--tk-34)] rounded-lg px-3 py-2 text-sm text-[var(--tk-35)] outline-none disabled:opacity-50"
              />
              <button
                type="submit"
                disabled={!newNumber.trim() || addContact.isPending}
                className="text-sm font-semibold px-4 py-2 rounded-lg bg-[var(--tk-gold-fill)] text-[var(--tk-27)] disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {addContact.isPending ? "Adding..." : "Add"}
              </button>
            </form>
          )}

          {addContact.isError && (
            <div className="bg-[var(--tk-31)] border border-[var(--tk-30)] rounded-lg px-4 py-3 mb-8 text-sm text-[var(--tk-30)]">
              {addContact.error instanceof Error ? addContact.error.message : "Could not add contact."}
            </div>
          )}
        </section>
      )}
      {tab === "Workspace" && (
        <div className="grid sm:grid-cols-2 xl:grid-cols-3 gap-4">
          {MORE_LINKS.filter((item) => owner || item.label !== "Usage").map(
            ({ href, label, icon: Icon, description }) => (
              <Link key={href} href={href} className="nw-step">
                <Icon size={18} className="text-amber-300 shrink-0" />
                <div>
                  <div className="text-[13.5px] font-semibold text-[var(--tk-25)]">{label}</div>
                  <div className="text-xs text-slate-400 mt-1">{description}</div>
                </div>
              </Link>
            ),
          )}
        </div>
      )}
      {tab === "Workspace" && owner && <ReidSettingCard />}
    </div>
  );
}
