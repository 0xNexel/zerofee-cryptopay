/* ZeroFee Pay v3.0 Payment Link Selector — light default, zero innerHTML, zero emojis. */
(function () {
  "use strict";

  const THEME_KEY = "zerofee_ui_theme";
  const parts = window.location.pathname.split("/").filter(Boolean);
  const slug = parts[parts.length - 1] || "";

  let linkData = null;
  let selectedNet = "";
  let appliedPromo = "";

  function initTheme() {
    const btn = document.getElementById("theme-toggle");
    function apply(mode) {
      document.documentElement.setAttribute("data-theme", mode);
      btn.textContent = mode === "dark" ? "Светлая" : "Тёмная";
    }
    const saved = localStorage.getItem(THEME_KEY);
    apply(saved === "dark" ? "dark" : "light");
    btn.addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      localStorage.setItem(THEME_KEY, next);
      apply(next);
    });
  }
  initTheme();

  const NET_META = {
    TON: { title: "TON USDT", sub: "Jetton, Memo, низкая комиссия" },
    TON_NATIVE: { title: "TON Native", sub: "Монета TON, Memo" },
    TRC20: { title: "TRON TRC20", sub: "USDT, точная сумма" },
    BEP20: { title: "BSC BEP20", sub: "USDT, сеть BNB Chain" },
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function renderPills(networks) {
    const wrap = document.getElementById("net-pills");
    while (wrap.firstChild) wrap.removeChild(wrap.firstChild);

    networks.forEach((net, idx) => {
      const meta = NET_META[net] || { title: net, sub: "" };
      const btn = el("button", idx === 0 ? "net-choice active" : "net-choice");
      btn.type = "button";
      btn.setAttribute("data-net", net);
      btn.appendChild(el("span", "net-choice-title", meta.title));
      btn.appendChild(el("span", "net-choice-sub", meta.sub));
      btn.addEventListener("click", () => {
        selectedNet = net;
        wrap.querySelectorAll(".net-choice").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        updatePreview();
      });
      wrap.appendChild(btn);
    });
    selectedNet = networks[0] || "";
  }

  function updatePreview() {
    if (!linkData || linkData.pricing_mode !== "fixed") return;
    const preview = document.getElementById("lnk-rate-preview");
    const asset = selectedNet === "TON_NATIVE" ? "TON" : "USDT";
    if (linkData.fiat_amount && linkData.fiat_currency) {
      const rate = linkData.rates ? linkData.rates[`${asset}_${linkData.fiat_currency}`] : null;
      preview.textContent = rate
        ? `Пересчёт в ${asset} по курсу 1 ${asset} = ${rate} ${linkData.fiat_currency}`
        : `Оплата в ${asset}`;
    } else if (linkData.amount_usdt) {
      preview.textContent = asset === "TON" && linkData.rates && linkData.rates.TON_USD
        ? `Пересчёт в TON по курсу 1 TON = ${linkData.rates.TON_USD} USD`
        : "Прямой перевод без комиссии шлюза";
    }
  }

  document.getElementById("promo-apply-btn").addEventListener("click", async () => {
    const msg = document.getElementById("promo-msg");
    const code = document.getElementById("promo-input").value.trim().toUpperCase();
    msg.classList.add("hidden");
    appliedPromo = "";
    if (!code) return;

    const previewAmt = (linkData && linkData.amount_usdt) ? linkData.amount_usdt : "100";
    try {
      const res = await fetch(
        `/api/v1/public/promos/preview?code=${encodeURIComponent(code)}&amount=${encodeURIComponent(previewAmt)}`
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || "Промокод недействителен");
      appliedPromo = data.code;
      msg.className = "promo-msg promo-ok";
      msg.textContent = `Применён ${data.code} — скидка ${data.discount_amount} на каждые ${data.original_amount}`;
    } catch (err) {
      msg.className = "promo-msg promo-err";
      msg.textContent = err.message;
    }
  });

  async function init() {
    document.getElementById("lnk-slug-label").textContent = `/l/${slug}`;
    try {
      const res = await fetch(`/api/v1/public/links/${encodeURIComponent(slug)}`);
      if (!res.ok) {
        document.getElementById("lnk-error").classList.remove("hidden");
        return;
      }
      linkData = await res.json();
      document.getElementById("lnk-title").textContent = linkData.title;
      document.getElementById("lnk-desc").textContent = linkData.description || "Выберите сеть для создания счёта.";
      document.getElementById("lnk-rate-source").textContent = `Курс: ${linkData.rates_source}`;

      if (linkData.pricing_mode === "fixed") {
        document.getElementById("lnk-fixed-box").classList.remove("hidden");
        document.getElementById("lnk-open-group").classList.add("hidden");
        document.getElementById("lnk-fixed-price").textContent =
          linkData.fiat_amount && linkData.fiat_currency
            ? `${linkData.fiat_amount} ${linkData.fiat_currency}`
            : `${linkData.amount_usdt} USDT`;
      } else {
        document.getElementById("lnk-fixed-box").classList.add("hidden");
        document.getElementById("lnk-open-group").classList.remove("hidden");
      }

      renderPills(linkData.allowed_networks || []);
      updatePreview();
      document.getElementById("lnk-content").classList.remove("hidden");
    } catch {
      document.getElementById("lnk-error").classList.remove("hidden");
    }
  }

  document.getElementById("lnk-checkout-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("lnk-submit-err");
    const submitBtn = document.getElementById("lnk-submit-btn");
    errBox.classList.add("hidden");
    submitBtn.disabled = true;

    try {
      const payload = { network: selectedNet };
      const note = document.getElementById("buyer-note").value.trim();
      const promoTyped = document.getElementById("promo-input").value.trim().toUpperCase();
      if (note) payload.buyer_note = note;
      if (appliedPromo || promoTyped) payload.promo_code = appliedPromo || promoTyped;
      if (linkData && linkData.pricing_mode === "open") {
        payload.amount = document.getElementById("buyer-amount").value.trim().replace(",", ".");
        payload.currency = document.getElementById("buyer-currency").value;
      }

      const res = await fetch(`/api/v1/public/links/${encodeURIComponent(slug)}/checkout`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.pay_url && data.pay_url.startsWith("/pay/")) {
        window.location.href = data.pay_url;
      }
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
      submitBtn.disabled = false;
    }
  });

  void init();
})();
