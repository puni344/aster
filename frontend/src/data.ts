export interface Visit {
  revision?: number;
  previous_start?: string;
  reference: string;
  status: "Confirmed" | "Cancelled";
  phone: string;
  start: string;
  slot_id?: string;
  clinic_id?: string;
  doctor_id?: string;
  name: string;
  specialty: string;
}

export interface ClinicInfo {
  id: string;
  name: string;
  timezone: string;
}

export interface PrincipalInfo {
  authenticated: boolean;
  auth_mode?: string;
  subject?: string;
  display_name?: string;
  role: string;
  canonical_role?: string;
  permissions: string[];
  clinic_id: string;
  doctor_id?: string | null;
  phones?: string[];
  jti?: string;
}

export interface AuditEntry {
  id: number;
  created: string;
  clinic_id: string;
  actor_subject: string;
  actor_role: string;
  action: string;
  resource_ref: string | null;
  outcome: string;
  detail: string;
}

export interface RbacMatrix {
  roles: string[];
  aliases: Record<string, string>;
  permissions: Record<string, string[]>;
  isolation: Record<string, string>;
}

export function csrfHeaders(): Record<string, string> {
  if (typeof document === "undefined") return {};
  const match = document.cookie
    .split("; ")
    .find((row) => row.startsWith("aster_csrf="));
  if (!match) return {};
  const token = decodeURIComponent(match.split("=").slice(1).join("="));
  return token ? { "X-CSRF-Token": token } : {};
}

export function acceptReceipt(seen: Map<string, number>, receipt: Pick<Visit, "reference" | "revision">) {
  if (receipt.revision === undefined) return true;
  const last = seen.get(receipt.reference) ?? -1;
  if (receipt.revision <= last) return false;
  seen.set(receipt.reference, receipt.revision);
  return true;
}
export type CallEvent =
  | { type: "tool-start" }
  | { type: "tool-end"; receipt?: Visit | null }
  | { type: "assistant-final"; text: string; interrupted: boolean }
  | { type: "identity"; masked: string | null }
  | {
      type: "provider-error";
      provider?: "Gemini" | "ElevenLabs" | "Voice service";
      reason?: "quota" | "credentials" | "unavailable";
    };

export interface Doctor {
  id: string;
  name: string;
  specialty: string;
  duration: number;
  slots: { id: string; start: string; status: string }[];
}
export interface Snapshot {
  date: string;
  today: string;
  clinic_id?: string;
  revision: number;
  missing: string[];
  appointments: Visit[];
  doctors: Doctor[];
}
export const time = (value: string) =>
  new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
export const dateLabel = (value: string, full = false) =>
  new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata",
    weekday: full ? "long" : undefined,
    day: "numeric",
    month: full ? "long" : "short",
  }).format(new Date(value.length === 10 ? value + "T12:00:00+05:30" : value));
export function shift(value: string, days: number) {
  const d = new Date(value + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}
export function clinicDay() {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}
