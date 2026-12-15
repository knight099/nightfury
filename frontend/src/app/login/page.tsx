"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Aperture, ArrowLeft, ArrowRight, Check, Loader2 } from "lucide-react";
import { api } from "@/lib/api";
import { isNewUiEnabled } from "@/lib/flags";
import { useAuthStore } from "@/lib/store";
import { useHydrated } from "@/lib/useHydrated";
import { SceneLoader } from "@/components/landing/SceneLoader";
import { Reveal, SplitWords } from "@/components/landing/Motion";
import { ThemeToggle } from "@/components/shared/ThemeToggle";

/**
 * Sign in / create account, in the landing page's look: the same night
 * scene behind, glass panels, gold glass buttons, charcoal or white theme.
 */

function destinationFor(user: { must_change_password?: boolean } | null): string {
  return user?.must_change_password ? "/change-password" : isNewUiEnabled() ? "/app" : "/dashboard";
}

const POINTS = [
  "Every camera watched all night, no screens to stare at",
  "The right person messaged with a photo, then escalated if nobody answers",
  "Nothing to open on your firewall",
];

export default function LoginPage() {
  const router = useRouter();
  const { setAuth, token, user } = useAuthStore();
  const hydrated = useHydrated();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [isSignup, setIsSignup] = useState(false);
  const [name, setName] = useState("");
  const [orgName, setOrgName] = useState("");

  useEffect(() => {
    if (!hydrated || !token) return;
    api.setToken(token);
    router.replace(destinationFor(user));
  }, [hydrated, token, user, router]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const result = isSignup
        ? await api.signup(username, password, name, orgName)
        : await api.login(username, password);
      api.setToken(result.token);
      setAuth(result.token, result.user);
      router.push(destinationFor(result.user));
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : isSignup ? "Sign up failed" : "Login failed");
    } finally {
      setLoading(false);
    }
  };

  const setMode = (signup: boolean) => {
    setIsSignup(signup);
    setError("");
  };

  if (hydrated && token) return null;

  return (
    <div className="nw-land relative min-h-dvh overflow-hidden bg-[var(--l-bg)] text-[var(--l-fg)] font-sans antialiased">
      <SceneLoader />
      <div aria-hidden className="nw-scrim pointer-events-none fixed inset-0 z-0 hidden lg:block" />
      <div className="relative z-10 flex min-h-dvh flex-col">
        <header className="nw-glass border-b" style={{ borderColor: "var(--l-edge)" }}>
          <div className="mx-auto flex h-16 max-w-[1120px] items-center justify-between px-6">
            <Link href="/" aria-label="Nightwatch home" className="inline-flex items-center gap-2.5 font-heading text-[19px] font-bold tracking-[-0.03em]">
              <Aperture size={22} style={{ color: "var(--l-gold)" }} aria-hidden />
              Nightwatch
            </Link>
            <nav className="flex items-center gap-4 text-[14px]" style={{ color: "var(--l-quiet)" }}>
              <Link href="/" className="lp-btn lp-btn-glass lp-btn-sm">
                <ArrowLeft size={14} aria-hidden /> Home
              </Link>
              <ThemeToggle />
            </nav>
          </div>
        </header>

        <main className="mx-auto grid w-full max-w-[1120px] flex-1 items-center gap-14 px-6 py-14 lg:grid-cols-[1.1fr_0.9fr]">
          <div className="hidden lg:block">
            <Reveal>
              <p className="mb-6 inline-flex items-center gap-2 rounded-full border px-3 py-1 font-mono text-[12px]" style={{ borderColor: "var(--l-line)", color: "var(--l-mint)" }}>
                <span className="relative flex h-2 w-2">
                  <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[var(--l-mint)] opacity-60" />
                  <span className="relative inline-flex h-2 w-2 rounded-full bg-[var(--l-mint)]" />
                </span>
                on watch · every camera, all night
              </p>
            </Reveal>
            <h1 className="font-heading text-[48px] font-bold leading-[1.05] tracking-[-0.035em]">
              <SplitWords text={isSignup ? "Put your cameras" : "Welcome back to the"} />
              <SplitWords text={isSignup ? "on watch." : "night shift."} className="nw-shimmer" />
            </h1>
            <Reveal delay={300}>
              <ul className="mt-8 space-y-3.5">
                {POINTS.map((p) => (
                  <li key={p} className="flex gap-3 text-[15.5px] leading-[1.55]" style={{ color: "var(--l-body)" }}>
                    <Check size={17} className="mt-[3px] shrink-0" style={{ color: "var(--l-mint)" }} aria-hidden />
                    {p}
                  </li>
                ))}
              </ul>
            </Reveal>
          </div>

          <Reveal from="zoom" delay={150}>
            <div className="mx-auto w-full max-w-[420px] lg:ml-auto lg:mr-0">
              <div className="nw-glass lp-card p-7 sm:p-8">
                <h2 className="font-heading text-[26px] font-bold tracking-[-0.03em]">
                  {isSignup ? "Create your account" : "Sign in"}
                </h2>
                <p className="mt-1.5 text-[14px]" style={{ color: "var(--l-quiet)" }}>
                  {isSignup ? "Set up your organisation in under a minute." : "Your cameras, watched by AI, day and night."}
                </p>

                <div className="lp-seg mt-6" role="tablist" data-mode={isSignup ? "signup" : "signin"}>
                  <span aria-hidden className="lp-seg-thumb" />
                  <button type="button" role="tab" aria-selected={!isSignup} onClick={() => setMode(false)}>Sign in</button>
                  <button type="button" role="tab" aria-selected={isSignup} onClick={() => setMode(true)}>Sign up</button>
                </div>

                <form onSubmit={handleSubmit} className="mt-6 space-y-3.5">
                  <div className="lp-extra" data-open={isSignup} aria-hidden={!isSignup}>
                    <div className="space-y-3.5">
                      <input
                        type="text"
                        placeholder="Your name"
                        aria-label="Your name"
                        value={name}
                        onChange={(e) => setName(e.target.value)}
                        autoComplete="name"
                        className="lp-field"
                        required={isSignup}
                        tabIndex={isSignup ? 0 : -1}
                      />
                      <input
                        type="text"
                        placeholder="Organisation name"
                        aria-label="Organisation name"
                        value={orgName}
                        onChange={(e) => setOrgName(e.target.value)}
                        autoComplete="organization"
                        className="lp-field"
                        required={isSignup}
                        tabIndex={isSignup ? 0 : -1}
                      />
                    </div>
                  </div>
                  <input
                    type="text"
                    placeholder="Username"
                    aria-label="Username"
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    autoComplete="username"
                    className="lp-field"
                    required
                  />
                  <input
                    type="password"
                    placeholder="Password"
                    aria-label="Password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    autoComplete={isSignup ? "new-password" : "current-password"}
                    className="lp-field"
                    required
                  />

                  {error && (
                    <p role="alert" className="text-[13.5px]" style={{ color: "var(--l-danger)" }}>
                      {error}
                    </p>
                  )}

                  <button type="submit" disabled={loading} className="lp-btn lp-btn-gold mt-2 w-full justify-center py-3 disabled:opacity-60">
                    {loading ? (
                      <>
                        <Loader2 size={16} className="animate-spin" aria-hidden />
                        {isSignup ? "Creating account…" : "Signing in…"}
                      </>
                    ) : (
                      <>
                        {isSignup ? "Create account" : "Sign in"} <ArrowRight size={16} aria-hidden />
                      </>
                    )}
                  </button>
                </form>

                <p className="mt-6 text-center text-[13px]" style={{ color: "var(--l-dim)" }}>
                  {isSignup ? "Already have an account? " : "New to Nightwatch? "}
                  <button type="button" onClick={() => setMode(!isSignup)} className="font-semibold hover:underline" style={{ color: "var(--l-gold)" }}>
                    {isSignup ? "Sign in" : "Create an account"}
                  </button>
                </p>
              </div>
            </div>
          </Reveal>
        </main>
      </div>
    </div>
  );
}
