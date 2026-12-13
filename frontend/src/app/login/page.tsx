"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/api";
import { isNewUiEnabled } from "@/lib/flags";
import { useAuthStore } from "@/lib/store";
import { useHydrated } from "@/lib/useHydrated";

function destinationFor(user: { must_change_password?: boolean } | null): string {
  return user?.must_change_password ? "/change-password" : isNewUiEnabled() ? "/app" : "/dashboard";
}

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
      let result;
      if (isSignup) {
        result = await api.signup(username, password, name, orgName);
      } else {
        result = await api.login(username, password);
      }
      api.setToken(result.token);
      setAuth(result.token, result.user);
      router.push(destinationFor(result.user));
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setLoading(false);
    }
  };

  if (hydrated && token) return null;

  return (
    <div className="min-h-dvh flex items-center justify-center bg-[var(--tk-11)] px-4 relative overflow-hidden">
      <div
        className="pointer-events-none absolute -top-40 left-1/2 -translate-x-1/2 w-[600px] h-[400px] rounded-full opacity-20 blur-3xl"
        style={{ background: "radial-gradient(circle, #1E90FF 0%, transparent 70%)" }}
      />
      <div className="w-full max-w-sm p-6 sm:p-8 bg-[var(--tk-16)] rounded-xl border border-[var(--tk-14)] shadow-2xl relative">
        <h1 className="text-3xl font-bold text-center mb-2 font-heading tracking-tight">
          <span className="text-[var(--tk-5)]">N</span>IGHTWATCH
        </h1>
        <p className="text-sm text-[var(--tk-13)] text-center mb-8">
          Your cameras, watched by AI — day and night.
        </p>

        <form onSubmit={handleSubmit} className="space-y-4">
          {isSignup && (
            <>
              <input
                type="text"
                placeholder="Your name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                className="w-full px-3.5 py-3 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
                required
              />
              <input
                type="text"
                placeholder="Organization name"
                value={orgName}
                onChange={(e) => setOrgName(e.target.value)}
                className="w-full px-3.5 py-3 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
                required
              />
            </>
          )}
          <input
            type="text"
            placeholder="Username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoComplete="username"
            className="w-full px-3.5 py-3 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
            required
          />
          <input
            type="password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full px-3.5 py-3 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
            required
          />

          {error && <p className="text-sm text-red-400">{error}</p>}

          <button
            type="submit"
            disabled={loading}
            className="glass-btn w-full py-3 bg-[var(--tk-5)]/80 text-white rounded-md text-sm font-semibold hover:bg-[var(--tk-15)] disabled:opacity-50 glow-accent-hover transition-colors"
          >
            {loading ? "Signing in…" : isSignup ? "Create Account" : "Sign In"}
          </button>
        </form>

        <button
          onClick={() => setIsSignup(!isSignup)}
          className="w-full mt-4 text-xs text-[var(--tk-12)] hover:text-[var(--tk-13)] transition-colors"
        >
          {isSignup ? "Already have an account? Sign in" : "Need an account? Sign up"}
        </button>
      </div>
    </div>
  );
}
