export type ProjectStatus = "in_progress" | "completed" | "on_hold" | "cancelled";
export type BillingStatus = "unbilled" | "invoice_sent" | "paid" | "refunded";
export type StepType = "thought" | "tool_call" | "tool_result" | "hitl_pause" | "error";
export type HITLMode = "execute" | "execute_and_followup" | "reject" | "reject_and_custom";

export interface ProjectRecord {
  project_id: string;
  order_id: string;
  title: string;
  client_name: string;
  client_email: string;
  amount: string;
  currency: string;
  work_status: ProjectStatus;
  billing_status: BillingStatus;
  completed_at: string | null;
  yookassa_payment_id: string | null;
  yookassa_invoice_id: string | null;
  payment_url: string | null;
  notes: string;
  yookassa_status?: string | null;
  yookassa_refunded_amount?: string | null;
  yookassa_mismatch?: boolean;
}

export interface AgentStepRecord {
  step_type: StepType;
  title: string;
  tool_name: string | null;
  arguments: Record<string, unknown>;
  output_preview: string;
  duration_ms: number | null;
  timestamp: string;
}

export interface PendingActionRecord {
  action_id: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  summary: string;
  project_id: string | null;
  amount: string | null;
  currency: string;
  status: string;
}

export interface ChatMessageRecord {
  role: "user" | "assistant";
  content: string;
  steps?: AgentStepRecord[];
  executed_actions?: PendingActionRecord[];
}

export interface EventFeedRecord {
  id: string;
  tag: "webhook" | "notification";
  timestamp_iso: string;
  severity: "info" | "warning" | "critical";
  title: string;
  raw_title: string;
  body: string;
  recommended_action: string | null;
  agent_prompt: string | null;
  event_type: string | null;
  payment_url: string | null;
  payload: Record<string, unknown> | null;
  unread: boolean;
}

export interface ExpenseRecord {
  expense_id: string;
  title: string;
  category: string;
  amount: string;
  currency: string;
  due_date: string;
  mandatory: boolean;
}

export interface FinOpsSummary {
  paid_count: number;
  paid_total_amount: string;
  unbilled_completed_count: number;
  unbilled_completed_total_amount: string;
  invoice_sent_count: number;
  invoice_sent_total_amount: string;
  in_progress_count: number;
}

export interface CashflowForecast {
  has_cash_gap: boolean;
  cash_gap_amount: string;
  net_cash_position_now: string;
  gap_closable_by_collections: boolean;
  recommendations: string[];
  upcoming_expenses: ExpenseRecord[];
}

export interface QuickPromptPreset {
  id: string;
  label: string;
  prompt: string;
}

export interface WebhookDemoButton {
  label: string;
  scenario: string;
}

export interface GoogleAuthInfo {
  configured: boolean;
  connected: boolean;
  is_demo: boolean;
  email: string | null;
  name: string | null;
  picture: string | null;
  redirect_uri: string;
}

export interface MetaInfo {
  env: "test" | "prod";
  is_mock_mcp: boolean;
  is_hackathon_mcp: boolean;
  fiscalization_enabled: boolean;
  crm_persistent: boolean;
  last_synced_at: string | null;
  mcp_url: string;
  rest_api_mode: "LIVE" | "MOCK";
  llm_base_url: string;
  llm_model: string;
  preferred_billing_tool: string;
  mcp_tools: string[];
  google_auth: GoogleAuthInfo;
  google_drive_tools: string[];
  init_error: string | null;
  crm_source: string;
  expenses_source: string;
  is_custom_crm: boolean;
  is_custom_expenses: boolean;
}

export interface ControlTowerState {
  meta: MetaInfo;
  summary: FinOpsSummary;
  forecast: CashflowForecast;
  projects: ProjectRecord[];
  chat_messages: ChatMessageRecord[];
  pending_actions: PendingActionRecord[];
  events: EventFeedRecord[];
  unread_count: number;
  quick_prompts: QuickPromptPreset[];
  webhook_buttons: WebhookDemoButton[];
}

export interface CreateProjectPayload {
  project_id: string;
  order_id: string;
  title: string;
  client_name: string;
  client_email: string;
  amount: string;
  currency: string;
  work_status: ProjectStatus;
  billing_status: BillingStatus;
  completed_at: string | null;
  notes: string;
}
