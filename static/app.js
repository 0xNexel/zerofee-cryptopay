/* ZeroFee CryptoPay Admin Dashboard — zero innerHTML, strict DOM APIs only. */
(function () {
  "use strict";

  const SESSION_KEY = "zerofee_api_key";
  let apiKey = sessionStorage.getItem(SESSION_KEY) || "";

  const authView = document.getElementById("auth-view");
  const appView = document.getElementById("app-view");
  const authForm = document.getElementById("auth-form");
  const authError = document.getElementById("auth-error");
  const apiKeyInput = document.getElementById("api-key-input");

  const SDK_CODE = `from sdk.zerofee_client import ZeroFeeClient, verify_webhook_signature

gateway = ZeroFeeClient("https://pay.yourdomain.com", API_KEY)

# 1. Создание счёта из aiogram 3 бота (0% комиссий, без KYC)
invoice = await gateway.create_invoice(
    order_id=f"user:{call.from_user.id}:order_42",
    network="TON",            # "TON" (memo) или "TRC20" (уникальная микро-сумма)
    amount_usdt="19.99",      # строго строка (Decimal -> int micro-USDT)
    description="Подписка Pro (30 дней)",
    webhook_url="https://bot.yourdomain.com/webhook/zerofee",
)
pay_url = gateway.absolute_pay_url(invoice)

# 2. Проверка HMAC-SHA256 подписи на стороне бота (сырые байты!)
@app.post("/webhook/zerofee")
async def on_payment(request: Request):
    raw_body = await request.body()
    ok = verify_webhook_signature(
        raw_body,
        request.headers.get("X-ZeroFee-Signature"),
        request.headers.get("X-ZeroFee-Timestamp"),
        WEBHOOK_SECRET,
        max_age_seconds=300,
    )
    if not ok:
        raise HTTPException(status_code=401, detail="Invalid signature")
    # Далее: атомарный UPDATE в БД с UNIQUE(invoice_id) и проверка rowcount == 1`;

  document.getElementById("sdk-snippet").textContent = SDK_CODE;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function shortHash(val) {
    if (!val) return "—";
    if (val.length <= 16) return val;
    return `${val.slice(0, 8)}...${val.slice(-6)}`;
  }

  async function apiFetch(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign({ "X-API-Key": apiKey }, opts.headers);
    const res = await fetch(path, opts);
    if (res.status === 401) {
      throw new Error("UNAUTHORIZED");
    }
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(body.detail || `HTTP ${res.status}`);
    }
    return body;
  }

  function showAuth(msg) {
    appView.classList.add("hidden");
    authView.classList.remove("hidden");
    if (msg) {
      authError.textContent = msg;
      authError.classList.remove("hidden");
    } else {
      authError.classList.add("hidden");
    }
  }

  function showApp() {
    authView.classList.add("hidden");
    appView.classList.remove("hidden");
  }

  function renderStats(stats) {
    document.getElementById("kpi-volume").textContent = `${stats.total_volume_usdt} USDT`;
    document.getElementById("kpi-volume-split").textContent =
      `TON: ${stats.ton_paid_volume_usdt} • TRC20: ${stats.trc20_paid_volume_usdt}`;
    document.getElementById("kpi-paid").textContent = String(stats.paid_count);
    document.getElementById("kpi-total").textContent = `Всего создано: ${stats.total_invoices}`;
    document.getElementById("kpi-pending").textContent = String(stats.pending_count);
    document.getElementById("kpi-expired").textContent = `Истекло: ${stats.expired_count}`;
    document.getElementById("kpi-wh-rate").textContent = `${stats.webhook_success_rate}%`;
    document.getElementById("kpi-wh-total").textContent = `Всего отправок: ${stats.webhook_total}`;

    const pillText = document.getElementById("watcher-text");
    if (stats.demo_mode) {
      pillText.textContent = "Demo Preview Mode";
    } else if (stats.watcher_enabled) {
      const nets = (stats.active_networks || []).join(" + ") || "No Wallets";
      pillText.textContent = `RPC Watcher: ${nets}`;
    } else {
      pillText.textContent = "RPC Watcher: Paused";
    }
  }

  function renderInvoices(items) {
    const tbody = document.getElementById("invoices-tbody");
    clearChildren(tbody);
    if (!items.length) {
      const tr = el("tr");
      const td = el("td", "empty-state", "Счетов пока нет — создайте первый справа.");
      td.colSpan = 6;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    items.forEach((inv) => {
      const tr = el("tr");

      // Order & ID
      const tdOrder = el("td");
      tdOrder.appendChild(el("div", "", inv.order_id));
      tdOrder.appendChild(el("div", "kpi-meta mono", shortHash(inv.id)));
      tr.appendChild(tdOrder);

      // Network
      const tdNet = el("td");
      const netCls = inv.network === "TON" ? "badge badge-ton" : "badge badge-trc20";
      tdNet.appendChild(el("span", netCls, inv.network));
      tr.appendChild(tdNet);

      // Amount
      const tdAmt = el("td", "mono");
      tdAmt.appendChild(el("div", "", `${inv.expected_amount_usdt} USDT`));
      if (inv.description) {
        tdAmt.appendChild(el("div", "kpi-meta", inv.description));
      }
      tr.appendChild(tdAmt);

      // Memo / TX
      const tdRef = el("td", "mono");
      if (inv.tx_hash) {
        tdRef.appendChild(el("div", "", `TX: ${shortHash(inv.tx_hash)}`));
      } else if (inv.memo) {
        tdRef.appendChild(el("div", "", inv.memo));
      } else {
        tdRef.appendChild(el("div", "kpi-meta", "unique amount"));
      }
      tdRef.appendChild(el("div", "kpi-meta", fmtTime(inv.created_at)));
      tr.appendChild(tdRef);

      // Status
      const tdStatus = el("td");
      tdStatus.appendChild(el("span", `badge badge-${inv.status}`, inv.status.toUpperCase()));
      tr.appendChild(tdStatus);

      // Actions
      const tdAct = el("td");
      const link = el("a", "link-btn", "Оплата");
      link.href = inv.pay_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      tdAct.appendChild(link);

      if (inv.status === "pending") {
        const btn = el("button", "btn btn-sm btn-ghost", "Отменить");
        btn.type = "button";
        btn.style.marginLeft = "8px";
        btn.addEventListener("click", async () => {
          await apiFetch(`/api/v1/invoices/${encodeURIComponent(inv.id)}/cancel`, { method: "POST" });
          await loadAll();
        });
        tdAct.appendChild(btn);
      } else if (inv.status === "paid" && inv.webhook_url) {
        const btn = el("button", "btn btn-sm btn-ghost", "Retry WH");
        btn.type = "button";
        btn.style.marginLeft = "8px";
        btn.addEventListener("click", async () => {
          await apiFetch(`/api/v1/webhooks/${encodeURIComponent(inv.id)}/retry`, { method: "POST" });
          await loadAll();
        });
        tdAct.appendChild(btn);
      }
      tr.appendChild(tdAct);

      tbody.appendChild(tr);
    });
  }

  function renderWebhooks(items) {
    const tbody = document.getElementById("webhooks-tbody");
    clearChildren(tbody);
    if (!items.length) {
      const tr = el("tr");
      const td = el("td", "empty-state", "Отправленных вебхуков пока нет.");
      td.colSpan = 7;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    items.forEach((wh) => {
      const tr = el("tr");
      tr.appendChild(el("td", "mono", shortHash(wh.invoice_id)));
      tr.appendChild(el("td", "mono", wh.event));
      tr.appendChild(el("td", "mono", wh.target_url));
      tr.appendChild(el("td", "mono", wh.status_code !== null ? String(wh.status_code) : "ERR"));
      tr.appendChild(el("td", "mono", `#${wh.attempt}`));

      const tdSt = el("td");
      tdSt.appendChild(
        el(
          "span",
          wh.success ? "badge badge-paid" : "badge badge-fail",
          wh.success ? "DELIVERED" : (wh.error_message || "FAILED")
        )
      );
      tr.appendChild(tdSt);
      tr.appendChild(el("td", "mono", fmtTime(wh.created_at)));
      tbody.appendChild(tr);
    });
  }

  async function loadAll() {
    try {
      const net = document.getElementById("filter-network").value;
      const st = document.getElementById("filter-status").value;
      const qs = new URLSearchParams();
      if (net) qs.set("network", net);
      if (st) qs.set("status", st);
      const query = qs.toString() ? `?${qs.toString()}` : "";

      const [stats, invoices, webhooks] = await Promise.all([
        apiFetch("/api/v1/stats"),
        apiFetch(`/api/v1/invoices${query}`),
        apiFetch("/api/v1/webhooks"),
      ]);
      renderStats(stats);
      renderInvoices(invoices);
      renderWebhooks(webhooks);
      showApp();
    } catch (err) {
      if (err.message === "UNAUTHORIZED") {
        sessionStorage.removeItem(SESSION_KEY);
        apiKey = "";
        showAuth("Неверный API_KEY или сессия истекла.");
      }
    }
  }

  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.getAttribute("data-tab");
      document.getElementById("tab-invoices").classList.toggle("hidden", target !== "invoices");
      document.getElementById("tab-webhooks").classList.toggle("hidden", target !== "webhooks");
      document.getElementById("tab-sdk").classList.toggle("hidden", target !== "sdk");
      document.getElementById("invoices-filters").classList.toggle("hidden", target !== "invoices");
    });
  });

  document.getElementById("filter-network").addEventListener("change", loadAll);
  document.getElementById("filter-status").addEventListener("change", loadAll);
  document.getElementById("refresh-btn").addEventListener("click", loadAll);
  document.getElementById("logout-btn").addEventListener("click", () => {
    sessionStorage.removeItem(SESSION_KEY);
    apiKey = "";
    showAuth("");
  });

  authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    apiKey = apiKeyInput.value.trim();
    if (!apiKey) return;
    sessionStorage.setItem(SESSION_KEY, apiKey);
    await loadAll();
  });

  document.getElementById("create-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = document.getElementById("create-alert");
    box.className = "alert hidden";
    try {
      const body = {
        order_id: document.getElementById("inv-order").value.trim(),
        network: document.getElementById("inv-network").value,
        amount_usdt: document.getElementById("inv-amount").value.trim(),
      };
      const desc = document.getElementById("inv-desc").value.trim();
      const wh = document.getElementById("inv-webhook").value.trim();
      if (desc) body.description = desc;
      if (wh) body.webhook_url = wh;

      const created = await apiFetch("/api/v1/invoices", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      box.className = "alert alert-ok";
      box.textContent = `Счёт ${created.id} создан (${created.expected_amount_usdt} USDT)`;
      document.getElementById("inv-order").value = "";
      await loadAll();
    } catch (err) {
      box.className = "alert alert-err";
      box.textContent = err.message;
    }
  });

  if (apiKey) {
    loadAll();
  } else {
    showAuth("");
  }
})();
