import {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { createRoot } from "react-dom/client";
import {
  Asterisk,
  CalendarDays,
  CalendarCheck2,
  ChevronLeft,
  ChevronRight,
  ClipboardList,
  LayoutDashboard,
  Lock,
  LogOut,
  Phone,
  ShieldCheck,
  Stethoscope,
  Clock3,
  UserCheck,
} from "lucide-react";
const Call = lazy(() => import("./Call").then((m) => ({ default: m.Call })));
import {
  clinicDay,
  csrfHeaders,
  dateLabel,
  shift,
  time,
  type AuditEntry,
  type ClinicInfo,
  type PrincipalInfo,
  type RbacMatrix,
  type Snapshot,
  type Visit,
} from "./data";
import "./style.css";

const pages = ["Reception", "Doctors", "Appointments", "Audit"] as const;
const icons = [LayoutDashboard, Stethoscope, CalendarCheck2, ShieldCheck];

const DEMO_ROLES = [
  {
    account_id: "patient-demo",
    role: "patient",
    label: "Patient (Main Clinic)",
    hint: "Own visits & booking only",
  },
  {
    account_id: "patient-north",
    role: "patient",
    label: "Patient (North Wing)",
    hint: "Isolated clinic-north scope",
  },
  {
    account_id: "receptionist-demo",
    role: "receptionist",
    label: "Receptionist (Main)",
    hint: "Clinic scheduling & voice desk",
  },
  {
    account_id: "doctor-asha",
    role: "doctor",
    label: "Doctor (Dr Asha Menon)",
    hint: "Assigned schedule (read-only)",
  },
  {
    account_id: "clinic-admin-demo",
    role: "clinic_admin",
    label: "Clinic Admin (Main)",
    hint: "Clinic audit, revoke & schedule",
  },
  {
    account_id: "platform-admin-demo",
    role: "platform_admin",
    label: "Platform Admin",
    hint: "Cross-clinic ops & global audit",
  },
] as const;

interface SlotTarget {
  slotId: string;
  doctorName: string;
  specialty: string;
  start: string;
}

function makeRequestId(prefix: string) {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

function extractErrorMessage(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== "object") return fallback;
  const obj = payload as Record<string, unknown>;
  if (typeof obj.detail === "string") return obj.detail;
  if (obj.detail && typeof obj.detail === "object") {
    const det = obj.detail as Record<string, unknown>;
    if (typeof det.error === "string") {
      return det.instruction ? `${det.error}: ${String(det.instruction)}` : det.error;
    }
  }
  return fallback;
}

function App() {
  const [page, setPage] = useState<(typeof pages)[number]>("Reception"),
    [day, setDay] = useState(() => clinicDay()),
    [clinicId, setClinicId] = useState("clinic-default"),
    [clinics, setClinics] = useState<ClinicInfo[]>([
      { id: "clinic-default", name: "Aster Main Clinic", timezone: "Asia/Kolkata" },
      { id: "clinic-north", name: "Aster North Wing", timezone: "Asia/Kolkata" },
    ]);
  const [principal, setPrincipal] = useState<PrincipalInfo | null>(null),
    [authOpen, setAuthOpen] = useState(false),
    [selectedAccount, setSelectedAccount] = useState("receptionist-demo"),
    [loginPhone, setLoginPhone] = useState("+919876543210"),
    [loginPasscode, setLoginPasscode] = useState(""),
    [authBusy, setAuthBusy] = useState(false),
    [authError, setAuthError] = useState("");

  const [state, setState] = useState<Snapshot>(),
    [filter, setFilter] = useState("All specialties"),
    [statusFilter, setStatusFilter] = useState<"All" | "Confirmed" | "Cancelled">("All"),
    [call, setCall] = useState(false);
  const [error, setError] = useState(""),
    [online, setOnline] = useState(false),
    [highlight, setHighlight] = useState({ reference: "", id: 0 });
  const [lastReceipt, setLastReceipt] = useState<Visit | null>(null);

  const [bookTarget, setBookTarget] = useState<SlotTarget | null>(null),
    [bookPhone, setBookPhone] = useState("+919876543210"),
    [bookAdditional, setBookAdditional] = useState(false),
    [actionBusy, setActionBusy] = useState(false),
    [actionError, setActionError] = useState("");

  const [rescheduleVisit, setRescheduleVisit] = useState<Visit | null>(null),
    [rescheduleSlot, setRescheduleSlot] = useState(""),
    [cancelVisit, setCancelVisit] = useState<Visit | null>(null),
    [cancelPhone, setCancelPhone] = useState("");

  const [rbacMatrix, setRbacMatrix] = useState<RbacMatrix | null>(null),
    [auditLogs, setAuditLogs] = useState<AuditEntry[]>([]),
    [auditMessage, setAuditMessage] = useState(""),
    [metricsSummary, setMetricsSummary] = useState<Record<string, unknown> | null>(null),
    [revokeJti, setRevokeJti] = useState(""),
    [revokeStatus, setRevokeStatus] = useState("");

  const request = useRef(0),
    first = useRef(true),
    revision = useRef(0);

  const loadSessionContext = useCallback(async () => {
    try {
      const meRes = await fetch("/api/auth/me");
      if (meRes.ok) {
        const me = (await meRes.json()) as PrincipalInfo;
        setPrincipal(me);
        if (me.authenticated && me.clinic_id) {
          setClinicId((prev) => (me.canonical_role === "platform_admin" ? prev : me.clinic_id));
        }
      } else if (meRes.status === 401) {
        setPrincipal({
          authenticated: false,
          auth_mode: "enforced",
          role: "unauthenticated",
          permissions: [],
          clinic_id: "clinic-default",
        });
      }
      const clRes = await fetch("/api/clinics");
      if (clRes.ok) {
        const clData = (await clRes.json()) as { clinics?: ClinicInfo[] };
        if (clData.clinics?.length) setClinics(clData.clinics);
      }
    } catch {
      /* Preserve usable default state when probing optional session metadata */
    }
  }, []);

  useEffect(() => {
    void loadSessionContext();
  }, [loadSessionContext]);

  const refresh = useCallback(async () => {
    const id = ++request.current;
    try {
      const url =
        clinicId === "clinic-default"
          ? "/api/dashboard?day=" + encodeURIComponent(day)
          : `/api/dashboard?day=${encodeURIComponent(day)}&clinic_id=${encodeURIComponent(clinicId)}`;
      const r = await fetch(url);
      if (r.status === 401) {
        if (id === request.current) {
          setError("Authentication required to view clinic schedule.");
          setAuthOpen(true);
        }
        return;
      }
      if (!r.ok) throw Error();
      const data: Snapshot = await r.json();
      if (id !== request.current) return;
      if (first.current) {
        first.current = false;
        if (
          data.today === day &&
          !data.doctors.some((d) => d.slots.some((s) => s.status === "Open"))
        ) {
          setDay(shift(day, 1));
          return;
        }
      }
      revision.current = data.revision;
      setState(data);
      setError("");
    } catch {
      if (id === request.current)
        setError("The clinic schedule could not be loaded.");
    }
  }, [day, clinicId]);

  useEffect(() => {
    void refresh();
    return () => {
      request.current++;
    };
  }, [refresh]);

  useEffect(() => {
    const evUrl =
      clinicId === "clinic-default"
        ? "/api/events?after=" + revision.current
        : `/api/events?after=${revision.current}&clinic_id=${encodeURIComponent(clinicId)}`;
    const stream = new EventSource(evUrl);
    stream.onopen = () => {
      setOnline(true);
      void refresh();
    };
    stream.onerror = () => setOnline(false);
    stream.onmessage = (e) => {
      const change = JSON.parse(e.data);
      if (change.id <= revision.current) return;
      setHighlight({ reference: change.reference, id: change.id });
      void refresh();
    };
    const focus = () => void refresh();
    window.addEventListener("focus", focus);
    const clock = setInterval(focus, 60000);
    return () => {
      stream.close();
      clearInterval(clock);
      window.removeEventListener("focus", focus);
    };
  }, [refresh, clinicId]);

  const loadGovernance = useCallback(async () => {
    setAuditMessage("");
    try {
      const mRes = await fetch("/api/rbac/matrix");
      if (mRes.ok) setRbacMatrix((await mRes.json()) as RbacMatrix);
    } catch {
      /* ignore */
    }
    try {
      const metRes = await fetch("/api/metrics");
      if (metRes.ok) setMetricsSummary((await metRes.json()) as Record<string, unknown>);
    } catch {
      /* ignore */
    }
    try {
      const aRes = await fetch(
        `/api/audit?clinic_id=${encodeURIComponent(clinicId)}&limit=50`,
      );
      if (aRes.ok) {
        const data = (await aRes.json()) as { logs: AuditEntry[] };
        setAuditLogs(data.logs || []);
      } else {
        setAuditLogs([]);
        const body = await aRes.json().catch(() => ({}));
        setAuditMessage(
          extractErrorMessage(
            body,
            aRes.status === 401
              ? "Sign in as Clinic Admin or Platform Admin to inspect clinic audit logs."
              : "Audit log access denied for the current role.",
          ),
        );
      }
    } catch {
      setAuditMessage("Audit endpoint unavailable.");
    }
  }, [clinicId]);

  useEffect(() => {
    if (page === "Audit") {
      void loadGovernance();
    }
  }, [page, loadGovernance, principal]);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setAuthBusy(true);
    setAuthError("");
    try {
      const chosen = DEMO_ROLES.find((d) => d.account_id === selectedAccount);
      const body: Record<string, unknown> = {
        account_id: selectedAccount,
        clinic_id: chosen?.role === "patient" && chosen.account_id === "patient-north" ? "clinic-north" : clinicId,
      };
      if (chosen?.role === "patient" && loginPhone.trim()) body.phone = loginPhone.trim();
      if (loginPasscode.trim()) body.passcode = loginPasscode.trim();
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw Error(extractErrorMessage(err, "Login failed"));
      }
      const data = await res.json();
      setPrincipal({
        authenticated: true,
        ...data.principal,
      });
      if (data.principal?.clinic_id && data.principal.canonical_role !== "platform_admin") {
        setClinicId(data.principal.clinic_id);
      }
      setAuthOpen(false);
      setLoginPasscode("");
      await loadSessionContext();
      await refresh();
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "Authentication failed");
    } finally {
      setAuthBusy(false);
    }
  }

  async function handleLogout() {
    await fetch("/api/auth/logout", {
      method: "POST",
      headers: csrfHeaders(),
    }).catch(() => {});
    setPrincipal(null);
    await loadSessionContext();
    await refresh();
  }

  async function handleBookSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!bookTarget) return;
    setActionBusy(true);
    setActionError("");
    try {
      const res = await fetch("/api/appointments", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...csrfHeaders() },
        body: JSON.stringify({
          slot_id: bookTarget.slotId,
          phone: bookPhone.trim(),
          clinic_id: clinicId,
          request_id: makeRequestId("ui-book"),
          additional: bookAdditional,
        }),
      });
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw Error(extractErrorMessage(payload, "Booking failed"));
      if (payload.receipt) setLastReceipt(payload.receipt as Visit);
      setBookTarget(null);
      setBookAdditional(false);
      await refresh();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Booking failed");
    } finally {
      setActionBusy(false);
    }
  }

  async function handleRescheduleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!rescheduleVisit || !rescheduleSlot) return;
    setActionBusy(true);
    setActionError("");
    try {
      const res = await fetch(
        `/api/appointments/${encodeURIComponent(rescheduleVisit.reference)}/reschedule`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", ...csrfHeaders() },
          body: JSON.stringify({
            slot_id: rescheduleSlot,
            clinic_id: rescheduleVisit.clinic_id || clinicId,
            request_id: makeRequestId("ui-move"),
            source_slot_id: rescheduleVisit.slot_id,
          }),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw Error(extractErrorMessage(payload, "Reschedule failed"));
      if (payload.receipt) setLastReceipt(payload.receipt as Visit);
      setRescheduleVisit(null);
      await refresh();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Reschedule failed");
    } finally {
      setActionBusy(false);
    }
  }

  async function handleCancelSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!cancelVisit) return;
    setActionBusy(true);
    setActionError("");
    try {
      const bodyPayload: Record<string, unknown> = {
        clinic_id: cancelVisit.clinic_id || clinicId,
        request_id: makeRequestId("ui-cancel"),
      };
      if (cancelPhone.trim()) bodyPayload.phone = cancelPhone.trim();
      const res = await fetch(
        `/api/appointments/${encodeURIComponent(cancelVisit.reference)}/cancel`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", ...csrfHeaders() },
          body: JSON.stringify(bodyPayload),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw Error(extractErrorMessage(payload, "Cancellation failed"));
      if (payload.receipt) setLastReceipt(payload.receipt as Visit);
      setCancelVisit(null);
      setCancelPhone("");
      await refresh();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "Cancellation failed");
    } finally {
      setActionBusy(false);
    }
  }

  async function handleRevokeSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!revokeJti.trim()) return;
    setRevokeStatus("");
    try {
      const res = await fetch("/api/auth/revoke", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...csrfHeaders() },
        body: JSON.stringify({ jti: revokeJti.trim() }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw Error(extractErrorMessage(data, "Revocation denied"));
      setRevokeStatus(`Revoked token JTI ${String(data.jti)}.`);
      setRevokeJti("");
      await loadGovernance();
    } catch (err) {
      setRevokeStatus(err instanceof Error ? err.message : "Revocation failed");
    }
  }

  const doctors = state?.doctors ?? [],
    visits = state?.appointments ?? [],
    shown = doctors.filter(
      (d) => filter === "All specialties" || d.specialty === filter,
    );
  const canMutateAppointments =
    !principal?.authenticated || principal.canonical_role !== "doctor";
  const openSlotOptions = doctors.flatMap((d) =>
    d.slots
      .filter((s) => s.status === "Open")
      .map((s) => ({ slotId: s.id, label: `${d.name} · ${time(s.start)} (${d.specialty})` })),
  );
  const register =
    page === "Reception"
      ? visits.filter(
          (v) => v.start.startsWith(day) && v.status === "Confirmed",
        )
      : visits.filter((v) => statusFilter === "All" || v.status === statusFilter);
  const open = doctors.reduce(
    (n, d) => n + d.slots.filter((s) => s.status === "Open").length,
    0,
  );
  const booked = visits.filter(
    (v) => v.start.startsWith(day) && v.status === "Confirmed",
  ).length;

  const schedule = (
    <section className="paper schedule">
      <div className="sectionHead">
        <div>
          <h2>Doctor availability</h2>
        </div>
        <select
          aria-label="Filter by specialty"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        >
          <option>All specialties</option>
          {doctors.map((d) => (
            <option key={d.id}>{d.specialty}</option>
          ))}
        </select>
      </div>
      <div className="daybar">
        <CalendarDays size={16} />
        <strong>{dateLabel(day, true)}</strong>
        <div className="dateButtons">
          <button
            aria-label="Previous date"
            disabled={day <= clinicDay()}
            onClick={() => setDay(shift(day, -1))}
          >
            <ChevronLeft />
          </button>
          <button
            aria-label="Next date"
            disabled={day >= shift(clinicDay(), 30)}
            onClick={() => setDay(shift(day, 1))}
          >
            <ChevronRight />
          </button>
        </div>
      </div>
      <div className="roster">
        {!shown.length && <p className="empty">No doctors match this schedule.</p>}
        {shown.map((d, i) => (
          <div className="doctor" key={d.id}>
            <div className={"initials tint" + (i % 3)}>
              {d.name
                .split(" ")
                .slice(1)
                .map((n) => n[0])
                .join("")}
            </div>
            <div className="doctorInfo">
              <strong>{d.name}</strong>
              <small>{d.specialty}</small>
            </div>
            <div className="slotArea">
              <div className="slots">
                {!d.slots.length && <small>No slots scheduled</small>}
                {d.slots.map((s) =>
                  s.status === "Open" && canMutateAppointments ? (
                    <button
                      type="button"
                      title="Click to book appointment"
                      aria-label={time(s.start) + " " + s.status}
                      className={s.status.toLowerCase()}
                      key={s.id}
                      onClick={() => {
                        setActionError("");
                        setBookTarget({
                          slotId: s.id,
                          doctorName: d.name,
                          specialty: d.specialty,
                          start: s.start,
                        });
                      }}
                    >
                      {time(s.start)}
                    </button>
                  ) : (
                    <span
                      title={s.status}
                      aria-label={time(s.start) + " " + s.status}
                      className={s.status.toLowerCase()}
                      key={s.id}
                    >
                      {time(s.start)}
                    </span>
                  ),
                )}
              </div>
            </div>
          </div>
        ))}
      </div>
      <div className="legend">
        <i /> Open (click to book) <i className="reserved" /> Booked{" "}
        <i className="off" /> Elapsed <span>All times IST</span>
      </div>
    </section>
  );

  const appointments = (
    <section className="paper register">
      <div className="sectionHead">
        <div>
          <h2>{page === "Reception" ? "Scheduled visits" : "Appointments"}</h2>
        </div>
        <div className="registerControls">
          {page === "Appointments" && (
            <select
              aria-label="Filter appointments by status"
              value={statusFilter}
              onChange={(e) =>
                setStatusFilter(e.target.value as "All" | "Confirmed" | "Cancelled")
              }
            >
              <option value="All">All statuses</option>
              <option value="Confirmed">Confirmed</option>
              <option value="Cancelled">Cancelled</option>
            </select>
          )}
          <span className="count">
            {register.filter((v) => v.status === "Confirmed").length} active
          </span>
        </div>
      </div>
      {!register.length ? (
        <div className="empty">
          <ClipboardList size={26} />
          <div>
            <strong>No appointments yet</strong>
            <small>
              {page === "Reception"
                ? dateLabel(day, true)
                : "The clinic register is empty."}
            </small>
          </div>
        </div>
      ) : (
        <div className="tableWrap">
          <table>
            <thead>
              <tr>
                {[
                  "Doctor",
                  "Scheduled for",
                  "Caller",
                  "Reference",
                  "Status",
                  "Actions",
                ].map((v) => (
                  <th key={v}>{v}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {register.map((v) => (
                <tr
                  key={
                    v.reference === highlight.reference
                      ? v.reference + highlight.id
                      : v.reference
                  }
                  className={
                    v.reference === highlight.reference ? "changed" : ""
                  }
                >
                  <td>{v.name}</td>
                  <td>
                    {dateLabel(v.start)} · {time(v.start)}
                  </td>
                  <td>{v.phone}</td>
                  <td>{v.reference}</td>
                  <td className={"visitStatus " + v.status}>{v.status}</td>
                  <td className="visitActions">
                    {v.status === "Confirmed" && canMutateAppointments && (
                      <>
                        <button
                          type="button"
                          className="miniBtn"
                          onClick={() => {
                            setActionError("");
                            setRescheduleVisit(v);
                            setRescheduleSlot(openSlotOptions[0]?.slotId || "");
                          }}
                        >
                          Reschedule
                        </button>
                        <button
                          type="button"
                          className="miniBtn dangerBtn"
                          onClick={() => {
                            setActionError("");
                            setCancelVisit(v);
                          }}
                        >
                          Cancel
                        </button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );

  const auditView = (
    <section className="auditGrid">
      <article className="paper panelPad">
        <div className="sectionHead">
          <div>
            <h2>Role-Based Access Matrix</h2>
            <small>Server-enforced clinic isolation & least privilege</small>
          </div>
        </div>
        {rbacMatrix ? (
          <div className="matrixList">
            {rbacMatrix.roles.map((r) => (
              <div className="matrixRow" key={r}>
                <strong>{r}</strong>
                <small>{rbacMatrix.isolation[r]}</small>
                <div className="permTags">
                  {(rbacMatrix.permissions[r] || []).map((p) => (
                    <span key={p} className="permTag">
                      {p}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="hint">Loading role matrix…</p>
        )}
      </article>

      <article className="paper panelPad">
        <div className="sectionHead">
          <div>
            <h2>Security Audit Log & Session Revocation</h2>
            <small>Scoped to {clinicId}</small>
          </div>
          <button type="button" className="miniBtn" onClick={() => void loadGovernance()}>
            Refresh audit
          </button>
        </div>

        {(principal?.canonical_role === "clinic_admin" ||
          principal?.canonical_role === "platform_admin") && (
          <form className="inlineForm" onSubmit={handleRevokeSubmit}>
            <label htmlFor="revoke-jti-input">Revoke token JTI</label>
            <input
              id="revoke-jti-input"
              placeholder="Enter caller token jti"
              value={revokeJti}
              onChange={(e) => setRevokeJti(e.target.value)}
            />
            <button type="submit" className="primary">
              Revoke token
            </button>
            {revokeStatus && <small className="inlineNote">{revokeStatus}</small>}
          </form>
        )}

        {auditMessage ? (
          <div role="alert" className="error">
            <Lock size={15} /> {auditMessage}
          </div>
        ) : auditLogs.length === 0 ? (
          <p className="hint">No security or booking events recorded yet in {clinicId}.</p>
        ) : (
          <div className="tableWrap">
            <table>
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Actor</th>
                  <th>Role</th>
                  <th>Action</th>
                  <th>Resource</th>
                  <th>Outcome</th>
                </tr>
              </thead>
              <tbody>
                {auditLogs.map((log) => (
                  <tr key={log.id}>
                    <td>{dateLabel(log.created)} · {time(log.created)}</td>
                    <td>{log.actor_subject}</td>
                    <td>{log.actor_role}</td>
                    <td>{log.action}</td>
                    <td>{log.resource_ref || "—"}</td>
                    <td>{log.outcome}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {metricsSummary && (
          <div className="runtimeMetrics" aria-label="Live runtime telemetry">
            <h3>Live Instance Telemetry</h3>
            <small>
              Instance: <code>{String(metricsSummary.instance || "aster")}</code> · Active
              voice calls: <strong>{String(metricsSummary.active_calls ?? 0)}</strong>
            </small>
          </div>
        )}
      </article>
    </section>
  );

  return (
    <div className={"shell" + (call ? " calling" : "")}>
      <aside className="rail">
        <div className="brand">
          <Asterisk strokeWidth={2.3} />
          aster
        </div>
        <nav aria-label="Workspace">
          {pages.map((p, i) => {
            const Icon = icons[i];
            return (
              <button
                key={p}
                aria-current={p === page ? "page" : undefined}
                onClick={() => setPage(p)}
              >
                <Icon size={18} />
                {p}
              </button>
            );
          })}
        </nav>
        <div className="railEnd">
          <span className="clinicMark">AC</span>
          <div>
            {clinics.find((c) => c.id === clinicId)?.name || "Aster Clinic"}
            <small>
              {principal?.authenticated
                ? `${principal.canonical_role || principal.role}`
                : "Demo environment"}
            </small>
          </div>
        </div>
      </aside>
      <main>
        <div className="clinicLine">
          <div className="clinicLeft">
            <strong>{clinics.find((c) => c.id === clinicId)?.name || "Aster Clinic"}</strong>
            <select
              aria-label="Select clinic"
              className="clinicPicker"
              value={clinicId}
              disabled={
                !!principal?.authenticated && principal.canonical_role !== "platform_admin"
              }
              onChange={(e) => setClinicId(e.target.value)}
            >
              {clinics.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
          <div className="clinicRight">
            <span className="sync">
              <i className={online && !error && state?.date === day ? "connected" : ""} />
              {error ? "Refresh needed" : !online ? "Reconnecting" : state?.date === day ? "Synced" : "Loading"}
            </span>
            {principal?.authenticated ? (
              <div className="authPill">
                <UserCheck size={14} />
                <span>{principal.display_name || principal.subject}</span>
                <button
                  type="button"
                  className="miniBtn"
                  onClick={() => setAuthOpen(true)}
                >
                  Switch role
                </button>
                <button
                  type="button"
                  className="miniBtn"
                  aria-label="Sign out"
                  onClick={() => void handleLogout()}
                >
                  <LogOut size={13} /> Sign out
                </button>
              </div>
            ) : (
              <button
                type="button"
                className="miniBtn"
                onClick={() => setAuthOpen(true)}
              >
                <UserCheck size={14} /> Sign in
              </button>
            )}
          </div>
        </div>
        <header className="pageHead">
          <div>
            <div className="clinicDate">
              {dateLabel(clinicDay(), true)} · {clinicDay().slice(0, 4)}
            </div>
            <h1>
              {page === "Reception"
                ? "Reception desk"
                : page === "Doctors"
                  ? "Doctor schedule"
                  : page === "Appointments"
                    ? "Appointment register"
                    : "RBAC & audit governance"}
            </h1>
          </div>
          <button
            className="primary"
            disabled={call}
            onClick={() => setCall(true)}
          >
            <Phone size={16} />
            {call ? "Companion open" : "Try call"}
          </button>
        </header>

        {lastReceipt && (
          <div className="receiptBanner" role="status" aria-live="polite">
            <div>
              <strong>Latest confirmation · {lastReceipt.reference}</strong>
              <span>
                {lastReceipt.name} — {dateLabel(lastReceipt.start)} ·{" "}
                {time(lastReceipt.start)} ({lastReceipt.status})
              </span>
            </div>
            <button
              type="button"
              className="miniBtn"
              onClick={() => setLastReceipt(null)}
            >
              Dismiss
            </button>
          </div>
        )}

        {error && (
          <div role="alert" className="error">
            {error} <button onClick={() => void refresh()}>Retry</button>
          </div>
        )}
        {page === "Audit" ? (
          auditView
        ) : state?.date !== day ? (
          !error && <p aria-live="polite">Loading clinic schedule…</p>
        ) : (
          <>
            {page === "Reception" && (
              <>
                <section
                  className="metrics"
                  aria-label={"Schedule summary for " + day}
                >
                  {[
                    [Stethoscope, doctors.length, "Doctors on roster"],
                    [Clock3, open, "Open slots"],
                    [CalendarCheck2, booked, "Booked visits"],
                  ].map(([I, n, label]) => {
                    const Icon = I as typeof Phone;
                    return (
                      <div key={String(label)}>
                        <span>
                          <Icon size={15} />
                          {String(label)}
                        </span>
                        <strong>{String(n)}</strong>
                      </div>
                    );
                  })}
                  <small>
                    {dateLabel(day)}
                    <br />
                    Schedule
                  </small>
                </section>
                <div className="worklist">
                  {schedule}
                  {appointments}
                </div>
              </>
            )}
            {page === "Doctors" && schedule}
            {page === "Appointments" && appointments}
          </>
        )}
      </main>

      {authOpen && (
        <div className="modalBackdrop">
          <div
            className="modalCard"
            role="dialog"
            aria-modal="true"
            aria-label="Role onboarding sign in"
          >
            <h2>Sign in & select workflow role</h2>
            <small>
              Synthetic demo directory — signs an HTTPOnly HMAC-SHA256 session cookie
              checked on every API request.
            </small>
            <form onSubmit={handleLogin}>
              <label htmlFor="role-account-select">Demo account / role</label>
              <select
                id="role-account-select"
                value={selectedAccount}
                onChange={(e) => setSelectedAccount(e.target.value)}
              >
                {DEMO_ROLES.map((r) => (
                  <option key={r.account_id} value={r.account_id}>
                    {r.label} — {r.hint}
                  </option>
                ))}
              </select>
              {selectedAccount.startsWith("patient") && (
                <>
                  <label htmlFor="login-phone-input">Synthetic patient phone</label>
                  <input
                    id="login-phone-input"
                    value={loginPhone}
                    onChange={(e) => setLoginPhone(e.target.value)}
                    placeholder="+919876543210"
                  />
                </>
              )}
              <label htmlFor="login-passcode-input">
                Optional role passcode verification
              </label>
              <input
                id="login-passcode-input"
                type="password"
                value={loginPasscode}
                onChange={(e) => setLoginPasscode(e.target.value)}
                placeholder="Leave empty for quick demo profile"
              />
              {authError && (
                <div role="alert" className="error">
                  {authError}
                </div>
              )}
              <div className="modalActions">
                <button type="button" onClick={() => setAuthOpen(false)}>
                  Close
                </button>
                <button type="submit" className="primary" disabled={authBusy}>
                  {authBusy ? "Signing in…" : "Activate role session"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {bookTarget && (
        <div className="modalBackdrop">
          <div
            className="modalCard"
            role="dialog"
            aria-modal="true"
            aria-label="Book appointment"
          >
            <h2>Book visit</h2>
            <p>
              <strong>{bookTarget.doctorName}</strong> ({bookTarget.specialty}) ·{" "}
              {dateLabel(bookTarget.start)} at {time(bookTarget.start)} IST
            </p>
            <form onSubmit={handleBookSubmit}>
              <label htmlFor="book-phone-input">Patient synthetic mobile (+91...)</label>
              <input
                id="book-phone-input"
                required
                pattern="^\+91[6-9]\d{9}$"
                value={bookPhone}
                onChange={(e) => setBookPhone(e.target.value)}
              />
              <label className="checkboxRow">
                <input
                  type="checkbox"
                  checked={bookAdditional}
                  onChange={(e) => setBookAdditional(e.target.checked)}
                />
                Allow additional same-day visit with this doctor
              </label>
              {actionError && (
                <div role="alert" className="error">
                  {actionError}
                </div>
              )}
              <div className="modalActions">
                <button type="button" onClick={() => setBookTarget(null)}>
                  Cancel
                </button>
                <button type="submit" className="primary" disabled={actionBusy}>
                  {actionBusy ? "Booking…" : "Confirm booking"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {rescheduleVisit && (
        <div className="modalBackdrop">
          <div
            className="modalCard"
            role="dialog"
            aria-modal="true"
            aria-label="Reschedule appointment"
          >
            <h2>Reschedule {rescheduleVisit.reference}</h2>
            <p>
              Current slot: {rescheduleVisit.name} on {dateLabel(rescheduleVisit.start)} at{" "}
              {time(rescheduleVisit.start)} IST
            </p>
            <form onSubmit={handleRescheduleSubmit}>
              <label htmlFor="reschedule-slot-select">Replacement open slot</label>
              <select
                id="reschedule-slot-select"
                value={rescheduleSlot}
                onChange={(e) => setRescheduleSlot(e.target.value)}
              >
                {openSlotOptions.map((o) => (
                  <option key={o.slotId} value={o.slotId}>
                    {o.label}
                  </option>
                ))}
              </select>
              {actionError && (
                <div role="alert" className="error">
                  {actionError}
                </div>
              )}
              <div className="modalActions">
                <button type="button" onClick={() => setRescheduleVisit(null)}>
                  Keep original
                </button>
                <button
                  type="submit"
                  className="primary"
                  disabled={actionBusy || !rescheduleSlot}
                >
                  {actionBusy ? "Moving…" : "Confirm reschedule"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {cancelVisit && (
        <div className="modalBackdrop">
          <div
            className="modalCard"
            role="dialog"
            aria-modal="true"
            aria-label="Cancel appointment"
          >
            <h2>Cancel visit {cancelVisit.reference}</h2>
            <p>
              {cancelVisit.name} · {dateLabel(cancelVisit.start)} at{" "}
              {time(cancelVisit.start)} IST ({cancelVisit.phone})
            </p>
            <form onSubmit={handleCancelSubmit}>
              {!principal?.authenticated && (
                <>
                  <label htmlFor="cancel-phone-input">
                    Confirm caller phone (+91...) to authorize cancellation
                  </label>
                  <input
                    id="cancel-phone-input"
                    required
                    pattern="^\+91[6-9]\d{9}$"
                    placeholder="+919876543210"
                    value={cancelPhone}
                    onChange={(e) => setCancelPhone(e.target.value)}
                  />
                </>
              )}
              {actionError && (
                <div role="alert" className="error">
                  {actionError}
                </div>
              )}
              <div className="modalActions">
                <button type="button" onClick={() => setCancelVisit(null)}>
                  Keep visit
                </button>
                <button type="submit" className="hangup" disabled={actionBusy}>
                  {actionBusy ? "Cancelling…" : "Confirm cancellation"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {call && (
        <Suspense fallback={<p role="status">Opening companion…</p>}>
          <Call
            close={() => setCall(false)}
            committed={(receipt) => {
              setLastReceipt(receipt);
              const scheduledDay = receipt.start.slice(0, 10);
              if (scheduledDay !== day) setDay(scheduledDay);
              else void refresh();
            }}
          />
        </Suspense>
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
