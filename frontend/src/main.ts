import "./styles.css";
import { api } from "./api";
import { escapeHtml, formatRub, formatTime, renderMarkdown } from "./markdown";
import type {
  AgentStepRecord,
  BillingStatus,
  ControlTowerState,
  CreateProjectPayload,
  HITLMode,
  ProjectStatus,
} from "./types";

const STEP_LABELS: Record<string, string> = {
  thought: "💭 THOUGHT",
  tool_call: "🔧 CALL",
  tool_result: "📦 RESULT",
  hitl_pause: "🛡️ HITL",
  error: "❌ ERROR",
};

const BILLING_BADGES: Record<BillingStatus, string> = {
  paid: "✅ Оплачен",
  invoice_sent: "⏳ Счёт / Холд",
  unbilled: "🔴 Не выставлен",
  refunded: "↩️ Возвращён",
};

const YOOKASSA_STATUS_LABELS: Record<string, string> = {
  succeeded: "✅ Оплачен",
  waiting_for_capture: "⏳ Холд",
  pending: "⏳ Ожидает",
  canceled: "🔴 Отменён",
  refunded: "↩️ Возвращён",
};

interface UIState {
  data: ControlTowerState | null;
  busy: boolean;
  optimisticPrompt: string | null;
  sidebarCollapsed: boolean;
  searchQuery: string;
  openPopover: "connections" | "bell" | null;
  bellHadUnreadOnOpen: boolean;
  hitlMode: HITLMode;
  hitlNote: string;
}

const ui: UIState = {
  data: null,
  busy: false,
  optimisticPrompt: null,
  sidebarCollapsed: false,
  searchQuery: "",
  openPopover: null,
  bellHadUnreadOnOpen: false,
  hitlMode: "execute",
  hitlNote: "",
};

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) {
    throw new Error(`Element #${id} not found`);
  }
  return node as T;
}

function showToast(message: string, kind: "info" | "success" | "error" = "info"): void {
  const container = el<HTMLDivElement>("toast-container");
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  container.appendChild(node);
  window.setTimeout(() => {
    node.remove();
  }, 4200);
}

function scrollChatToBottom(): void {
  const stream = el<HTMLDivElement>("chat-stream");
  stream.scrollTop = stream.scrollHeight;
}

function renderCotSteps(steps: AgentStepRecord[]): string {
  if (!steps.length) {
    return "";
  }
  const items = steps
    .map((step, idx) => {
      const tag = STEP_LABELS[step.step_type] ?? step.step_type.toUpperCase();
      const dur =
        step.duration_ms !== null && step.duration_ms !== undefined
          ? ` <span class="cot-step-dur">· ${step.duration_ms} мс</span>`
          : "";
      const hasArgs = step.arguments && Object.keys(step.arguments).length > 0;
      const argsHtml = hasArgs
        ? `<pre class="md-pre"><code>${escapeHtml(JSON.stringify(step.arguments, null, 2))}</code></pre>`
        : "";
      const previewHtml = step.output_preview
        ? `<div class="cot-step-preview">${escapeHtml(step.output_preview)}</div>`
        : "";
      return `
        <div class="cot-step">
          <div class="cot-step-head">${idx + 1}. [${escapeHtml(tag)}] ${escapeHtml(step.title)}${dur}</div>
          ${argsHtml}
          ${previewHtml}
        </div>
      `;
    })
    .join("");

  return `
    <details class="cot-details">
      <summary>Ход мыслей и вызовы MCP / API (${steps.length} шагов)</summary>
      <div class="cot-list">${items}</div>
    </details>
  `;
}

function renderHitlCard(state: ControlTowerState): string {
  const pending = state.pending_actions;
  if (!pending.length || ui.busy) {
    return "";
  }

  const total = pending.reduce((sum, item) => sum + Number(item.amount ?? 0), 0);
  const rows = pending
    .map(
      (a) => `
      <tr>
        <td class="mono">${escapeHtml(a.project_id ?? "—")}</td>
        <td class="num">${formatRub(a.amount)}</td>
        <td>${escapeHtml(a.summary)}</td>
      </tr>
    `,
    )
    .join("");

  const showNoteInput =
    ui.hitlMode === "execute_and_followup" || ui.hitlMode === "reject_and_custom";
  const notePlaceholder =
    ui.hitlMode === "execute_and_followup"
      ? "Дополнение после выполнения (например: пересчитай кассовый разрыв)..."
      : "Свой вариант плана (например: выставь счета только по PRJ-107 и PRJ-108)...";

  return `
    <div class="hitl-card" id="hitl-panel">
      <div class="hitl-header">
        <span>🛡️ Подтверждение (HITL): ${pending.length} опер.</span>
        <span class="mono">${formatRub(total)}</span>
      </div>
      <table class="hitl-table">
        <thead>
          <tr><th>Проект</th><th class="num">Сумма</th><th>Действие</th></tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="hitl-radios">
        <label class="hitl-radio">
          <input type="radio" name="hitl_mode" value="execute" ${ui.hitlMode === "execute" ? "checked" : ""} />
          <span>Выполнить</span>
        </label>
        <label class="hitl-radio">
          <input type="radio" name="hitl_mode" value="execute_and_followup" ${ui.hitlMode === "execute_and_followup" ? "checked" : ""} />
          <span>Выполнить и дополнить</span>
        </label>
        <label class="hitl-radio">
          <input type="radio" name="hitl_mode" value="reject_and_custom" ${ui.hitlMode === "reject_and_custom" ? "checked" : ""} />
          <span>Не выполнять — свой вариант</span>
        </label>
      </div>
      ${
        showNoteInput
          ? `<input id="hitl-note-input" class="hitl-note-input" type="text" value="${escapeHtml(ui.hitlNote)}" placeholder="${escapeHtml(notePlaceholder)}" />`
          : ""
      }
      <div class="hitl-actions">
        <button id="btn-hitl-apply" class="btn btn-primary btn-sm" type="button">Применить</button>
        <button id="btn-hitl-cancel" class="btn btn-ghost btn-sm" type="button">Отменить</button>
      </div>
    </div>
  `;
}

