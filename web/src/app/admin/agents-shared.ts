/** Shapes and labels shared by the agent list and an agent's page. */

/** applying, pending_review and rejected: the firm signed itself up and is not approved (decided on /admin/approvals). */
export type AgentStatus = "active" | "suspended" | "closing" | "applying" | "pending_review" | "rejected";
export const SIGNUP_STATUSES: AgentStatus[] = ["applying", "pending_review", "rejected"];

export type Agent = {
  id: number; name: string; slug: string | null; is_active: boolean; status: AgentStatus; suspended_reason: string | null;
  brand_color: string; logo: string | null; partner_id: number | null; partner: string | null; partner_email: string | null;
  partner_invite: "invited" | "expired" | null; last_login: string | null; arns: string[]; clients: number;
  investor_logins: number; team: number; last_ingest_at: string | null; plan: string | null; plan_code: string | null;
  subscription_status: string | null; bucket: string; mrr: number; trial_ends_at: string | null; closing: boolean;
  delete_after: string | null; support_open: boolean; aum: number; created_at: string;
};

export type Metrics = {
  firms: number; active: number; suspended: number; closing: number; applying: number; pending_review: number; rejected: number; new_30d: number; trials: number; trials_ending_7d: number;
  paying: number; mrr: number; arr: number; aum: number; clients: number; investor_logins: number; support_open: number;
};

export const STATUS_TONE: Record<AgentStatus, "green" | "red" | "amber" | "blue" | "grey"> = {
  active: "green", suspended: "red", closing: "amber", applying: "grey", pending_review: "blue", rejected: "grey",
};
export const STATUS_LABEL: Record<AgentStatus, string> = {
  active: "active", suspended: "suspended", closing: "closing", applying: "applying", pending_review: "awaiting approval", rejected: "not approved",
};
export const BUCKET_LABEL: Record<string, string> = {
  paying: "Paying", trial: "Trial", free: "Free plan", warning: "Payment due", read_only: "Read-only", unbilled: "Not billed",
};
