"use client";

import { Moon, Sun } from "lucide-react";
import { cn } from "@/lib/utils";

export const THEME_KEY = "nw-theme";

export const THEME_INIT_SCRIPT = `(function(){try{var t=localStorage.getItem("${"nw-theme"}");if(t!=="light"&&t!=="dark"){t=matchMedia("(prefers-color-scheme: light)").matches?"light":"dark"}document.documentElement.setAttribute("data-theme",t)}catch(e){document.documentElement.setAttribute("data-theme","dark")}})()`;

export function ThemeToggle({ className, label = false }: { className?: string; label?: boolean }) {
  const flip = () => {
    const root = document.documentElement;
    const next = root.dataset.theme === "light" ? "dark" : "light";
    root.dataset.theme = next;
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch {}
  };
  return (
    <button
      type="button"
      onClick={flip}
      aria-label="Switch between light and dark"
      title="Switch between light and dark"
      className={cn(
        label
          ? "glass-btn inline-flex items-center gap-2 border border-[var(--tk-ui-border)] px-3 py-1.5 text-[13px] text-[var(--tk-ui-fg)]"
          : "glass-btn inline-flex h-8 w-8 items-center justify-center border border-[var(--tk-ui-border)] text-[var(--tk-ui-fg)]",
        className,
      )}
    >
      <Sun size={15} className="tk-when-dark" aria-hidden />
      <Moon size={15} className="tk-when-light" aria-hidden />
      {label && (
        <>
          <span className="tk-when-dark">Light mode</span>
          <span className="tk-when-light">Dark mode</span>
        </>
      )}
    </button>
  );
}