function renderChat(state: ControlTowerState): void {
  const stream = el<HTMLDivElement>("chat-stream");
  const blocks: string[] = [];

  if (!state.chat_messages.length && !ui.optimisticPrompt) {
    blocks.push(`
      <div class="chat-empty">
        Выберите быстрый сценарий ниже или напишите задачу своими словами.
        Все критичные финансовые операции защищены Human-in-the-loop.
      </div>
    `);
  }

  for (const msg of state.chat_messages) {
    const roleLabel = msg.role === "user" ? "ВЫ" : "FINOPS AGENT";
    const bodyHtml =
      msg.role === "assistant"
        ? renderMarkdown(msg.content)
        : `<p class="md-p">${escapeHtml(msg.content)}</p>`;
    const cotHtml =
      msg.role === "assistant" && msg.steps ? renderCotSteps(msg.steps) : "";

    blocks.push(`
      <div class="chat-msg ${msg.role}">
        <div class="chat-msg-role">${roleLabel}</div>
        <div class="chat-msg-body">${bodyHtml}</div>
        ${cotHtml}
      </div>
    `);
  }

  if (ui.optimisticPrompt) {
    blocks.push(`
      <div class="chat-msg user">
        <div class="chat-msg-role">ВЫ</div>
        <div class="chat-msg-body"><p class="md-p">${escapeHtml(ui.optimisticPrompt)}</p></div>
      </div>
    `);
  }

  if (ui.busy) {
    blocks.push(`
      <div class="chat-msg assistant">
        <div class="chat-msg-role">FINOPS AGENT</div>
        <div class="thinking-row">
          <span class="spinner" aria-hidden="true"></span>
          <span>Финансовый контролёр анализирует CRM и ЮKassa...</span>
        </div>
      </div>
    `);
  }

  blocks.push(renderHitlCard(state));
  stream.innerHTML = blocks.join("");

  // Quick chips
  const chipsContainer = el<HTMLDivElement>("quick-chips");
  chipsContainer.innerHTML = state.quick_prompts
    .map(
      (preset) => `
      <button
        class="chip-btn"
        type="button"
        data-quick-prompt="${escapeHtml(preset.prompt)}"
        ${ui.busy ? "disabled" : ""}
      >${escapeHtml(preset.label)}</button>
    `,
    )
    .join("");

  // Disable controls while busy
  el<HTMLTextAreaElement>("chat-input").disabled = ui.busy;
  el<HTMLButtonElement>("btn-send-chat").disabled = ui.busy;
  el<HTMLButtonElement>("btn-clear-chat").disabled = ui.busy;

  scrollChatToBottom();
}

function buildGoogleDrivePrompt(filename: string): string {
  const clean = filename.trim();
  const displayName = clean || "<название файла>";
  return (
    `Найди на моём Google Диске файл «${displayName}», прочитай его через Google Drive MCP ` +
    "и загрузи данные в панель FinOps Control System."
  );
}

function updateGoogleDrivePromptUI(): void {
  const input = el<HTMLInputElement>("input-gdrive-filename");
  const preview = el<HTMLDivElement>("gdrive-prompt-preview");
  const sendBtn = el<HTMLButtonElement>("btn-gdrive-send-to-agent");
  const name = input.value.trim();
  preview.textContent = buildGoogleDrivePrompt(name);
  sendBtn.disabled = !name;
}

function renderGoogleAuthModal(state: ControlTowerState): void {
  const body = el<HTMLDivElement>("modal-google-auth-body");
  const { google_auth: gauth, is_mock_mcp: isMock, google_drive_tools: gtools } = state.meta;

  if (gauth.connected) {
    const toolsCount = gtools.length;
    body.innerHTML = `
      <div class="google-oauth-card">
        <div class="google-account-panel">
          <div class="google-account-meta">
            <div class="google-account-email">${escapeHtml(gauth.email ?? "Google-аккаунт")}</div>
            <div class="google-account-sub">
              ${escapeHtml(gauth.name || "Аккаунт подключён")} · Google Drive MCP (${toolsCount} инстр.)
              ${gauth.is_demo ? " · Demo" : ""}
            </div>
          </div>
          <button id="btn-google-logout" class="btn btn-secondary btn-sm" type="button">
            Выйти
          </button>
        </div>
        <p class="modal-desc" style="margin:0;">
          Теперь в окне <strong>«Данные (CSV/JSON)»</strong> доступен блок
          <strong>«Загрузить данные с Google Disk»</strong> — агент сможет находить Google Таблицы
          по названию и загружать их напрямую в панель.
        </p>
      </div>
    `;
    return;
  }

  const googleLogoSvg = `
    <svg width="18" height="18" viewBox="0 0 48 48" aria-hidden="true">
      <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>
      <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>
      <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>
      <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>
    </svg>
  `;

  const oauthAction = gauth.configured
    ? `<a class="btn-google-signin" href="/api/auth/google/login">${googleLogoSvg}<span>Войти с помощью Google</span></a>`
    : `<span class="btn-google-signin disabled">${googleLogoSvg}<span>Войти с помощью Google</span></span>`;

  const demoBtn = isMock
    ? `<button id="btn-google-demo-login" class="btn btn-primary btn-sm" type="button" style="width:100%;">Войти через Google (Demo MCP)</button>`
    : "";

  const setupHint =
    !gauth.configured && !isMock
      ? `
        <div class="google-setup-box">
          <div><strong>Как включить вход через Google (OAuth 2.0):</strong></div>
          <div>1. В Google Cloud Console включите <strong>Google Drive API</strong> и <strong>Google Sheets API</strong>.</div>
          <div>2. Создайте OAuth 2.0 Client ID (Web application) с Redirect URI:
            <code>${escapeHtml(gauth.redirect_uri)}</code>
          </div>
          <div>3. Добавьте в <code>.env</code> переменные <code>GOOGLE_CLIENT_ID</code> и <code>GOOGLE_CLIENT_SECRET</code> и перезапустите сервер.</div>
        </div>
      `
      : "";

  body.innerHTML = `
    <div class="google-oauth-card">
      <p class="modal-desc" style="margin:0;">
        Подключите ваш Google-аккаунт (права только на чтение Google Диска и Google Таблиц),
        чтобы загружать проекты CRM и плановые расходы напрямую через Google Drive MCP.
      </p>
      ${oauthAction}
      ${demoBtn}
      ${setupHint}
    </div>
  `;
}

