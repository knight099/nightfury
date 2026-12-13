"use client";

import { ThemeToggle } from "@/components/shared/ThemeToggle";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Aperture,
  Cpu,
  Bell,
  Camera,
  Ellipsis,
  LayoutDashboard,
  LogOut,
  Map,
  PanelsTopLeft,
  Settings,
  ShieldCheck,
  Sparkles,
  SquareActivity,
  X,
  BookOpen,
  ChartColumn,
} from "lucide-react";
import { useAuthStore } from "@/lib/store";
import { api } from "@/lib/api";

const items = [
  ["", "Overview", LayoutDashboard],
  ["/wall", "Live view", PanelsTopLeft],
  ["/activity", "Activity", SquareActivity],
  ["/cameras", "Cameras", Camera],
  ["/agents", "Agents", Cpu],
  ["/alerts", "Alerts", Bell],
  ["/map", "Map", Map],
  ["/analytics", "Analytics", ChartColumn],
  ["/assistant", "Assistant", Sparkles],
  ["/guide", "Setup guide", BookOpen],
  ["/settings", "Settings", Settings],
  ["/admin", "Superadmin", ShieldCheck],
] as const;

export function SidebarV2() {
  const pathname = usePathname();
  const { user, logout } = useAuthStore();
  const cache = useQueryClient();
  const menu = useRef<HTMLDialogElement>(null);
  const links = items
    .filter(([path]) => path !== "/admin" || user?.role === "super_admin")
    .map(([path, label, Icon]) => {
      const href = "/app" + path;
      const active = pathname === href || (!!path && pathname.startsWith(href + "/"));
      return (
        <Link
          key={href}
          href={href}
          aria-current={active ? "page" : undefined}
          onClick={() => menu.current?.close()}
        >
          <Icon size={18} />
          {label}
        </Link>
      );
    });
  const brand = (
    <Link href="/app" className="nw-brand">
      <Aperture size={26} />
      Nightwatch
    </Link>
  );
  const account = (
    <div className="nw-account">
      <span className="truncate">
        {user?.username}
        <small>{user?.role.replace("_", " ")}</small>
      </span>
      <ThemeToggle className="ml-auto" />
      <button
        aria-label="Sign out"
        title="Sign out"
        onClick={() => {
          api.logout().catch(() => {});
          cache.clear();
          logout();
        }}
      >
        <LogOut size={18} />
      </button>
    </div>
  );
  return (
    <>
      <aside className="nw-side hidden lg:flex">
        {brand}
        <nav aria-label="Workspace">{links.slice(0, 9)}</nav>
        <nav aria-label="Management" className="mt-auto border-t border-white/10 pt-4">
          {links.slice(9)}
        </nav>
        {account}
      </aside>
      <header className="lg:hidden flex items-center justify-between p-4">
        {brand}
        <span className="flex items-center gap-3">
          <ThemeToggle />
          <Link aria-label="Settings" href="/app/settings">
            <Settings size={21} />
          </Link>
        </span>
      </header>
      <nav aria-label="Mobile navigation" className="nw-tabs lg:hidden">
        {links.slice(0, 4)}
        <button onClick={() => menu.current?.showModal()}>
          <Ellipsis size={18} />
          More
        </button>
      </nav>
      <dialog className="nw-menu" aria-label="More options" ref={menu}>
        <button className="float-right p-2" aria-label="Close" onClick={() => menu.current?.close()}>
          <X />
        </button>
        <nav>{links.slice(4)}</nav>
        {account}
      </dialog>
    </>
  );
}
