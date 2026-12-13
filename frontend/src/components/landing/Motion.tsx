"use client";

import { useEffect, useRef, useState } from "react";
import { Moon, Sun } from "lucide-react";

function useInView<T extends HTMLElement>(threshold = 0.2) {
  const ref = useRef<T>(null);
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (!("IntersectionObserver" in window)) {
      const id = requestAnimationFrame(() => setSeen(true));
      return () => cancelAnimationFrame(id);
    }
    const io = new IntersectionObserver(
      ([e]) => {
        if (e.isIntersecting) {
          setSeen(true);
          io.disconnect();
        }
      },
      { threshold, rootMargin: "0px 0px -8% 0px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [threshold]);
  return [ref, seen] as const;
}

export function Reveal({
  children,
  delay = 0,
  className = "",
  from = "up",
}: {
  children: React.ReactNode;
  delay?: number;
  className?: string;
  from?: "up" | "left" | "right" | "zoom";
}) {
  const [ref, seen] = useInView<HTMLDivElement>();
  return (
    <div ref={ref} data-from={from} data-seen={seen} className={`nw-reveal ${className}`} style={{ transitionDelay: `${delay}ms` }}>
      {children}
    </div>
  );
}

export function SplitWords({ text, className = "" }: { text: string; className?: string }) {
  const [ref, seen] = useInView<HTMLSpanElement>(0.1);
  return (
    <span ref={ref} className={className} aria-label={text}>
      {text.split(" ").map((w, i) => (
        <span key={i} aria-hidden className="inline-block overflow-hidden pb-[0.08em] align-bottom">
          <span className="nw-word inline-block" data-seen={seen} style={{ transitionDelay: `${i * 55}ms` }}>
            {w}&nbsp;
          </span>
        </span>
      ))}
    </span>
  );
}

export function Tilt({ children, className = "" }: { children: React.ReactNode; className?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    let raf = 0;
    const move = (e: PointerEvent) => {
      const r = el.getBoundingClientRect();
      const x = (e.clientX - r.left) / r.width - 0.5;
      const y = (e.clientY - r.top) / r.height - 0.5;
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        el.style.setProperty("--rx", `${-y * 14}deg`);
        el.style.setProperty("--ry", `${x * 18}deg`);
        el.style.setProperty("--gx", `${(x + 0.5) * 100}%`);
        el.style.setProperty("--gy", `${(y + 0.5) * 100}%`);
      });
    };
    const leave = () => {
      el.style.setProperty("--rx", "0deg");
      el.style.setProperty("--ry", "-12deg");
    };
    window.addEventListener("pointermove", move);
    document.addEventListener("pointerleave", leave);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("pointermove", move);
      document.removeEventListener("pointerleave", leave);
    };
  }, []);
  return (
    <div className={`[perspective:1200px] ${className}`}>
      <div ref={ref} className="nw-tilt relative">
        {children}
        <div aria-hidden className="nw-glare pointer-events-none absolute inset-0 rounded-[34px]" />
      </div>
    </div>
  );
}

export function ScrollLine({ children }: { children: React.ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const bar = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    const b = bar.current;
    if (!el || !b) return;
    let raf = 0;
    const update = () => {
      const r = el.getBoundingClientRect();
      const mid = window.innerHeight * 0.55;
      const p = Math.min(1, Math.max(0, (mid - r.top) / r.height));
      b.style.transform = `scaleY(${p})`;
      el.querySelectorAll<HTMLElement>("[data-step]").forEach((s) => {
        s.dataset.lit = String(s.getBoundingClientRect().top < mid);
      });
    };
    const onScroll = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(update);
    };
    update();
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
    };
  }, []);
  return (
    <div ref={ref} className="relative pl-8">
      <div className="absolute bottom-0 left-[7px] top-0 w-px bg-[var(--l-edge)]" />
      <div ref={bar} className="absolute bottom-0 left-[7px] top-0 w-px origin-top bg-gradient-to-b from-[var(--l-mint)] via-[var(--l-gold)] to-[var(--l-mint)]" style={{ transform: "scaleY(0)" }} />
      {children}
    </div>
  );
}

export function Counter({ to, suffix = "", className = "" }: { to: number; suffix?: string; className?: string }) {
  const [ref, seen] = useInView<HTMLSpanElement>(0.5);
  const [n, setN] = useState(0);
  useEffect(() => {
    if (!seen) return;
    const instant = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const start = performance.now();
    let raf = 0;
    const tick = (now: number) => {
      const t = instant ? 1 : Math.min(1, (now - start) / 1400);
      setN(Math.round(to * (1 - Math.pow(1 - t, 3))));
      if (t < 1) raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [seen, to]);
  return (
    <span ref={ref} className={className}>
      {n}
      {suffix}
    </span>
  );
}

export function ThemeToggle() {
  const ref = useRef<HTMLButtonElement>(null);
  const flip = () => {
    const root = ref.current?.closest<HTMLElement>(".nw-land");
    if (!root) return;
    const next = root.dataset.theme === "light" ? "dark" : "light";
    root.dataset.theme = next;
    try {
      localStorage.setItem("nw-landing-theme", next);
    } catch {}
  };
  return (
    <button ref={ref} type="button" onClick={flip} aria-label="Switch between light and dark" className="nw-btn nw-btn-glass nw-btn-icon">
      <Sun size={16} className="nw-when-dark" aria-hidden />
      <Moon size={16} className="nw-when-light" aria-hidden />
    </button>
  );
}