function renderTopbar(state: ControlTowerState): void {
  const { meta } = state;
  const envBadge = meta.env === "prod" ? "🔴 PROD (боевой)" : "🟡 TEST (тестовый)";
  const mcpBadge = meta.is_mock_mcp
    ? "MOCK MCP"
    : meta.is_hackathon_mcp
      ? "🟢 HACKATHON MCP"
      : "🟢 LIVE MCP";
  const fiscalLabel = meta.fiscalization_enabled ? "Включена (54-ФЗ)" : "Отключена";
  const totalMcpTools = meta.mcp_tools.length + meta.google_drive_tools.length;

  el<HTMLDivElement>("status-strip").innerHTML = `
    <span class="status-pill">Контур: ${envBadge}</span>
    <span class="status-pill">Режим: ${mcpBadge}</span>
    <span class="status-pill">LLM: ${escapeHtml(meta.llm_model)}</span>
    <span class="status-pill">MCP Tools: ${totalMcpTools}</span>
  `;

  // Google Auth button in topbar
  const authBtn = el<HTMLButtonElement>("btn-google-auth");
  if (meta.google_auth.connected) {
    authBtn.classList.add("connected");
    const label = meta.google_auth.email ?? "Google";
    authBtn.innerHTML = `<span class="google-dot" aria-hidden="true"></span><span>${escapeHtml(label)}</span>`;
    authBtn.title = `Подключён Google-аккаунт: ${label}`;
  } else {
    authBtn.classList.remove("connected");
    authBtn.textContent = "Войти";
    authBtn.title = "Войти через Google для работы с Google Таблицами и Google Диском";
  }

  // Google Auth modal content & third block in Data modal
  renderGoogleAuthModal(state);
  const gdriveCard = el<HTMLDivElement>("google-drive-data-card");
  if (meta.google_auth.connected) {
    gdriveCard.classList.remove("hidden");
    el<HTMLSpanElement>("modal-gdrive-account").textContent =
      meta.google_auth.email ?? "Google Disk";
    updateGoogleDrivePromptUI();
  } else {
    gdriveCard.classList.add("hidden");
  }

  // Init error banner
  const errorBanner = el<HTMLDivElement>("init-error-banner");
  if (meta.init_error) {
    errorBanner.classList.remove("hidden");
    errorBanner.innerHTML = `
      <div>
        Не удалось подключиться к ЮKassa MCP при старте: <code>${escapeHtml(meta.init_error)}</code>.
        Проверьте <code>YOOKASSA_MCP_TOKEN</code> или включите <code>MOCK_MCP=true</code>.
      </div>
      <button id="btn-enable-mock" class="btn btn-primary btn-sm" type="button">
        Запустить в MOCK MCP
      </button>
    `;
  } else {
    errorBanner.classList.add("hidden");
    errorBanner.innerHTML = "";
  }

  // Connections popover content
  const toolsHtml = meta.mcp_tools.length
    ? meta.mcp_tools.map((t) => `<code>${escapeHtml(t)}</code>`).join(" ")
    : "—";
  const gdriveToolsHtml = meta.google_drive_tools.length
    ? meta.google_drive_tools.map((t) => `<code>${escapeHtml(t)}</code>`).join(" ")
    : "";
  const gdriveConnStatus = meta.google_auth.connected
    ? `Подключён (${meta.google_auth.email ?? "Google"})`
    : "Не подключён";
  el<HTMLDivElement>("popover-connections").innerHTML = `
    <div class="popover-title">Подключения и контур</div>
    <div class="conn-list">
      <div class="conn-row"><span class="conn-label">LLM API</span><span class="conn-val">${escapeHtml(meta.llm_base_url)}</span></div>
      <div class="conn-row"><span class="conn-label">Модель</span><span class="conn-val">${escapeHtml(meta.llm_model)}</span></div>
      <div class="conn-row"><span class="conn-label">MCP URL</span><span class="conn-val">${escapeHtml(meta.mcp_url)}</span></div>
      <div class="conn-row"><span class="conn-label">REST API v3</span><span class="conn-val">${escapeHtml(meta.rest_api_mode)}</span></div>
      <div class="conn-row"><span class="conn-label">Биллинг</span><span class="conn-val">${escapeHtml(meta.preferred_billing_tool)}</span></div>
      <div class="conn-row"><span class="conn-label">Онлайн-касса</span><span class="conn-val">${fiscalLabel}</span></div>
      <div class="conn-row"><span class="conn-label">Google Drive MCP</span><span class="conn-val">${escapeHtml(gdriveConnStatus)}</span></div>
      <div class="conn-row"><span class="conn-label">Хранилище CRM</span><span class="conn-val">${meta.crm_persistent ? "Прямая запись в файл" : "Изолированная сессия (Mock)"}</span></div>
      <div class="conn-row"><span class="conn-label">Синхронизация</span><span class="conn-val">${meta.last_synced_at ? escapeHtml(formatTime(meta.last_synced_at)) : "—"}</span></div>
      <div class="conn-row"><span class="conn-label">Webhook Endpoint</span><span class="conn-val">/api/webhooks/yookassa</span></div>
      <div>
        <div class="conn-label" style="margin-bottom:4px;">Доступные MCP tools (ЮKassa):</div>
        <div style="display:flex;flex-wrap:wrap;gap:4px;">${toolsHtml}</div>
      </div>
      ${
        gdriveToolsHtml
          ? `
        <div>
          <div class="conn-label" style="margin-bottom:4px;">Google Drive / Sheets MCP tools:</div>
          <div style="display:flex;flex-wrap:wrap;gap:4px;">${gdriveToolsHtml}</div>
        </div>
      `
          : ""
      }
    </div>
  `;

  // Bell badge & popover content
  const badge = el<HTMLSpanElement>("bell-badge");
  if (state.unread_count > 0) {
    badge.textContent = String(state.unread_count);
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const bellPopover = el<HTMLDivElement>("popover-bell");
  if (!state.events.length) {
    bellPopover.innerHTML = `
      <div class="popover-title">Уведомления и Webhooks</div>
      <div class="muted" style="font-size:12px;">
        Событий пока нет. Запустите симуляцию Webhook ниже или отправку уведомления клиенту.
      </div>
    `;
  } else {
    const cards = state.events
      .map((ev) => {
        const tagClass = ev.tag === "webhook" ? "tag-webhook" : "tag-notification";
        const urlHtml = ev.payment_url
          ? `<div style="font-size:12px;">Ссылка: <a href="${escapeHtml(ev.payment_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(ev.payment_url)}</a></div>`
          : "";
        const actionBtn = ev.agent_prompt
          ? `<button class="btn btn-secondary btn-sm" type="button" data-event-prompt="${escapeHtml(ev.agent_prompt)}">Передать агенту</button>`
          : "";
        const jsonHtml = ev.payload
          ? `<details class="event-json"><summary>JSON-событие</summary><pre>${escapeHtml(JSON.stringify(ev.payload, null, 2))}</pre></details>`
          : "";

        return `
          <div class="event-card ${ev.unread ? "unread" : ""}">
            <div class="event-meta">
              <span class="tag ${tagClass}">${ev.tag}</span>
              <span class="event-time">${escapeHtml(formatTime(ev.timestamp_iso))}</span>
            </div>
            <div class="event-title">${escapeHtml(ev.title)}</div>
            <div class="event-body">${escapeHtml(ev.body)}</div>
            ${urlHtml}
            ${actionBtn}
            ${jsonHtml}
          </div>
        `;
      })
      .join("");

    bellPopover.innerHTML = `
      <div class="popover-title">
        <span>Уведомления и Webhooks</span>
        <span class="muted mono" style="font-size:11px;">${state.events.length}</span>
      </div>
      <div class="event-list">${cards}</div>
    `;
  }
}

function renderDashboard(state: ControlTowerState): void {
  const { summary, forecast, meta } = state;

  // 4 KPI cards
  const gapCard = forecast.has_cash_gap
    ? `
      <div class="kpi-card">
        <div class="kpi-label">Кассовый разрыв (14 дн.)</div>
        <div class="kpi-value">-${formatRub(forecast.cash_gap_amount)}</div>
        <div class="kpi-delta negative">${forecast.gap_closable_by_collections ? "Закрывается сборами" : "Требуется резерв"}</div>
      </div>
    `
    : `
      <div class="kpi-card">
        <div class="kpi-label">Профицит (14 дн.)</div>
        <div class="kpi-value">${formatRub(forecast.net_cash_position_now)}</div>
        <div class="kpi-delta positive">Разрыва нет</div>
      </div>
    `;

  el<HTMLElement>("kpi-grid").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">Оплачено (CRM)</div>
      <div class="kpi-value">${formatRub(summary.paid_total_amount)}</div>
      <div class="kpi-delta positive">${summary.paid_count} проектов</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">К выставлению (Unbilled)</div>
      <div class="kpi-value">${formatRub(summary.unbilled_completed_total_amount)}</div>
      <div class="kpi-delta ${summary.unbilled_completed_count > 0 ? "negative" : "positive"}">${summary.unbilled_completed_count} завершённых</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Счета / Холды (Pending)</div>
      <div class="kpi-value">${formatRub(summary.invoice_sent_total_amount)}</div>
      <div class="kpi-delta warn">${summary.invoice_sent_count} в ожидании</div>
    </div>
    ${gapCard}
  `;

  // Webhook simulator buttons
  el<HTMLDivElement>("webhook-buttons").innerHTML = state.webhook_buttons
    .map(
      (btn) => `
      <button class="btn btn-secondary btn-sm mono" type="button" data-webhook-scenario="${escapeHtml(btn.scenario)}">
        ${escapeHtml(btn.label)}
      </button>
    `,
    )
    .join("");

  // Source badges
  const crmBadge = el<HTMLSpanElement>("crm-source-badge");
  crmBadge.textContent = meta.crm_source;
  crmBadge.classList.toggle("custom", meta.is_custom_crm);
  el<HTMLSpanElement>("modal-crm-source").textContent = meta.crm_source;
  el<HTMLSpanElement>("modal-crm-source").classList.toggle("custom", meta.is_custom_crm);

  const expBadge = el<HTMLSpanElement>("expenses-source-badge");
  expBadge.textContent = meta.expenses_source;
  expBadge.classList.toggle("custom", meta.is_custom_expenses);
  el<HTMLSpanElement>("modal-expenses-source").textContent = meta.expenses_source;
  el<HTMLSpanElement>("modal-expenses-source").classList.toggle("custom", meta.is_custom_expenses);

  // CRM table with live search filter
  const q = ui.searchQuery.trim().toLowerCase();
  const filtered = q
    ? state.projects.filter(
        (p) =>
          p.project_id.toLowerCase().includes(q) ||
          p.order_id.toLowerCase().includes(q) ||
          p.client_name.toLowerCase().includes(q) ||
          p.title.toLowerCase().includes(q) ||
          p.billing_status.toLowerCase().includes(q),
      )
    : state.projects;

  const crmBody = el<HTMLTableSectionElement>("crm-table-body");
  if (!filtered.length) {
    crmBody.innerHTML = `<tr><td colspan="11" class="muted" style="text-align:center;padding:18px;">Проекты не найдены</td></tr>`;
  } else {
    crmBody.innerHTML = filtered
      .map((p) => {
        const badge = BILLING_BADGES[p.billing_status] ?? p.billing_status;
        const ykRaw = p.yookassa_status ?? null;
        let ykHtml = '<span class="muted">—</span>';
        if (ykRaw) {
          const ykLabel = YOOKASSA_STATUS_LABELS[ykRaw] ?? ykRaw;
          const refHint =
            p.yookassa_refunded_amount && ykRaw !== "refunded"
              ? ` (−${formatRub(p.yookassa_refunded_amount)})`
              : "";
          ykHtml = p.yookassa_mismatch
            ? `<span class="yk-mismatch" title="Статус в ЮKassa отличается от CRM — нажмите «Синхронизировать» или выполните сверку">⚠️ ${escapeHtml(ykLabel)}${escapeHtml(refHint)}</span>`
            : `<span>${escapeHtml(ykLabel)}${escapeHtml(refHint)}</span>`;
        }
        const isSettled = p.billing_status === "paid" || p.billing_status === "refunded";
        const payLink =
          p.payment_url && !isSettled
            ? `<a href="${escapeHtml(p.payment_url)}" target="_blank" rel="noopener noreferrer" class="mono">Оплатить ↗</a>`
            : isSettled
              ? '<span class="muted">Оплачено</span>'
              : '<span class="muted">—</span>';
        const entityId = p.yookassa_payment_id ?? p.yookassa_invoice_id ?? "";
        return `
          <tr>
            <td class="mono nowrap">${escapeHtml(p.project_id)}</td>
            <td class="mono muted nowrap">${escapeHtml(p.order_id)}</td>
            <td class="cell-client">${escapeHtml(p.client_name)}</td>
            <td class="cell-title">${escapeHtml(p.title)}</td>
            <td class="num">${formatRub(p.amount)}</td>
            <td class="mono muted nowrap">${escapeHtml(p.work_status)}</td>
            <td class="nowrap">${escapeHtml(badge)}</td>
            <td class="nowrap">${ykHtml}</td>
            <td class="mono muted nowrap">${escapeHtml(p.completed_at ?? "—")}</td>
            <td class="mono muted cell-uuid" title="${escapeHtml(entityId)}">${escapeHtml(entityId || "—")}</td>
            <td class="nowrap">${payLink}</td>
          </tr>
        `;
      })
      .join("");
  }

  // Cash flow recommendations + expenses table
  const recWrap = el<HTMLDivElement>("forecast-recommendations");
  const recClass = forecast.has_cash_gap ? "warn" : "ok";
  recWrap.innerHTML = forecast.recommendations
    .map((rec) => `<div class="rec-banner ${recClass}">${escapeHtml(rec)}</div>`)
    .join("");

  const expBody = el<HTMLTableSectionElement>("expenses-table-body");
  if (!forecast.upcoming_expenses.length) {
    expBody.innerHTML = `<tr><td colspan="5" class="muted" style="text-align:center;padding:16px;">Плановых расходов на ближайшие 14 дней нет</td></tr>`;
  } else {
    expBody.innerHTML = forecast.upcoming_expenses
      .map(
        (exp) => `
        <tr>
          <td class="mono">${escapeHtml(exp.expense_id)}</td>
          <td class="mono">${escapeHtml(exp.due_date)}</td>
          <td class="mono muted">${escapeHtml(exp.category)}</td>
          <td>${escapeHtml(exp.title)}</td>
          <td class="num">${formatRub(exp.amount)}</td>
        </tr>
      `,
      )
      .join("");
  }
}

function syncPopovers(): void {
  const connPop = el<HTMLDivElement>("popover-connections");
  const bellPop = el<HTMLDivElement>("popover-bell");
  const connBtn = el<HTMLButtonElement>("btn-connections");
  const bellBtn = el<HTMLButtonElement>("btn-bell");

  const connOpen = ui.openPopover === "connections";
  const bellOpen = ui.openPopover === "bell";

  connPop.classList.toggle("hidden", !connOpen);
  connBtn.setAttribute("aria-expanded", String(connOpen));
  bellPop.classList.toggle("hidden", !bellOpen);
  bellBtn.setAttribute("aria-expanded", String(bellOpen));
}

function syncSidebar(): void {
  const shell = el<HTMLDivElement>("app");
  const expandBtn = el<HTMLButtonElement>("btn-expand-sidebar");
  shell.classList.toggle("sidebar-collapsed", ui.sidebarCollapsed);
  expandBtn.classList.toggle("hidden", !ui.sidebarCollapsed);
}

function renderAll(): void {
  if (!ui.data) {
    return;
  }
  syncSidebar();
  syncPopovers();
  renderTopbar(ui.data);
  renderDashboard(ui.data);
  renderChat(ui.data);
}

async function closeBellAndMarkRead(): Promise<void> {
  const shouldMark = ui.bellHadUnreadOnOpen;
  ui.openPopover = null;
  ui.bellHadUnreadOnOpen = false;
  syncPopovers();
  if (shouldMark) {
    try {
      ui.data = await api.markNotificationsRead();
      renderAll();
    } catch {
      // ignore transient error
    }
  }
}

async function sendPromptToAgent(prompt: string): Promise<void> {
  const clean = prompt.trim();
  if (!clean || ui.busy) {
    return;
  }
  if (ui.sidebarCollapsed) {
    ui.sidebarCollapsed = false;
  }
  ui.busy = true;
  ui.optimisticPrompt = clean;
  ui.hitlMode = "execute";
  ui.hitlNote = "";
  renderAll();

  try {
    ui.data = await api.sendChat(clean);
  } catch (err) {
    showToast(`Ошибка обращения к агенту: ${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ui.busy = false;
    ui.optimisticPrompt = null;
    renderAll();
  }
}

async function applyHitlDecision(mode: HITLMode, note: string): Promise<void> {
  if (ui.busy) {
    return;
  }
  ui.busy = true;
  renderAll();

  try {
    ui.data = await api.applyHitl(mode, note);
    ui.hitlMode = "execute";
    ui.hitlNote = "";
  } catch (err) {
    showToast(`Ошибка HITL: ${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    ui.busy = false;
    renderAll();
  }
}

function openModal(id: string): void {
  el<HTMLDivElement>(id).classList.remove("hidden");
  if (id === "modal-add-project" && ui.data) {
    prefillNextProjectIds(ui.data);
  }
}

function closeModal(id: string): void {
  el<HTMLDivElement>(id).classList.add("hidden");
}

function prefillNextProjectIds(state: ControlTowerState): void {
  const form = el<HTMLFormElement>("form-add-project");
  const nums = state.projects
    .map((p) => {
      const m = /(\d+)$/.exec(p.project_id);
      return m ? Number(m[1]) : 0;
    })
    .filter((n) => n > 0);
  const nextNum = (nums.length ? Math.max(...nums) : 100) + 1;
  const pidInput = form.elements.namedItem("project_id") as HTMLInputElement | null;
  const oidInput = form.elements.namedItem("order_id") as HTMLInputElement | null;
  const dateInput = form.elements.namedItem("completed_at") as HTMLInputElement | null;
  if (pidInput && !pidInput.value) {
    pidInput.value = `PRJ-${nextNum}`;
  }
  if (oidInput && !oidInput.value) {
    oidInput.value = `ORD-2026-${nextNum}`;
  }
  if (dateInput && !dateInput.value) {
    dateInput.value = new Date().toISOString().slice(0, 10);
  }
}

function bindEvents(): void {
  // Collapse / Expand sidebar
  el<HTMLButtonElement>("btn-collapse-sidebar").addEventListener("click", () => {
    ui.sidebarCollapsed = true;
    syncSidebar();
  });
  el<HTMLButtonElement>("btn-expand-sidebar").addEventListener("click", () => {
    ui.sidebarCollapsed = false;
    syncSidebar();
  });

  // Clear chat & Reset session
  el<HTMLButtonElement>("btn-clear-chat").addEventListener("click", async () => {
    try {
      ui.data = await api.clearChat();
      renderAll();
      showToast("История чата очищена", "info");
    } catch (err) {
      showToast(String(err), "error");
    }
  });

  const handleEnableMock = async (): Promise<void> => {
    try {
      ui.data = await api.resetSession(true);
      ui.searchQuery = "";
      el<HTMLInputElement>("crm-search").value = "";
      renderAll();
      showToast("Включён офлайн-режим MOCK MCP", "success");
    } catch (err) {
      showToast(String(err), "error");
    }
  };

  // Chat input auto-grow (1 row by default, grows up to 160px, then scrolls)
  const MAX_CHAT_INPUT_HEIGHT = 160;
  const chatInput = el<HTMLTextAreaElement>("chat-input");
  const resizeChatInput = (): void => {
    chatInput.style.height = "auto";
    const nextHeight = Math.min(chatInput.scrollHeight, MAX_CHAT_INPUT_HEIGHT);
    chatInput.style.height = `${nextHeight}px`;
    chatInput.style.overflowY =
      chatInput.scrollHeight > MAX_CHAT_INPUT_HEIGHT ? "auto" : "hidden";
  };
  chatInput.addEventListener("input", resizeChatInput);
  resizeChatInput();

  // Chat input submit (Enter = submit, Shift+Enter = newline)
  chatInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      el<HTMLFormElement>("chat-form").requestSubmit();
    }
  });

  el<HTMLFormElement>("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const val = chatInput.value.trim();
    if (!val) {
      return;
    }
    chatInput.value = "";
    resizeChatInput();
    void sendPromptToAgent(val);
  });

  // Quick prompt chips (delegated)
  el<HTMLDivElement>("quick-chips").addEventListener("click", (event) => {
    const target = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-quick-prompt]");
    if (!target) {
      return;
    }
    const prompt = target.dataset.quickPrompt;
    if (prompt) {
      void sendPromptToAgent(prompt);
    }
  });

  // HITL panel interactions (delegated on chat-stream)
  el<HTMLDivElement>("chat-stream").addEventListener("change", (event) => {
    const target = event.target as HTMLInputElement;
    if (target.name === "hitl_mode") {
      ui.hitlMode = target.value as HITLMode;
      renderAll();
    }
  });

  el<HTMLDivElement>("chat-stream").addEventListener("input", (event) => {
    const target = event.target as HTMLInputElement;
    if (target.id === "hitl-note-input") {
      ui.hitlNote = target.value;
    }
  });

  el<HTMLDivElement>("chat-stream").addEventListener("click", (event) => {
    const btn = (event.target as HTMLElement).closest<HTMLButtonElement>("button");
    if (!btn) {
      return;
    }
    if (btn.id === "btn-hitl-apply") {
      void applyHitlDecision(ui.hitlMode, ui.hitlNote);
    } else if (btn.id === "btn-hitl-cancel") {
      void applyHitlDecision("reject", "");
    }
  });

  // Init error fallback button
  el<HTMLDivElement>("init-error-banner").addEventListener("click", (event) => {
    const btn = (event.target as HTMLElement).closest<HTMLButtonElement>("#btn-enable-mock");
    if (btn) {
      void handleEnableMock();
    }
  });

  // Popover toggles
  el<HTMLButtonElement>("btn-connections").addEventListener("click", (event) => {
    event.stopPropagation();
    if (ui.openPopover === "bell") {
      void closeBellAndMarkRead();
    }
    ui.openPopover = ui.openPopover === "connections" ? null : "connections";
    syncPopovers();
  });

  el<HTMLButtonElement>("btn-bell").addEventListener("click", (event) => {
    event.stopPropagation();
    if (ui.openPopover === "bell") {
      void closeBellAndMarkRead();
    } else {
      ui.openPopover = "bell";
      ui.bellHadUnreadOnOpen = Boolean(ui.data && ui.data.unread_count > 0);
      syncPopovers();
    }
  });

  // Clicking "Передать агенту" inside Bell popover
  el<HTMLDivElement>("popover-bell").addEventListener("click", (event) => {
    const btn = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-event-prompt]");
    if (!btn) {
      return;
    }
    const prompt = btn.dataset.eventPrompt;
    if (prompt) {
      void closeBellAndMarkRead().then(() => sendPromptToAgent(prompt));
    }
  });

  // Close popovers on outside click
  document.addEventListener("click", (event) => {
    const target = event.target as HTMLElement;
    if (target.closest(".popover-anchor")) {
      return;
    }
    if (ui.openPopover === "bell") {
      void closeBellAndMarkRead();
    } else if (ui.openPopover !== null) {
      ui.openPopover = null;
      syncPopovers();
    }
  });

  // Escape closes popovers and modals
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") {
      return;
    }
    if (ui.openPopover === "bell") {
      void closeBellAndMarkRead();
    } else if (ui.openPopover) {
      ui.openPopover = null;
      syncPopovers();
    }
    closeModal("modal-data");
    closeModal("modal-add-project");
    closeModal("modal-google-auth");
  });

  // Google Auth modal open & delegated actions (demo login / logout)
  el<HTMLButtonElement>("btn-google-auth").addEventListener("click", () => {
    openModal("modal-google-auth");
  });

  el<HTMLDivElement>("modal-google-auth-body").addEventListener("click", async (event) => {
    const target = event.target as HTMLElement;
    const demoBtn = target.closest<HTMLButtonElement>("#btn-google-demo-login");
    if (demoBtn) {
      demoBtn.disabled = true;
      try {
        ui.data = await api.loginGoogleDemo();
        renderAll();
        closeModal("modal-google-auth");
        showToast(
          `Подключён Google-аккаунт: ${ui.data.meta.google_auth.email ?? "Demo"}`,
          "success",
        );
      } catch (err) {
        showToast(err instanceof Error ? err.message : String(err), "error");
      } finally {
        demoBtn.disabled = false;
      }
      return;
    }

    const logoutBtn = target.closest<HTMLButtonElement>("#btn-google-logout");
    if (logoutBtn) {
      logoutBtn.disabled = true;
      try {
        ui.data = await api.logoutGoogle();
        el<HTMLInputElement>("input-gdrive-filename").value = "";
        renderAll();
        closeModal("modal-google-auth");
        showToast("Вы вышли из Google-аккаунта, возвращены локальные данные", "info");
      } catch (err) {
        showToast(err instanceof Error ? err.message : String(err), "error");
      } finally {
        logoutBtn.disabled = false;
      }
    }
  });

  // Google Disk block inside Data modal: live prompt template + insert into chat input
  const gdriveInput = el<HTMLInputElement>("input-gdrive-filename");
  gdriveInput.addEventListener("input", updateGoogleDrivePromptUI);
  gdriveInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      el<HTMLButtonElement>("btn-gdrive-send-to-agent").click();
    }
  });

  el<HTMLButtonElement>("btn-gdrive-send-to-agent").addEventListener("click", () => {
    const filename = gdriveInput.value.trim();
    if (!filename) {
      showToast("Введите название файла на Google Диске", "error");
      gdriveInput.focus();
      return;
    }
    const readyPrompt = buildGoogleDrivePrompt(filename);
    closeModal("modal-data");
    if (ui.sidebarCollapsed) {
      ui.sidebarCollapsed = false;
      syncSidebar();
    }
    chatInput.value = readyPrompt;
    resizeChatInput();
    window.requestAnimationFrame(() => {
      resizeChatInput();
      chatInput.focus();
      chatInput.setSelectionRange(readyPrompt.length, readyPrompt.length);
    });
  });

  // Webhook simulator buttons
  el<HTMLDivElement>("webhook-buttons").addEventListener("click", async (event) => {
    const btn = (event.target as HTMLElement).closest<HTMLButtonElement>("[data-webhook-scenario]");
    if (!btn) {
      return;
    }
    const scenario = btn.dataset.webhookScenario;
    if (!scenario) {
      return;
    }
    btn.disabled = true;
    try {
      const res = await api.simulateWebhook(scenario);
      ui.data = res.state;
      renderAll();
      showToast(`Webhook ${res.alert.event_type}: ${res.alert.title}`, "info");
    } catch (err) {
      showToast(`Ошибка симуляции Webhook: ${String(err)}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // CRM Search filter
  el<HTMLInputElement>("crm-search").addEventListener("input", (event) => {
    ui.searchQuery = (event.target as HTMLInputElement).value;
    if (ui.data) {
      renderDashboard(ui.data);
    }
  });

  // Data Import / Export modal & quick triggers
  el<HTMLButtonElement>("btn-open-data-modal").addEventListener("click", () => openModal("modal-data"));
  el<HTMLButtonElement>("btn-crm-import-trigger").addEventListener("click", () => {
    el<HTMLInputElement>("input-crm-file").click();
  });
  el<HTMLButtonElement>("btn-expenses-import-trigger").addEventListener("click", () => {
    el<HTMLInputElement>("input-expenses-file").click();
  });

  el<HTMLInputElement>("input-crm-file").addEventListener("change", async (event) => {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    input.value = "";
    if (!file) {
      return;
    }
    try {
      ui.data = await api.importCrm(file);
      renderAll();
      showToast(`Загружены проекты CRM из ${file.name} (${ui.data.projects.length} шт.)`, "success");
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), "error");
    }
  });

  el<HTMLInputElement>("input-expenses-file").addEventListener("change", async (event) => {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    input.value = "";
    if (!file) {
      return;
    }
    try {
      ui.data = await api.importExpenses(file);
      renderAll();
      showToast(`Загружен график расходов из ${file.name}`, "success");
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), "error");
    }
  });

  // Sync CRM with live YooKassa payments & refunds
  el<HTMLButtonElement>("btn-sync-yookassa").addEventListener("click", async () => {
    const btn = el<HTMLButtonElement>("btn-sync-yookassa");
    btn.disabled = true;
    try {
      const res = await api.syncYooKassa();
      ui.data = res.state;
      renderAll();
      showToast(
        `Синхронизация с ЮKassa: проверено ${res.matched_count}, обновлено ${res.updated_count}`,
        "success",
      );
    } catch (err) {
      showToast(`Ошибка синхронизации с ЮKassa: ${String(err)}`, "error");
    } finally {
      btn.disabled = false;
    }
  });

  // Add Project modal
  el<HTMLButtonElement>("btn-open-add-project").addEventListener("click", () => {
    openModal("modal-add-project");
  });

  el<HTMLFormElement>("form-add-project").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target as HTMLFormElement;
    const fd = new FormData(form);
    const completedAtRaw = String(fd.get("completed_at") ?? "").trim();

    const payload: CreateProjectPayload = {
      project_id: String(fd.get("project_id") ?? "").trim(),
      order_id: String(fd.get("order_id") ?? "").trim(),
      title: String(fd.get("title") ?? "").trim(),
      client_name: String(fd.get("client_name") ?? "").trim(),
      client_email: String(fd.get("client_email") ?? "").trim(),
      amount: String(fd.get("amount") ?? "").trim(),
      currency: "RUB",
      work_status: String(fd.get("work_status") ?? "completed") as ProjectStatus,
      billing_status: String(fd.get("billing_status") ?? "unbilled") as BillingStatus,
      completed_at: completedAtRaw || null,
      notes: String(fd.get("notes") ?? "").trim(),
    };

    try {
      ui.data = await api.createProject(payload);
      form.reset();
      closeModal("modal-add-project");
      renderAll();
      showToast(`Проект ${payload.project_id.toUpperCase()} добавлен в CRM`, "success");
    } catch (err) {
      showToast(err instanceof Error ? err.message : String(err), "error");
    }
  });

  // Modal close buttons & backdrop clicks
  document.addEventListener("click", (event) => {
    const target = event.target as HTMLElement;
    const closeBtn = target.closest<HTMLElement>("[data-close-modal]");
    if (closeBtn?.dataset.closeModal) {
      closeModal(closeBtn.dataset.closeModal);
      return;
    }
    if (target.classList.contains("modal-backdrop") && target.id) {
      closeModal(target.id);
    }
  });
}

async function bootstrap(): Promise<void> {
  bindEvents();
  try {
    ui.data = await api.getState();
    renderAll();

    const params = new URLSearchParams(window.location.search);
    const googleStatus = params.get("google_auth");
    if (googleStatus === "ok") {
      const email = ui.data.meta.google_auth.email ?? "Google";
      showToast(`Вход через Google выполнен: ${email}`, "success");
      window.history.replaceState({}, document.title, window.location.pathname);
    } else if (googleStatus === "error") {
      const reason = params.get("reason") ?? "unknown";
      showToast(`Ошибка входа через Google: ${reason}`, "error");
      window.history.replaceState({}, document.title, window.location.pathname);
    }
  } catch (err) {
    showToast(`Не удалось загрузить состояние сервера: ${String(err)}`, "error");
  }
}

void bootstrap();
