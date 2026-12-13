"use client";

import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import { cn } from "@/lib/utils";

/**
 * Shared V2 primitives.
 *
 * The V2 shell speaks oklch tokens; V1 speaks hex. These wrappers exist so the
 * pages ported over from V1 don't each re-derive the palette by hand and drift
 * apart. Keep the token values here and nowhere else.
 */

export const V2 = {
  ground: "var(--tk-59)",
  panel: "var(--tk-58)",
  raised: "var(--tk-24)",
  border: "var(--tk-23)",
  borderSubtle: "var(--tk-78)",
  ink: "var(--tk-42)",
  muted: "var(--tk-28)",
  dim: "var(--tk-22)",
  amber: "var(--tk-26)",
  green: "var(--tk-40)",
  red: "var(--tk-30)",
} as const;

export function PageHeader({
  title,
  subtitle,
  action,
}: {
  title: string;
  subtitle?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="flex items-start justify-between gap-4 mb-6">
      <div>
        <div className="text-[28px] font-bold tracking-tight">{title}</div>
        {subtitle && (
          <div className="text-[13px] text-[var(--tk-22)] mt-1.5 max-w-[62ch] leading-relaxed">
            {subtitle}
          </div>
        )}
      </div>
      {action}
    </div>
  );
}

export function Page({ children, wide }: { children: React.ReactNode; wide?: boolean }) {
  return (
    <div className={cn("mx-auto px-12 pt-12 pb-20", wide ? "max-w-[1400px]" : "max-w-[1040px]")}>
      {children}
    </div>
  );
}

export function Card({
  children,
  className,
  padded = true,
}: {
  children: React.ReactNode;
  className?: string;
  padded?: boolean;
}) {
  return (
    <div
      className={cn(
        "bg-[var(--tk-58)] border border-[var(--tk-23)] rounded-[14px]",
        padded && "p-5",
        className
      )}
    >
      {children}
    </div>
  );
}

export function ErrorBox({ message }: { message: string }) {
  return (
    <div className="p-6 text-sm text-center text-[var(--tk-30)] border border-[var(--tk-30)] rounded-[14px] bg-[var(--tk-31)]">
      {message}
    </div>
  );
}

export function EmptyState({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="p-10 text-center border border-[var(--tk-23)] rounded-[14px] bg-[var(--tk-58)]">
      <div className="text-[15px] text-[var(--tk-28)]">{title}</div>
      {hint && <div className="text-[12.5px] text-[var(--tk-22)] mt-2">{hint}</div>}
    </div>
  );
}

type BtnVariant = "primary" | "ghost" | "danger";

export function Btn({
  variant = "ghost",
  className,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: BtnVariant }) {
  const styles: Record<BtnVariant, string> = {
    primary:
      "bg-[var(--tk-gold-fill)]/85 text-[var(--tk-27)] hover:bg-[var(--tk-105)] font-semibold",
    ghost:
      "bg-[var(--tk-24)] text-[var(--tk-69)] border border-[var(--tk-45)] hover:bg-[var(--tk-29)]",
    danger:
      "bg-[var(--tk-30)]/10 text-[var(--tk-30)] border border-[var(--tk-30)]/25 hover:bg-[var(--tk-30)]/20",
  };
  return (
    <button
      {...props}
      className={cn(
        "glass-btn text-[12.5px] px-3.5 py-1.5 rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed",
        styles[variant],
        className
      )}
    />
  );
}

export function Field({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}) {
  return (
    <label className="block">
      <span className="block text-[11px] uppercase tracking-[0.04em] text-[var(--tk-22)] mb-1.5">
        {label}
      </span>
      {children}
    </label>
  );
}

export const inputClass =
  "w-full px-3 py-2 text-[13px] bg-[var(--tk-24)] border border-[var(--tk-45)] rounded-md text-[var(--tk-42)] focus:outline-none focus:border-[var(--tk-26)] transition-colors";

export function BackLink({ href, label }: { href: string; label: string }) {
  return (
    <Link
      href={href}
      className="inline-flex items-center gap-1.5 text-[12.5px] text-[var(--tk-22)] hover:text-[var(--tk-42)] transition-colors mb-5"
    >
      <ArrowLeft size={14} /> {label}
    </Link>
  );
}

export function Pill({ tone, children }: { tone: "green" | "amber" | "red" | "neutral"; children: React.ReactNode }) {
  const color =
    tone === "green" ? V2.green : tone === "amber" ? V2.amber : tone === "red" ? V2.red : V2.dim;
  return (
    <span
      className="inline-block text-[11px] font-bold tracking-wide px-2.5 py-1 rounded-full whitespace-nowrap"
      style={{ color, backgroundColor: `color-mix(in oklab, ${color} 16%, transparent)` }}
    >
      {children}
    </span>
  );
}
