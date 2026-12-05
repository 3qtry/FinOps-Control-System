import type {
  ControlTowerState,
  CreateProjectPayload,
  HITLMode,
} from "./types";

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = (await response.json()) as { detail?: unknown };
      if (typeof payload.detail === "string") {
        detail = payload.detail;
      } else if (Array.isArray(payload.detail)) {
        detail = payload.detail
          .map((item) =>
            typeof item === "object" && item !== null && "msg" in item
              ? String((item as { msg: unknown }).msg)
              : String(item),
          )
          .join("; ");
      }
    } catch {
      // keep fallback status text
    }
    throw new Error(detail);
  }
  return (await response.json()) as T;
}

export const api = {
  getState(): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/state");
  },

  sendChat(message: string): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message }),
    });
  },

  clearChat(): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/chat/clear", {
      method: "POST",
    });
  },

  applyHitl(mode: HITLMode, note: string): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/hitl/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode, note }),
    });
  },

  simulateWebhook(
    scenario: string,
  ): Promise<{ alert: { title: string; event_type: string }; state: ControlTowerState }> {
    return requestJson(`/api/webhooks/simulate/${encodeURIComponent(scenario)}`, {
      method: "POST",
    });
  },

  markNotificationsRead(): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/notifications/read", {
      method: "POST",
    });
  },

  syncYooKassa(): Promise<{
    updated_count: number;
    matched_count: number;
    synced_at: string | null;
    state: ControlTowerState;
  }> {
    return requestJson("/api/sync/yookassa", {
      method: "POST",
    });
  },

  importCrm(file: File): Promise<ControlTowerState> {
    const form = new FormData();
    form.append("file", file);
    return requestJson<ControlTowerState>("/api/data/crm/import", {
      method: "POST",
      body: form,
    });
  },

  importExpenses(file: File): Promise<ControlTowerState> {
    const form = new FormData();
    form.append("file", file);
    return requestJson<ControlTowerState>("/api/data/expenses/import", {
      method: "POST",
      body: form,
    });
  },

  createProject(payload: CreateProjectPayload): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/data/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  },

  resetSession(forceMock = false): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/session/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_mock: forceMock }),
    });
  },

  loginGoogleDemo(): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/auth/google/demo", {
      method: "POST",
    });
  },

  logoutGoogle(): Promise<ControlTowerState> {
    return requestJson<ControlTowerState>("/api/auth/google/logout", {
      method: "POST",
    });
  },
};
