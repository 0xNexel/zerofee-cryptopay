/* ZeroFee Pay v3.0 Dashboard — production-only, daylight-first, zero innerHTML, zero emojis. */
(function () {
  "use strict";

  const SESSION_KEY = "zerofee_api_key";
  const THEME_KEY = "zerofee_ui_theme";
  const ALL_NETS = [
    { id: "TON", title: "TON USDT", desc: "Jetton, Memo, низкая комиссия" },
    { id: "TON_NATIVE", title: "TON Native", desc: "Нативная монета TON с Memo" },
    { id: "TRC20", title: "TRON TRC20", desc: "USDT, точная сумма перевода" },
    { id: "BEP20", title: "BSC BEP20", desc: "USDT в сети BNB Smart Chain" },
  ];

  let apiKey = sessionStorage.getItem(SESSION_KEY) || "";
  let activeTab = "invoices";
  let activeStatus = "";
  let selectedInvNet = "TON";
  let lastInvoices = [];
  let lastStats = null;
  let lastRates = null;
  let markSentClaimId = null;

  const authView = document.getElementById("auth-view");
  const appView = document.getElementById("app-view");
  const authForm = document.getElementById("auth-form");
  const authError = document.getElementById("auth-error");
  const apiKeyInput = document.getElementById("api-key-input");
  const primaryBtn = document.getElementById("primary-action-btn");
  const exportCsvBtn = document.getElementById("export-csv-btn");
  const toastStack = document.getElementById("toast-stack");

  const invoiceDialog = document.getElementById("invoice-dialog");
  const createInvoiceDialog = document.getElementById("create-invoice-dialog");
  const createLinkDialog = document.getElementById("create-link-dialog");
  const createCheckDialog = document.getElementById("create-check-dialog");
  const createPromoDialog = document.getElementById("create-promo-dialog");
  const markSentDialog = document.getElementById("mark-sent-dialog");

  function showToast(text, isError) {
    const node = document.createElement("div");
    node.className = isError ? "toast toast-err" : "toast";
    node.textContent = text;
    toastStack.appendChild(node);
    setTimeout(() => node.remove(), 2800);
  }

  async function copyText(val, okMsg) {
    try {
      await navigator.clipboard.writeText(val);
      showToast(okMsg || "Скопировано в буфер обмена");
    } catch {
      showToast("Не удалось скопировать", true);
    }
  }

  function wireDialogClose(dialog) {
    if (!dialog) return;
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const isOutside = (e) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => { pressedOutside = isOutside(e); });
      dialog.addEventListener("pointerup", (e) => { if (pressedOutside && isOutside(e)) dialog.close(); });
    }
  }
  [
    invoiceDialog,
    createInvoiceDialog,
    createLinkDialog,
    createCheckDialog,
    createPromoDialog,
    markSentDialog,
  ].forEach(wireDialogClose);

  document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-close-dialog");
      const dlg = document.getElementById(id);
      if (dlg && dlg.open) dlg.close();
    });
  });

  // Theme toggle (light by default)
  function initTheme() {
    const btn = document.getElementById("theme-btn");
    function apply(mode) {
      document.documentElement.setAttribute("data-theme", mode);
      btn.textContent = mode === "dark" ? "Светлая" : "Тёмная";
    }
    const saved = localStorage.getItem(THEME_KEY);
    apply(saved === "dark" ? "dark" : "light");
    btn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      const next = cur === "dark" ? "light" : "dark";
      localStorage.setItem(THEME_KEY, next);
      apply(next);
    });
  }
  initTheme();

  // Password visibility toggle on auth form
  document.getElementById("toggle-key-vis").addEventListener("click", () => {
    apiKeyInput.type = apiKeyInput.type === "password" ? "text" : "password";
  });

  const TAB_META = {
    invoices: {
      title: "Счета",
      sub: "Создавайте счета, отправляйте ссылки покупателям и отслеживайте подтверждения в блокчейне.",
      cta: "+ Новый счёт",
      showCsv: true,
    },
    links: {
      title: "Ссылки оплаты",
      sub: "Многоразовые страницы /l/slug с выбором сети и поддержкой промокодов.",
      cta: "+ Новая ссылка",
      showCsv: false,
    },
    checks: {
      title: "Чеки и выплаты",
      sub: "Выпускайте чеки с опциональным PIN-кодом и подтверждайте выплаты вручную.",
      cta: "+ Выпустить чек",
      showCsv: false,
    },
    promos: {
      title: "Промокоды",
      sub: "Гибкие скидки в процентах или фиксированной сумме с лимитом использований.",
      cta: "+ Новый промокод",
      showCsv: false,
    },
    webhooks: {
      title: "Вебхуки",
      sub: "Журнал исходящих уведомлений о статусах счетов и активациях чеков.",
      cta: "",
      showCsv: false,
    },
    sdk: {
      title: "Подключение",
      sub: "Состояние сетей, адреса API и готовые примеры для интеграции с вашим ботом или сайтом.",
      cta: "",
      showCsv: false,
    },
  };

  const originBase = window.location.origin;
  const epRestUrl = `${originBase}/api/v1`;
  const epCbUrl = `${originBase}/cryptobot/api`;
  document.getElementById("ep-rest-url").textContent = epRestUrl;
  document.getElementById("ep-cb-url").textContent = epCbUrl;

  const SDK_CODE = `from sdk.zerofee_client import ZeroFeeClient, verify_webhook_signature

client = ZeroFeeClient("${originBase}", API_KEY)

# Создание счёта (TON | TON_NATIVE | TRC20 | BEP20)
inv = await client.create_invoice(
    order_id="order:1042",
    network="TON",
    fiat_currency="RUB",
    fiat_amount="990",
    description="Подписка Pro на 30 дней",
    webhook_url="https://bot.example.com/webhook/zerofee",
)

# Выпуск крипто-чека с PIN-кодом
check = await client.create_check(
    network="TON",
    amount_usdt="5.00",
    max_activations=1,
    pin_code="1337",
    description="Бонус участнику",
)

# Проверка подписи входящего вебхука по сырому телу запроса
is_valid = verify_webhook_signature(
    raw_body,
    request.headers.get("X-ZeroFee-Signature"),
    request.headers.get("X-ZeroFee-Timestamp"),
    WEBHOOK_SECRET,
)`;

  const CB_CODE = `# Drop-in замена @CryptoBot (Crypto Pay API)
CRYPTO_PAY_API_URL = "${epCbUrl}"
CRYPTO_PAY_API_TOKEN = API_KEY

# Поддерживаемые методы:
#   GET       /getMe
#   GET       /getBalance
#   GET       /getCurrencies
#   GET       /getStats
#   GET/POST  /createInvoice
#   GET/POST  /getInvoices
#   POST      /deleteInvoice
#   POST      /createCheck
#   GET/POST  /getChecks
#   POST      /deleteCheck
#   GET       /getExchangeRates`;

  document.getElementById("sdk-snippet").textContent = SDK_CODE;
  document.getElementById("cb-snippet").textContent = CB_CODE;

  document.getElementById("copy-ep-rest").addEventListener("click", () => void copyText(epRestUrl, "URL REST API скопирован"));
  document.getElementById("copy-ep-cb").addEventListener("click", () => void copyText(epCbUrl, "URL CryptoBot API скопирован"));
  document.getElementById("copy-sdk-code").addEventListener("click", () => void copyText(SDK_CODE, "Код Python SDK скопирован"));
  document.getElementById("copy-cb-code").addEventListener("click", () => void copyText(CB_CODE, "Настройки CryptoBot скопированы"));

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function td(label, className, text) {
    const cell = el("td", className, text);
    cell.setAttribute("data-label", label);
    return cell;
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
    return `${val.slice(0, 7)}...${val.slice(-5)}`;
  }

  function netLabel(net) {
    if (net === "TON_NATIVE") return "TON Native";
    if (net === "TON") return "TON USDT";
    return net;
  }

  function statusLabel(st) {
    const map = {
      pending: "Ожидает",
      partially_paid: "Частично",
      paid: "Оплачен",
      expired: "Истёк",
      cancelled: "Отменён",
      active: "Активен",
      claimed: "Исчерпан",
      deleted: "Удалён",
      sent: "Выплачено",
    };
    return map[st] || st;
  }

  function renderEmptyRow(tbody, colSpan, title, desc, ctaLabel, onCta) {
    const tr = el("tr");
    const cell = el("td");
    cell.colSpan = colSpan;
    const box = el("div", "empty-state");
    box.appendChild(el("div", "empty-title", title));
    if (desc) box.appendChild(el("div", "empty-desc", desc));
    if (ctaLabel && onCta) {
      const btn = el("button", "btn btn-primary btn-sm", ctaLabel);
      btn.type = "button";
      btn.addEventListener("click", onCta);
      box.appendChild(btn);
    }
    cell.appendChild(box);
    tr.appendChild(cell);
    tbody.appendChild(tr);
  }

  async function apiFetch(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign({ "X-API-Key": apiKey }, opts.headers);
    const res = await fetch(path, opts);
    if (res.status === 401) throw new Error("UNAUTHORIZED");
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || `Ошибка HTTP ${res.status}`);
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

  function syncInvoiceCurrencyOptions() {
    const sel = document.getElementById("inv-currency");
    const prev = sel.value;
    const cryptoSym = selectedInvNet === "TON_NATIVE" ? "TON" : "USDT";
    const opts = [cryptoSym, "RUB", "USD", "EUR"];
    clearChildren(sel);
    opts.forEach((code) => {
      const o = el("option", "", code);
      o.value = code;
      sel.appendChild(o);
    });
    if (opts.includes(prev)) sel.value = prev;
    else sel.value = cryptoSym;
  }

  function syncCreateInvoiceNetworks() {
    const active = (lastStats && lastStats.active_networks) || [];
    const buttons = document.querySelectorAll("#inv-net-choices .net-choice");
    let firstEnabled = null;
    let currentEnabled = false;
    buttons.forEach((btn) => {
      const net = btn.getAttribute("data-net");
      const enabled = active.length === 0 || active.includes(net);
      btn.disabled = !enabled;
      const sub = btn.querySelector(".net-choice-sub");
      const meta = ALL_NETS.find((n) => n.id === net);
      if (sub && meta) {
        sub.textContent = enabled ? meta.desc : "Не настроен кошелёк в .env";
      }
      if (enabled && !firstEnabled) firstEnabled = net;
      if (enabled && net === selectedInvNet) currentEnabled = true;
    });
    if (!currentEnabled && firstEnabled) selectedInvNet = firstEnabled;
    buttons.forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-net") === selectedInvNet && !btn.disabled);
    });
    syncInvoiceCurrencyOptions();
  }

  document.querySelectorAll("#inv-net-choices .net-choice").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.disabled) return;
      selectedInvNet = btn.getAttribute("data-net");
      document.querySelectorAll("#inv-net-choices .net-choice").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
      syncInvoiceCurrencyOptions();
    });
  });

  function openCreateInvoice() {
    document.getElementById("create-alert").classList.add("hidden");
    syncCreateInvoiceNetworks();
    createInvoiceDialog.showModal();
  }

  function openCreateLink() {
    document.getElementById("link-alert").classList.add("hidden");
    createLinkDialog.showModal();
  }

  function openCreateCheck() {
    document.getElementById("check-alert").classList.add("hidden");
    createCheckDialog.showModal();
  }

  function openCreatePromo() {
    document.getElementById("promo-alert").classList.add("hidden");
    createPromoDialog.showModal();
  }

  primaryBtn.addEventListener("click", () => {
    if (activeTab === "invoices") openCreateInvoice();
    else if (activeTab === "links") openCreateLink();
    else if (activeTab === "checks") openCreateCheck();
    else if (activeTab === "promos") openCreatePromo();
  });

  function renderDailyChart(series) {
    const svg = document.getElementById("daily-chart");
    clearChildren(svg);
    const ns = "http://www.w3.org/2000/svg";
    const items = Array.isArray(series) && series.length ? series : [];
    if (!items.length) return;

    const maxCount = Math.max(1, ...items.map((p) => Number(p.paid_count || 0)));
    const w = 920;
    const h = 112;
    const padBottom = 24;
    const chartH = h - padBottom - 20;
    const slotW = w / items.length;
    const barW = Math.min(64, slotW - 36);

    const baseline = document.createElementNS(ns, "line");
    baseline.setAttribute("x1", "10");
    baseline.setAttribute("x2", String(w - 10));
    baseline.setAttribute("y1", String(h - padBottom));
    baseline.setAttribute("y2", String(h - padBottom));
    baseline.setAttribute("stroke", "var(--border-strong)");
    baseline.setAttribute("stroke-width", "1");
    svg.appendChild(baseline);

    items.forEach((pt, idx) => {
      const cnt = Number(pt.paid_count || 0);
      const bh = cnt > 0 ? Math.max(6, Math.round((cnt / maxCount) * chartH)) : 3;
      const x = Math.round(idx * slotW + (slotW - barW) / 2);
      const y = h - padBottom - bh;

      const rect = document.createElementNS(ns, "rect");
      rect.setAttribute("x", String(x));
      rect.setAttribute("y", String(y));
      rect.setAttribute("width", String(barW));
      rect.setAttribute("height", String(bh));
      rect.setAttribute("rx", "4");
      rect.setAttribute("fill", cnt > 0 ? "var(--primary)" : "var(--border)");
      const tip = document.createElementNS(ns, "title");
      tip.textContent = `${pt.day}: ${cnt} опл. (${pt.usdt_volume} USDT, ${pt.ton_volume} TON)`;
      rect.appendChild(tip);
      svg.appendChild(rect);

      if (cnt > 0) {
        const val = document.createElementNS(ns, "text");
        val.setAttribute("x", String(x + barW / 2));
        val.setAttribute("y", String(y - 6));
        val.setAttribute("text-anchor", "middle");
        val.setAttribute("font-size", "11.5");
        val.setAttribute("font-weight", "600");
        val.setAttribute("fill", "var(--ink)");
        val.textContent = String(cnt);
        svg.appendChild(val);
      }

      const lbl = document.createElementNS(ns, "text");
      lbl.setAttribute("x", String(x + barW / 2));
      lbl.setAttribute("y", String(h - 6));
      lbl.setAttribute("text-anchor", "middle");
      lbl.setAttribute("font-size", "11.5");
      lbl.setAttribute("fill", "var(--ink-muted)");
      lbl.textContent = pt.day;
      svg.appendChild(lbl);
    });
  }

  function renderConnectionGrid(stats, ratesSnap) {
    const grid = document.getElementById("net-status-grid");
    clearChildren(grid);
    const active = stats.active_networks || [];
    ALL_NETS.forEach((n) => {
      const ok = active.includes(n.id);
      const card = el("div", "net-status-card");
      const top = el("div", "net-status-top");
      top.appendChild(el("span", "net-status-name", n.title));
      top.appendChild(el("span", ok ? "badge badge-active" : "badge", ok ? "Активна" : "Отключена"));
      card.appendChild(top);
      card.appendChild(el("div", "cell-sub", ok ? n.desc : "Добавьте адрес кошелька в .env"));
      grid.appendChild(card);
    });

    const parts = [];
    parts.push(stats.watcher_enabled ? "Мониторинг блокчейна включён" : "Мониторинг на паузе");
    parts.push(stats.allow_partial_payments ? "частичные оплаты разрешены" : "только полная сумма");
    if (ratesSnap && ratesSnap.source) parts.push(`курсы: ${ratesSnap.source}`);
    document.getElementById("gw-cap-summary").textContent = parts.join(" · ");
  }

  function renderStats(stats, ratesSnap) {
    lastStats = stats;
    lastRates = ratesSnap;

    document.getElementById("kpi-volume-usdt").textContent = `${stats.total_volume_usdt} USDT`;
    document.getElementById("kpi-volume-split").textContent =
      `TON ${stats.ton_paid_volume_usdt} · TRC20 ${stats.trc20_paid_volume_usdt} · BEP20 ${stats.bep20_paid_volume_usdt}`;
    document.getElementById("kpi-volume-ton").textContent = `${stats.ton_native_paid_volume_ton} TON`;

    if (ratesSnap && ratesSnap.rates) {
      document.getElementById("kpi-rates").textContent =
        `USDT ${ratesSnap.rates.USDT_RUB || "—"} RUB · TON ${ratesSnap.rates.TON_USD || "—"} USD`;
    } else {
      document.getElementById("kpi-rates").textContent = "Живой курс временно недоступен";
    }

    document.getElementById("kpi-pending").textContent = String(stats.pending_count);
    document.getElementById("kpi-counts-meta").textContent =
      `Оплачено: ${stats.paid_count} · частично: ${stats.partially_paid_count}`;
    document.getElementById("kpi-wh-rate").textContent = `${stats.webhook_success_rate}%`;
    document.getElementById("kpi-wh-meta").textContent =
      `Отправок: ${stats.webhook_total} · выплат в очереди: ${stats.pending_claims_count}`;

    document.getElementById("nav-count-invoices").textContent = String(stats.total_invoices);
    document.getElementById("nav-count-links").textContent = String(stats.active_links_count);
    document.getElementById("nav-count-checks").textContent = String(stats.active_checks_count);
    document.getElementById("nav-count-promos").textContent = String(stats.active_promos_count);
    document.getElementById("nav-count-webhooks").textContent = String(stats.webhook_total);
    document.getElementById("claims-pending-badge").textContent = String(stats.pending_claims_count);

    const wDot = document.getElementById("watcher-dot");
    const wTitle = document.getElementById("watcher-title");
    const wMeta = document.getElementById("watcher-meta");
    const active = stats.active_networks || [];

    if (!active.length) {
      wDot.className = "status-dot status-dot-warn";
      wTitle.textContent = "Кошельки не заданы";
      wMeta.textContent = "Укажите адреса в .env";
    } else if (stats.watcher_enabled) {
      wDot.className = "status-dot";
      wTitle.textContent = "Сети подключены";
      wMeta.textContent = active.map(netLabel).join(", ");
    } else {
      wDot.className = "status-dot status-dot-warn";
      wTitle.textContent = "Вотчер остановлен";
      wMeta.textContent = "WATCHER_ENABLED=false";
    }

    renderDailyChart(stats.daily_series);
    renderConnectionGrid(stats, ratesSnap);
  }

  async function openInvoiceInspector(invoiceId) {
    try {
      const inv = await apiFetch(`/api/v1/invoices/${encodeURIComponent(invoiceId)}`);
      document.getElementById("dlg-title").textContent = `Счёт ${inv.order_id}`;
      const body = document.getElementById("dlg-body");
      const foot = document.getElementById("dlg-foot");
      clearChildren(body);
      clearChildren(foot);

      const absPayUrl = inv.pay_url.startsWith("http") ? inv.pay_url : `${originBase}${inv.pay_url}`;

      // Share box with QR + quick copy link
      const shareBox = el("div", "detail-share-box");
      if (inv.status === "pending" || inv.status === "partially_paid") {
        const qr = el("img", "detail-qr");
        qr.src = `/api/v1/public/invoices/${encodeURIComponent(inv.id)}/qr.svg`;
        qr.alt = "QR-код счёта";
        shareBox.appendChild(qr);
      }

      const meta = el("div", "detail-share-meta");
      const topRow = el("div", "co-header-row");
      topRow.appendChild(el("span", "detail-amount mono", `${inv.expected_amount_usdt} ${inv.asset}`));
      topRow.appendChild(el("span", `badge badge-${inv.status}`, statusLabel(inv.status)));
      meta.appendChild(topRow);
      meta.appendChild(el("div", "cell-sub mono", absPayUrl));

      const copyRow = el("div", "pay-actions");
      const copyUrlBtn = el("button", "btn btn-primary btn-sm", "Скопировать ссылку");
      copyUrlBtn.type = "button";
      copyUrlBtn.addEventListener("click", () => void copyText(absPayUrl, "Ссылка на оплату скопирована"));
      copyRow.appendChild(copyUrlBtn);

      if (inv.memo) {
        const copyMemoBtn = el("button", "btn btn-sm", "Скопировать Memo");
        copyMemoBtn.type = "button";
        copyMemoBtn.addEventListener("click", () => void copyText(inv.memo, "Memo скопирован"));
        copyRow.appendChild(copyMemoBtn);
      }
      meta.appendChild(copyRow);
      shareBox.appendChild(meta);
      body.appendChild(shareBox);

      const kv = el("div", "kv-grid");
      const addKv = (k, v, cls) => {
        kv.appendChild(el("div", "kv-k", k));
        kv.appendChild(el("div", cls ? `kv-v ${cls}` : "kv-v", v));
      };
      addKv("ID счёта", inv.id, "mono");
      addKv("Сеть оплаты", netLabel(inv.network));
      addKv("Получено", `${inv.paid_amount_usdt} ${inv.asset}`, "mono");
      addKv("Осталось", `${inv.remaining_amount_usdt} ${inv.asset}`, "mono");
      if (inv.fiat_amount && inv.fiat_currency) {
        addKv("Фиатная цена", `${inv.fiat_amount} ${inv.fiat_currency} (курс ${inv.exchange_rate || "—"})`, "mono");
      }
      if (inv.promo_code) {
        addKv("Промокод", `${inv.promo_code} (-${inv.discount_amount_usdt || "0"} ${inv.asset})`, "mono");
      }
      addKv("Кошелёк", inv.wallet_address, "mono");
      if (inv.memo) addKv("Memo", inv.memo, "mono");
      if (inv.tx_hash) addKv("Последний TX", inv.tx_hash, "mono");
      if (inv.webhook_url) addKv("Webhook URL", inv.webhook_url, "mono");
      addKv("Создан", fmtTime(inv.created_at), "mono");
      body.appendChild(kv);

      if (inv.payments && inv.payments.length) {
        body.appendChild(el("div", "card-title", `Входящие переводы (${inv.payments.length})`));
        inv.payments.forEach((p) => {
          const row = el("div", "copy-block");
          row.appendChild(el("div", "mono", `${p.amount_usdt} ${inv.asset} · ${shortHash(p.tx_hash)}`));
          row.appendChild(el("div", "cell-sub", `${fmtTime(p.created_at)} ${p.payer_address || ""}`));
          body.appendChild(row);
        });
      }

      const openLink = el("a", "btn btn-sm", "Открыть страницу оплаты");
      openLink.href = inv.pay_url;
      openLink.target = "_blank";
      openLink.rel = "noopener noreferrer";
      foot.appendChild(openLink);

      if (inv.status === "pending" || inv.status === "partially_paid") {
        const cancelBtn = el("button", "btn btn-sm btn-danger", "Отменить счёт");
        cancelBtn.type = "button";
        cancelBtn.addEventListener("click", async () => {
          try {
            await apiFetch(`/api/v1/invoices/${encodeURIComponent(inv.id)}/cancel`, { method: "POST" });
            invoiceDialog.close();
            showToast("Счёт отменён");
            await loadAll();
          } catch (err) {
            showToast(err.message, true);
          }
        });
        foot.appendChild(cancelBtn);
      } else if (inv.status === "paid" && inv.webhook_url) {
        const whBtn = el("button", "btn btn-sm", "Повторить вебхук");
        whBtn.type = "button";
        whBtn.addEventListener("click", async () => {
          try {
            await apiFetch(`/api/v1/webhooks/${encodeURIComponent(inv.id)}/retry`, { method: "POST" });
            invoiceDialog.close();
            showToast("Вебхук отправлен повторно");
            await loadAll();
          } catch (err) {
            showToast(err.message, true);
          }
        });
        foot.appendChild(whBtn);
      }

      if (!invoiceDialog.open) invoiceDialog.showModal();
    } catch (err) {
      showToast(err.message || "Не удалось загрузить счёт", true);
    }
  }

  function renderInvoices(items) {
    const tbody = document.getElementById("invoices-tbody");
    clearChildren(tbody);
    const q = document.getElementById("search-invoices").value.trim().toLowerCase();
    const filtered = q
      ? items.filter((inv) =>
          (inv.order_id || "").toLowerCase().includes(q) ||
          (inv.id || "").toLowerCase().includes(q) ||
          (inv.memo || "").toLowerCase().includes(q) ||
          (inv.description || "").toLowerCase().includes(q)
        )
      : items;

    if (!filtered.length) {
      renderEmptyRow(
        tbody,
        6,
        q ? "Ничего не найдено" : "Счетов пока нет",
        q ? "Попробуйте изменить поисковый запрос или фильтр статуса." : "Создайте первый счёт, чтобы получить ссылку и QR-код для покупателя.",
        q ? "" : "+ Новый счёт",
        q ? null : openCreateInvoice
      );
      return;
    }

    filtered.forEach((inv) => {
      const tr = el("tr", "row-click");
      tr.addEventListener("click", (e) => {
        if (e.target.closest("a, button")) return;
        void openInvoiceInspector(inv.id);
      });

      const tdOrder = td("Заказ");
      tdOrder.appendChild(el("div", "cell-main", inv.order_id));
      tdOrder.appendChild(el("div", "cell-sub mono", inv.memo ? `Memo: ${inv.memo}` : shortHash(inv.id)));
      tr.appendChild(tdOrder);

      const tdAmt = td("Сумма", "mono");
      tdAmt.appendChild(el("div", "cell-main", `${inv.expected_amount_usdt} ${inv.asset}`));
      if (inv.status === "partially_paid") {
        tdAmt.appendChild(el("div", "cell-sub", `Оплачено ${inv.paid_amount_usdt}`));
      } else if (inv.fiat_amount && inv.fiat_currency) {
        tdAmt.appendChild(el("div", "cell-sub", `${inv.fiat_amount} ${inv.fiat_currency}`));
      } else if (inv.promo_code) {
        tdAmt.appendChild(el("div", "cell-sub", `Промокод ${inv.promo_code}`));
      }
      tr.appendChild(tdAmt);

      const tdNet = td("Сеть");
      tdNet.appendChild(el("span", "net-chip", netLabel(inv.network)));
      tr.appendChild(tdNet);

      const tdSt = td("Статус");
      tdSt.appendChild(el("span", `badge badge-${inv.status}`, statusLabel(inv.status)));
      tr.appendChild(tdSt);

      tr.appendChild(td("Создан", "mono muted text-sm", fmtTime(inv.created_at)));

      const tdAct = td("Действия", "col-actions");
      const wrap = el("div", "row-actions");
      const absUrl = inv.pay_url.startsWith("http") ? inv.pay_url : `${originBase}${inv.pay_url}`;
      const copyBtn = el("button", "btn btn-sm", "Ссылка");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => void copyText(absUrl, "Ссылка на счёт скопирована"));
      wrap.appendChild(copyBtn);

      const openBtn = el("button", "btn btn-sm btn-ghost", "Детали");
      openBtn.type = "button";
      openBtn.addEventListener("click", () => void openInvoiceInspector(inv.id));
      wrap.appendChild(openBtn);
      tdAct.appendChild(wrap);
      tr.appendChild(tdAct);

      tbody.appendChild(tr);
    });
  }

  function renderLinks(items) {
    const tbody = document.getElementById("links-tbody");
    clearChildren(tbody);
    if (!items.length) {
      renderEmptyRow(
        tbody,
        6,
        "Ссылок оплаты пока нет",
        "Создайте постоянную ссылку — покупатель сам выберет сеть и оплатит товар.",
        "+ Новая ссылка",
        openCreateLink
      );
      return;
    }

    items.forEach((lnk) => {
      const tr = el("tr");
      const tdTitle = td("Название");
      tdTitle.appendChild(el("div", "cell-main", lnk.title));
      const a = el("a", "cell-sub mono", lnk.url_path);
      a.href = lnk.url_path;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      tdTitle.appendChild(a);
      tr.appendChild(tdTitle);

      let priceText = "Свободная";
      if (lnk.pricing_mode === "fixed") {
        priceText = lnk.fiat_amount && lnk.fiat_currency
          ? `${lnk.fiat_amount} ${lnk.fiat_currency}`
          : `${lnk.amount_usdt || "—"} USDT`;
      }
      tr.appendChild(td("Цена", "mono", priceText));
      tr.appendChild(td("Сети", "cell-sub", (lnk.allowed_networks || []).map(netLabel).join(", ")));
      tr.appendChild(td("Оплаты", "mono", `${lnk.paid_invoices} / ${lnk.total_invoices}`));

      const tdSt = td("Статус");
      tdSt.appendChild(el("span", lnk.active ? "badge badge-active" : "badge", lnk.active ? "Активна" : "Пауза"));
      tr.appendChild(tdSt);

      const tdAct = td("Действия", "col-actions");
      const wrap = el("div", "row-actions");
      const copyBtn = el("button", "btn btn-sm", "Копировать");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => void copyText(`${originBase}${lnk.url_path}`, "Ссылка скопирована"));
      wrap.appendChild(copyBtn);

      const toggleBtn = el("button", "btn btn-sm btn-ghost", lnk.active ? "Пауза" : "Включить");
      toggleBtn.type = "button";
      toggleBtn.addEventListener("click", async () => {
        await apiFetch(`/api/v1/links/${encodeURIComponent(lnk.id)}/toggle`, { method: "POST" });
        showToast(lnk.active ? "Ссылка поставлена на паузу" : "Ссылка активирована");
        await loadAll();
      });
      wrap.appendChild(toggleBtn);

      const delBtn = el("button", "btn btn-sm btn-danger", "Удалить");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        await apiFetch(`/api/v1/links/${encodeURIComponent(lnk.id)}`, { method: "DELETE" });
        showToast("Ссылка удалена");
        await loadAll();
      });
      wrap.appendChild(delBtn);
      tdAct.appendChild(wrap);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  function renderChecksAndClaims(checks) {
    const tbody = document.getElementById("checks-tbody");
    const cbody = document.getElementById("claims-tbody");
    clearChildren(tbody);
    clearChildren(cbody);

    const allClaims = [];
    if (!checks.length) {
      renderEmptyRow(
        tbody,
        6,
        "Чеков пока нет",
        "Выпустите чек для раздачи бонусов или выплат с необязательным PIN-кодом.",
        "+ Выпустить чек",
        openCreateCheck
      );
    }

    checks.forEach((chk) => {
      (chk.claims || []).forEach((cl) => allClaims.push(cl));

      const tr = el("tr");
      const tdCode = td("Код");
      tdCode.appendChild(el("div", "cell-main mono", chk.code));
      const a = el("a", "cell-sub mono", chk.claim_url);
      a.href = chk.claim_url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      tdCode.appendChild(a);
      if (chk.has_pin) tdCode.appendChild(el("div", "cell-sub", "Защищён PIN-кодом"));
      tr.appendChild(tdCode);

      const tdNet = td("Сеть");
      tdNet.appendChild(el("span", "net-chip", netLabel(chk.network)));
      tr.appendChild(tdNet);

      tr.appendChild(td("Сумма", "mono", `${chk.amount_usdt} ${chk.asset}`));
      tr.appendChild(td("Активации", "mono", `${chk.activations_used} / ${chk.max_activations}`));

      const tdSt = td("Статус");
      tdSt.appendChild(el("span", `badge badge-${chk.status}`, statusLabel(chk.status)));
      tr.appendChild(tdSt);

      const tdAct = td("Действия", "col-actions");
      const wrap = el("div", "row-actions");
      const copyBtn = el("button", "btn btn-sm", "Копировать");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", () => void copyText(`${originBase}${chk.claim_url}`, "Ссылка на чек скопирована"));
      wrap.appendChild(copyBtn);

      if (chk.status === "active") {
        const delBtn = el("button", "btn btn-sm btn-danger", "Закрыть");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          await apiFetch(`/api/v1/checks/${encodeURIComponent(chk.id)}`, { method: "DELETE" });
          showToast("Чек закрыт");
          await loadAll();
        });
        wrap.appendChild(delBtn);
      }
      tdAct.appendChild(wrap);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });

    if (!allClaims.length) {
      renderEmptyRow(
        cbody,
        5,
        "Заявок на выплату нет",
        "Когда получатель активирует чек, его адрес появится здесь для ручной отправки.",
        "",
        null
      );
      return;
    }

    allClaims.forEach((cl) => {
      const tr = el("tr");
      tr.appendChild(td("Чек", "mono", cl.check_code || cl.check_id));

      const tdRec = td("Получатель");
      tdRec.appendChild(el("div", "mono", shortHash(cl.recipient_address)));
      if (cl.recipient_contact) tdRec.appendChild(el("div", "cell-sub", cl.recipient_contact));
      tr.appendChild(tdRec);

      tr.appendChild(td("Сумма", "mono", `${cl.amount_usdt} ${cl.asset || "USDT"}`));

      const tdSt = td("Статус");
      tdSt.appendChild(el("span", `badge badge-${cl.payout_status}`, statusLabel(cl.payout_status)));
      tr.appendChild(tdSt);

      const tdAct = td("Выплата", "col-actions");
      if (cl.payout_status === "pending") {
        const btn = el("button", "btn btn-sm btn-primary", "Отметить выплатой");
        btn.type = "button";
        btn.addEventListener("click", () => {
          markSentClaimId = cl.id;
          document.getElementById("sent-alert").classList.add("hidden");
          document.getElementById("sent-tx-hash").value = "";
          document.getElementById("sent-summary").textContent =
            `Выплата ${cl.amount_usdt} ${cl.asset || "USDT"} на адрес ${cl.recipient_address}`;
          markSentDialog.showModal();
        });
        tdAct.appendChild(btn);
      } else {
        tdAct.appendChild(el("span", "cell-sub mono", shortHash(cl.payout_tx_hash)));
      }
      tr.appendChild(tdAct);
      cbody.appendChild(tr);
    });
  }

  function renderPromos(promos) {
    const tbody = document.getElementById("promos-tbody");
    clearChildren(tbody);
    if (!promos.length) {
      renderEmptyRow(
        tbody,
        5,
        "Промокодов пока нет",
        "Добавьте скидку в процентах или фиксированной сумме для покупателей.",
        "+ Новый промокод",
        openCreatePromo
      );
      return;
    }

    promos.forEach((p) => {
      const tr = el("tr");
      tr.appendChild(td("Код", "mono cell-main", p.code));
      const discText = p.discount_type === "percent" ? `-${p.discount_value}%` : `-${p.discount_value} USDT`;
      tr.appendChild(td("Скидка", "mono", discText));
      tr.appendChild(
        td("Использования", "mono", `${p.uses_count} / ${p.max_uses !== null ? p.max_uses : "без лимита"}`)
      );

      const tdSt = td("Статус");
      tdSt.appendChild(el("span", p.active ? "badge badge-active" : "badge", p.active ? "Активен" : "Отключён"));
      tr.appendChild(tdSt);

      const tdAct = td("Действия", "col-actions");
      const wrap = el("div", "row-actions");
      const togBtn = el("button", "btn btn-sm btn-ghost", p.active ? "Отключить" : "Включить");
      togBtn.type = "button";
      togBtn.addEventListener("click", async () => {
        await apiFetch(`/api/v1/promos/${encodeURIComponent(p.id)}/toggle`, { method: "POST" });
        showToast(p.active ? "Промокод отключён" : "Промокод включён");
        await loadAll();
      });
      wrap.appendChild(togBtn);

      const delBtn = el("button", "btn btn-sm btn-danger", "Удалить");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        await apiFetch(`/api/v1/promos/${encodeURIComponent(p.id)}`, { method: "DELETE" });
        showToast("Промокод удалён");
        await loadAll();
      });
      wrap.appendChild(delBtn);
      tdAct.appendChild(wrap);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  function renderWebhooks(items) {
    const tbody = document.getElementById("webhooks-tbody");
    clearChildren(tbody);
    if (!items.length) {
      renderEmptyRow(
        tbody,
        8,
        "Вебхуков пока не было",
        "Укажите Webhook URL при создании счёта — здесь появится история каждой попытки доставки.",
        "",
        null
      );
      return;
    }

    items.forEach((wh) => {
      const tr = el("tr");
      tr.appendChild(td("Объект", "mono", shortHash(wh.invoice_id)));
      tr.appendChild(td("Событие", "mono", wh.event));
      tr.appendChild(td("Адрес", "mono text-sm", wh.target_url));
      tr.appendChild(td("HTTP", "mono", wh.status_code !== null ? String(wh.status_code) : "ERR"));
      tr.appendChild(td("Попытка", "mono", `#${wh.attempt}`));

      const tdSt = td("Статус");
      tdSt.appendChild(
        el("span", wh.success ? "badge badge-paid" : "badge badge-fail", wh.success ? "Доставлен" : (wh.error_message || "Ошибка"))
      );
      tr.appendChild(tdSt);
      tr.appendChild(td("Время", "mono muted text-sm", fmtTime(wh.created_at)));

      const tdAct = td("Действие", "col-actions");
      if (wh.event.startsWith("invoice.")) {
        const retryBtn = el("button", "btn btn-sm", "Повторить");
        retryBtn.type = "button";
        retryBtn.addEventListener("click", async () => {
          await apiFetch(`/api/v1/webhooks/${encodeURIComponent(wh.invoice_id)}/retry`, { method: "POST" });
          showToast("Повторная отправка запущена");
          await loadAll();
        });
        tdAct.appendChild(retryBtn);
      } else {
        tdAct.appendChild(el("span", "cell-sub", "—"));
      }
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  async function loadAll() {
    try {
      const net = document.getElementById("filter-network").value;
      const qs = new URLSearchParams();
      if (net) qs.set("network", net);
      if (activeStatus) qs.set("status", activeStatus);
      const query = qs.toString() ? `?${qs.toString()}` : "";

      const [stats, invoices, links, checks, promos, webhooks, ratesSnap] = await Promise.all([
        apiFetch("/api/v1/stats"),
        apiFetch(`/api/v1/invoices${query}`),
        apiFetch("/api/v1/links"),
        apiFetch("/api/v1/checks"),
        apiFetch("/api/v1/promos"),
        apiFetch("/api/v1/webhooks"),
        fetch("/api/v1/rates").then((r) => (r.ok ? r.json() : null)).catch(() => null),
      ]);
      lastInvoices = invoices;
      renderStats(stats, ratesSnap);
      renderInvoices(invoices);
      renderLinks(links);
      renderChecksAndClaims(checks);
      renderPromos(promos);
      renderWebhooks(webhooks);
      showApp();
    } catch (err) {
      if (err.message === "UNAUTHORIZED") {
        sessionStorage.removeItem(SESSION_KEY);
        apiKey = "";
        showAuth("Неверный API_KEY или сессия истекла.");
      } else {
        showToast(err.message || "Ошибка обновления данных", true);
      }
    }
  }

  // Navigation
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".nav-item").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeTab = btn.getAttribute("data-tab");
      ["invoices", "links", "checks", "promos", "webhooks", "sdk"].forEach((id) => {
        document.getElementById(`tab-${id}`).classList.toggle("hidden", id !== activeTab);
      });
      const meta = TAB_META[activeTab];
      if (meta) {
        document.getElementById("stage-title").textContent = meta.title;
        document.getElementById("stage-sub").textContent = meta.sub;
        exportCsvBtn.classList.toggle("hidden", !meta.showCsv);
        if (meta.cta) {
          primaryBtn.textContent = meta.cta;
          primaryBtn.classList.remove("hidden");
        } else {
          primaryBtn.classList.add("hidden");
        }
      }
    });
  });

  // Segmented status tabs
  document.querySelectorAll(".seg-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".seg-tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      activeStatus = tab.getAttribute("data-status") || "";
      void loadAll();
    });
  });

  document.getElementById("search-invoices").addEventListener("input", () => renderInvoices(lastInvoices));
  document.getElementById("filter-network").addEventListener("change", () => void loadAll());
  document.getElementById("refresh-btn").addEventListener("click", async () => {
    await loadAll();
    showToast("Данные обновлены");
  });

  document.getElementById("logout-btn").addEventListener("click", () => {
    sessionStorage.removeItem(SESSION_KEY);
    apiKey = "";
    showAuth("");
  });

  document.getElementById("lnk-mode").addEventListener("change", (e) => {
    document.getElementById("lnk-price-group").classList.toggle("hidden", e.target.value === "open");
  });

  exportCsvBtn.addEventListener("click", async () => {
    try {
      const res = await fetch("/api/v1/invoices/export.csv", { headers: { "X-API-Key": apiKey } });
      if (!res.ok) return;
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "zerofee-invoices.csv";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast("CSV-выгрузка скачана");
    } catch {
      showToast("Ошибка скачивания CSV", true);
    }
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
    const submitBtn = document.getElementById("create-inv-submit");
    box.classList.add("hidden");
    submitBtn.disabled = true;

    try {
      const amount = document.getElementById("inv-amount").value.trim().replace(",", ".");
      const currency = document.getElementById("inv-currency").value;
      const orderInput = document.getElementById("inv-order").value.trim();
      const orderId = orderInput || `order_${Date.now().toString(36)}`;

      const body = {
        order_id: orderId,
        network: selectedInvNet,
      };
      if (currency === "RUB" || currency === "USD" || currency === "EUR") {
        body.fiat_currency = currency;
        body.fiat_amount = amount;
      } else {
        body.amount_usdt = amount;
      }

      const promo = document.getElementById("inv-promo").value.trim();
      const desc = document.getElementById("inv-desc").value.trim();
      const wh = document.getElementById("inv-webhook").value.trim();
      if (promo) body.promo_code = promo;
      if (desc) body.description = desc;
      if (wh) body.webhook_url = wh;

      const created = await apiFetch("/api/v1/invoices", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      createInvoiceDialog.close();
      document.getElementById("inv-amount").value = "";
      document.getElementById("inv-desc").value = "";
      document.getElementById("inv-order").value = "";
      document.getElementById("inv-promo").value = "";
      document.getElementById("inv-webhook").value = "";
      showToast(`Счёт создан: ${created.expected_amount_usdt} ${created.asset}`);
      await loadAll();
      await openInvoiceInspector(created.id);
    } catch (err) {
      box.textContent = err.message;
      box.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
    }
  });

  document.getElementById("link-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = document.getElementById("link-alert");
    box.classList.add("hidden");
    try {
      const nets = Array.from(document.querySelectorAll('input[name="lnk-net"]:checked')).map((i) => i.value);
      const mode = document.getElementById("lnk-mode").value;
      const body = {
        slug: document.getElementById("lnk-slug").value.trim().toLowerCase(),
        title: document.getElementById("lnk-title").value.trim(),
        pricing_mode: mode,
        allowed_networks: nets,
      };
      const desc = document.getElementById("lnk-desc").value.trim();
      if (desc) body.description = desc;
      if (mode === "fixed") {
        const cur = document.getElementById("lnk-currency").value;
        const amt = document.getElementById("lnk-amount").value.trim().replace(",", ".");
        if (cur === "USDT") body.amount_usdt = amt;
        else { body.fiat_currency = cur; body.fiat_amount = amt; }
      }
      const created = await apiFetch("/api/v1/links", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      createLinkDialog.close();
      document.getElementById("lnk-slug").value = "";
      document.getElementById("lnk-title").value = "";
      document.getElementById("lnk-amount").value = "";
      document.getElementById("lnk-desc").value = "";
      showToast(`Ссылка создана: ${created.url_path}`);
      await loadAll();
    } catch (err) {
      box.textContent = err.message;
      box.classList.remove("hidden");
    }
  });

  document.getElementById("check-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = document.getElementById("check-alert");
    box.classList.add("hidden");
    try {
      const body = {
        network: document.getElementById("chk-network").value,
        amount_usdt: document.getElementById("chk-amount").value.trim().replace(",", "."),
        max_activations: Number(document.getElementById("chk-max").value || 1),
      };
      const pin = document.getElementById("chk-pin").value.trim();
      const desc = document.getElementById("chk-desc").value.trim();
      if (pin) body.pin_code = pin;
      if (desc) body.description = desc;

      const created = await apiFetch("/api/v1/checks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      createCheckDialog.close();
      document.getElementById("chk-amount").value = "";
      document.getElementById("chk-pin").value = "";
      document.getElementById("chk-desc").value = "";
      showToast(`Чек выпущен: ${created.code}`);
      await loadAll();
    } catch (err) {
      box.textContent = err.message;
      box.classList.remove("hidden");
    }
  });

  document.getElementById("promo-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const box = document.getElementById("promo-alert");
    box.classList.add("hidden");
    try {
      const body = {
        code: document.getElementById("prm-code").value.trim().toUpperCase(),
        discount_type: document.getElementById("prm-type").value,
        discount_value: document.getElementById("prm-value").value.trim().replace(",", "."),
      };
      const maxRaw = document.getElementById("prm-max").value.trim();
      if (maxRaw) body.max_uses = Number(maxRaw);

      const created = await apiFetch("/api/v1/promos", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      createPromoDialog.close();
      document.getElementById("prm-code").value = "";
      document.getElementById("prm-value").value = "";
      document.getElementById("prm-max").value = "";
      showToast(`Промокод ${created.code} создан`);
      await loadAll();
    } catch (err) {
      box.textContent = err.message;
      box.classList.remove("hidden");
    }
  });

  document.getElementById("mark-sent-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (markSentClaimId === null) return;
    const box = document.getElementById("sent-alert");
    box.classList.add("hidden");
    try {
      const tx = document.getElementById("sent-tx-hash").value.trim();
      await apiFetch(`/api/v1/checks/claims/${markSentClaimId}/mark-sent`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ payout_tx_hash: tx }),
      });
      markSentDialog.close();
      markSentClaimId = null;
      showToast("Выплата отмечена");
      await loadAll();
    } catch (err) {
      box.textContent = err.message;
      box.classList.remove("hidden");
    }
  });

  if (apiKey) void loadAll();
  else showAuth("");
})();
