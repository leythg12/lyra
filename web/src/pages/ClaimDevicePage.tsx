import { useState, type FormEvent } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { devicesApi } from "@/api/endpoints";
import { keys } from "@/api/hooks";
import { invalidate } from "@/api/query";
import { errorMessage, isApiError } from "@/api/client";
import { PageHeader } from "@/components/layout/AppShell";
import { Button, Card, Field, Icon, Input, useToast } from "@/components/ui";
import { formatClaimCode, isCompleteClaimCode, normalizeClaimCode } from "@/lib/claimCode";

/** /devices/claim?code=XXXX-XXXX — deep link from the QR code shown on the Pi's local UI. */
export default function ClaimDevicePage() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const toast = useToast();
  const [code, setCode] = useState(() => formatClaimCode(params.get("code") ?? ""));
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const fromQr = !!params.get("code");

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!isCompleteClaimCode(code)) { setError("The claim code has 8 characters, like ABCD-1234."); return; }
    setBusy(true);
    try {
      // Sent without the dash (the canonical stored form); see docs/CONTRACT_REQUESTS.md.
      const device = await devicesApi.claim({ claim_code: normalizeClaimCode(code), name: name.trim() || undefined });
      invalidate(keys.devices, keys.stats);
      toast.success(`${device.name} is now linked`, "It starts syncing your library within a few seconds.");
      navigate(`/devices/${encodeURIComponent(device.id)}`, { replace: true });
    } catch (e2) {
      if (isApiError(e2) && e2.status === 404) setError("This code is invalid or has expired. Codes are valid for 30 minutes — refresh http://lyra.local for a new one.");
      else if (isApiError(e2) && e2.status === 409) setError("This device is already linked to an account. Remove it there first, or reset the device.");
      else setError(errorMessage(e2));
    } finally { setBusy(false); }
  };

  return (
    <div className="page-enter claim">
      <PageHeader back={{ to: "/devices", label: "Devices" }} title="Add a LYRA device"
        subtitle={fromQr ? "Code from your device's QR code — confirm to link it." : "Enter the code shown at http://lyra.local on your network."} />
      <Card className="claim__card">
        <form className="stack gap-5" onSubmit={submit} noValidate>
          <ol className="claim__steps t-small t-muted">
            <li>Power on your LYRA player and connect it to the network.</li>
            <li>Open <span className="t-mono">http://lyra.local</span> (or scan the QR code on it).</li>
            <li>Enter the 8-character claim code below.</li>
          </ol>
          {error && <div className="form-error" role="alert"><Icon name="alert" size={16} /><span>{error}</span></div>}
          <Field label="Claim code" hint="Letters and numbers; O/0 and I/1 are treated the same.">
            <Input className="code-input" value={code} placeholder="XXXX-XXXX" autoComplete="one-time-code" autoCapitalize="characters" spellCheck={false}
              inputMode="text" maxLength={9} onChange={(e) => setCode(formatClaimCode(e.target.value))} autoFocus={!fromQr} />
          </Field>
          <Field label="Device name" hint="Optional — e.g. Living room"><Input value={name} onChange={(e) => setName(e.target.value)} maxLength={60} /></Field>
          <Button type="submit" variant="primary" size="lg" block loading={busy} disabled={!isCompleteClaimCode(code)}>Link device</Button>
        </form>
      </Card>
    </div>
  );
}
