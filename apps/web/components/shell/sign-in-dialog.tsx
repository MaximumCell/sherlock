"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Eye, EyeOff, LogIn, UserPlus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { toast } from "sonner";
import { useData } from "@/components/providers/data-provider";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { GatewayError } from "@/lib/data/gateway";
import { validateTarget } from "@/lib/validation";
import { BrandMark } from "./nav";

type Mode = "sign-in" | "sign-up";

const MIN_PASSWORD = 8;
const MAX_PASSWORD = 128;

/** The server's own message when it sent one; otherwise a plain fallback (offline, odd answer). */
function errorText(err: unknown, mode: Mode): string {
  if (err instanceof GatewayError && err.detail) return err.detail;
  return mode === "sign-up"
    ? "Could not create the account. Check your connection and try again."
    : "Could not sign in. Check your connection and try again.";
}

export function SignInDialog({
  open,
  onOpenChange,
  reason = null,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Why sign-in was asked for (e.g. a search needs an account), shown above the form. */
  reason?: string | null;
}) {
  const { ds } = useData();
  const queryClient = useQueryClient();
  const [mode, setMode] = useState<Mode>("sign-in");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const signingUp = mode === "sign-up";

  const switchMode = () => {
    setMode(signingUp ? "sign-in" : "sign-up");
    setError(null);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (pending) return;
    const target = validateTarget("email", email);
    if (!target.ok) {
      setError(target.error);
      return;
    }
    if (signingUp && (password.length < MIN_PASSWORD || password.length > MAX_PASSWORD)) {
      setError(`Choose a password of ${MIN_PASSWORD} to ${MAX_PASSWORD} characters.`);
      return;
    }
    if (!password) {
      setError("Enter your password.");
      return;
    }
    setPending(true);
    setError(null);
    try {
      await (signingUp ? ds.signUp(target.value, password) : ds.signIn(target.value, password));
      setPassword("");
      setShowPassword(false);
      // the session changed (and any guest cases moved): readers refetch, and a search that asked
      // for sign-in resumes from the session change itself
      void queryClient.invalidateQueries();
      toast.success(signingUp ? "Account created" : "Signed in", {
        description: "You can run searches now.",
      });
      onOpenChange(false);
    } catch (err) {
      setError(errorText(err, mode));
    } finally {
      setPending(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <BrandMark className="mb-2 h-8 w-8 text-foreground" />
          <DialogTitle>{signingUp ? "Create an account" : "Sign in"}</DialogTitle>
          <DialogDescription>
            {ds.searchNeedsAccount
              ? "Searches need a free account. Signing in keeps the cases from this browser. The demo needs no account."
              : "A guest session is enough for most scans. Signing in upgrades this session, keeps your cases, and enables name search."}
          </DialogDescription>
        </DialogHeader>
        {reason ? (
          <p role="status" className="rounded-md border border-accent/30 bg-accent/[0.08] p-3 text-sm">
            {reason}
          </p>
        ) : null}
        <form onSubmit={submit} className="space-y-4" noValidate>
          <div className="space-y-2">
            <Label htmlFor="sign-in-email">Email</Label>
            <Input
              id="sign-in-email"
              type="email"
              autoComplete="email"
              placeholder="you@example.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? "sign-in-error" : undefined}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="sign-in-password">Password</Label>
            <div className="relative">
              <Input
                id="sign-in-password"
                type={showPassword ? "text" : "password"}
                autoComplete={signingUp ? "new-password" : "current-password"}
                className="pr-10"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                aria-invalid={error ? true : undefined}
                aria-describedby={error ? "sign-in-error" : signingUp ? "sign-in-password-hint" : undefined}
              />
              <button
                type="button"
                onClick={() => setShowPassword((v) => !v)}
                aria-label={showPassword ? "Hide password" : "Show password"}
                aria-pressed={showPassword}
                className="absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-md text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
              >
                {showPassword ? <EyeOff className="h-4 w-4" aria-hidden /> : <Eye className="h-4 w-4" aria-hidden />}
              </button>
            </div>
            {signingUp ? (
              <p id="sign-in-password-hint" className="text-xs text-muted-foreground">
                At least {MIN_PASSWORD} characters.
              </p>
            ) : null}
          </div>
          {error ? (
            <p id="sign-in-error" role="alert" className="text-sm text-danger">
              {error}
            </p>
          ) : null}
          <Button type="submit" className="w-full" disabled={pending}>
            {signingUp ? <UserPlus aria-hidden /> : <LogIn aria-hidden />}
            {pending
              ? signingUp
                ? "Creating account…"
                : "Signing in…"
              : signingUp
                ? "Create account"
                : "Sign in"}
          </Button>
        </form>
        <p className="text-center text-sm text-muted-foreground">
          {signingUp ? "Already have an account? " : "New here? "}
          <button
            type="button"
            onClick={switchMode}
            disabled={pending}
            className="font-medium text-foreground underline underline-offset-4 hover:text-accent disabled:opacity-50"
          >
            {signingUp ? "Sign in" : "Create an account"}
          </button>
        </p>
      </DialogContent>
    </Dialog>
  );
}
