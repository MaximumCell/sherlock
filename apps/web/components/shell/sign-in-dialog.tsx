"use client";

import { Mail } from "lucide-react";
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
import type { SignInOutcome } from "@/lib/data/types";
import { validateTarget } from "@/lib/validation";
import { BrandMark } from "./nav";

export function SignInDialog({
  open,
  onOpenChange,
  reason = null,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Why sign-in was asked for (e.g. a search needs an account), shown above the options. */
  reason?: string | null;
}) {
  const { ds } = useData();
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<"email" | null>(null);
  const [sent, setSent] = useState(false);

  const run = async (kind: "email", action: () => Promise<SignInOutcome>) => {
    setPending(kind);
    setError(null);
    try {
      const outcome = await action();
      if (outcome === "email_sent") setSent(true);
      if (outcome === "signed_in") {
        toast.success("Signed in", { description: "You can run searches now." });
        onOpenChange(false);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed.");
    } finally {
      setPending(null);
    }
  };

  const redirectTo = () => window.location.href;

  const submitEmail = (event: FormEvent) => {
    event.preventDefault();
    const result = validateTarget("email", email);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    void run("email", () => ds.signInWithEmail(result.value, redirectTo()));
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <BrandMark className="mb-2 h-8 w-8 text-foreground" />
          <DialogTitle>Sign in</DialogTitle>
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
        {sent ? (
          <p role="status" className="animate-fade-in rounded-md border border-success/30 bg-success/10 p-3 text-sm">
            Check your inbox: we sent a sign-in link to <span className="font-mono">{email}</span>.
          </p>
        ) : (
          <div className="space-y-4">
            <form onSubmit={submitEmail} className="space-y-2" noValidate>
              <Label htmlFor="sign-in-email">Email magic link</Label>
              <div className="flex gap-2">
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
                <Button type="submit" disabled={pending !== null}>
                  <Mail aria-hidden />
                  {pending === "email" ? "Sending…" : "Send link"}
                </Button>
              </div>
            </form>
            {error ? (
              <p id="sign-in-error" role="alert" className="text-sm text-danger">
                {error}
              </p>
            ) : null}
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
