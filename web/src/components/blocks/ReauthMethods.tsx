import { useState, type FormEvent, type ReactNode } from "react";
import { KeyRoundIcon, LockKeyholeIcon, LogInIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { StepUpMethod } from "@/lib/reauth";

export interface ReauthMethodsProps {
  methods: StepUpMethod[];
  /** What a click does, e.g. "Approve", for "Approve with passkey". */
  verb: string;
  /** The method being checked, if any. */
  busy: StepUpMethod | null;
  disabled: boolean;
  /** Tells this password field apart from others on the page. */
  id: string;
  componentIdPrefix: string;
  onPasskey: () => void;
  onSignIn: () => void;
  onPassword: (password: string) => void;
  /** More buttons for the same row. */
  children?: ReactNode;
}

/** A verb may name what it approves, so the label wraps on a phone instead of overflowing. */
const METHOD_BUTTON = "h-auto min-h-7 max-w-full shrink whitespace-normal";

/** The ways to re-authenticate, fastest first: a passkey, an SSO sign-in, the account password. */
export function ReauthMethods({
  methods,
  verb,
  busy,
  disabled,
  id,
  componentIdPrefix,
  onPasskey,
  onSignIn,
  onPassword,
  children,
}: ReauthMethodsProps) {
  const [showPassword, setShowPassword] = useState(false);
  const [password, setPassword] = useState("");
  const hasPasskey = methods.includes("passkey");
  const hasSignIn = methods.includes("oidc");
  const hasPassword = methods.includes("password");

  const submitPassword = (e: FormEvent) => {
    e.preventDefault();
    onPassword(password);
  };

  return (
    <>
      {showPassword && hasPassword && (
        <form onSubmit={submitPassword} className="flex flex-wrap items-center gap-2">
          <label htmlFor={`reauth-password-${id}`} className="sr-only">
            Account password
          </label>
          <Input
            id={`reauth-password-${id}`}
            type="password"
            autoComplete="current-password"
            placeholder="Account password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            disabled={disabled}
            required
            className="h-8 w-56"
          />
          <Button
            type="submit"
            size="sm"
            disabled={disabled || !password}
            componentId={`${componentIdPrefix}_password_submit`}
          >
            {busy === "password" ? "Checking…" : "Confirm"}
          </Button>
        </form>
      )}

      <div className="flex flex-wrap items-center gap-2 pt-1">
        {hasPasskey && (
          <Button
            type="button"
            size="sm"
            disabled={disabled}
            onClick={onPasskey}
            className={METHOD_BUTTON}
            componentId={componentIdPrefix}
          >
            <KeyRoundIcon className="mr-1.5 size-3.5" />
            {busy === "passkey" ? "Waiting for passkey…" : `${verb} with passkey`}
          </Button>
        )}
        {hasSignIn && (
          <Button
            type="button"
            size="sm"
            variant={hasPasskey ? "outline" : "default"}
            disabled={disabled}
            onClick={onSignIn}
            className={METHOD_BUTTON}
            componentId={`${componentIdPrefix}_oidc`}
          >
            <LogInIcon className="mr-1.5 size-3.5" />
            {busy === "oidc" ? "Signing in…" : `${verb} with sign-in`}
          </Button>
        )}
        {hasPassword && !showPassword && (
          <Button
            type="button"
            size="sm"
            variant={hasPasskey || hasSignIn ? "outline" : "default"}
            disabled={disabled}
            onClick={() => setShowPassword(true)}
            className={METHOD_BUTTON}
            componentId={`${componentIdPrefix}_password`}
          >
            <LockKeyholeIcon className="mr-1.5 size-3.5" />
            {verb} with password
          </Button>
        )}
        {children}
      </div>
    </>
  );
}
