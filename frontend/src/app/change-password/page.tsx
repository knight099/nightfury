"use client";

import { useState, useEffect } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/api";
import { useAuthStore } from "@/lib/store";

export default function ChangePasswordPage() {
  const router = useRouter();
  const { token, user, setAuth } = useAuthStore();
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!token || !user) {
      router.replace("/login");
    } else if (!user.must_change_password) {
      router.replace("/dashboard");
    }
  }, [token, user, router]);

  if (!token || !user || !user.must_change_password) {
    return null;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");

    if (newPassword.length < 8) {
      setError("Password must be at least 8 characters");
      return;
    }

    if (newPassword !== confirmPassword) {
      setError("Passwords do not match");
      return;
    }

    setLoading(true);
    try {
      api.setToken(token);
      await api.changePassword(newPassword);
      setAuth(token, { ...user, must_change_password: false });
      router.push("/dashboard");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to change password");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center bg-[var(--tk-11)]">
      <div className="w-full max-w-sm p-8 bg-[var(--tk-16)] rounded-lg border border-[var(--tk-14)]">
        <h1 className="text-2xl font-bold text-center mb-2">
          <span className="text-[var(--tk-5)]">N</span>IGHTWATCH
        </h1>
        <p className="text-sm text-[var(--tk-19)] text-center mb-2">
          Password Change Required
        </p>
        <p className="text-xs text-[var(--tk-12)] text-center mb-6">
          Your account has a one-time password. Please set a new password to continue.
        </p>

        <form onSubmit={handleSubmit} className="space-y-4">
          <input
            type="password"
            placeholder="New password"
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            className="w-full px-3 py-2 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
            required
            minLength={8}
          />
          <input
            type="password"
            placeholder="Confirm new password"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            className="w-full px-3 py-2 bg-[var(--tk-17)] border border-[var(--tk-14)] rounded-md text-sm text-[var(--tk-1)] placeholder-[var(--tk-12)] focus:outline-none focus:border-[var(--tk-5)]"
            required
            minLength={8}
          />

          {error && <p className="text-sm text-red-400">{error}</p>}

          <button
            type="submit"
            disabled={loading}
            className="glass-btn w-full py-2 bg-[var(--tk-5)]/80 text-white rounded-md text-sm font-medium hover:bg-[var(--tk-15)] disabled:opacity-50 transition-colors"
          >
            {loading ? "..." : "Set New Password"}
          </button>
        </form>
      </div>
    </div>
  );
}
