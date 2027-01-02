/* ZeroFee Pay v3.0 Crypto Check Claim Page — light default, zero innerHTML, zero emojis. */
(function () {
  "use strict";

  const THEME_KEY = "zerofee_ui_theme";
  const parts = window.location.pathname.split("/").filter(Boolean);
  const code = parts[parts.length - 1] || "";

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

  function statusText(st) {
    if (st === "active") return "Активен";
    if (st === "claimed") return "Исчерпан";
    if (st === "expired") return "Истёк";
    return st;
  }

  async function init() {
    document.getElementById("chk-code-label").textContent = code;
    try {
      const res = await fetch(`/api/v1/public/checks/${encodeURIComponent(code)}`);
      if (!res.ok) {
        document.getElementById("chk-error").classList.remove("hidden");
        return;
      }
      const data = await res.json();
      document.getElementById("chk-net-tag").textContent = data.network === "TON_NATIVE" ? "TON Native" : data.network;
      document.getElementById("chk-title").textContent = data.description || "Получение выплаты по чеку";
      document.getElementById("chk-amount").textContent = `${data.amount_usdt} ${data.asset}`;
      document.getElementById("chk-left").textContent = `Осталось активаций: ${data.activations_left} из ${data.max_activations}`;

      const stEl = document.getElementById("chk-status");
      stEl.textContent = statusText(data.status);
      stEl.className = `badge badge-${data.status}`;

      document.getElementById("chk-pin-field").classList.toggle("hidden", !data.has_pin);
      document.getElementById("chk-claim-form").classList.toggle("hidden", data.status !== "active" || data.activations_left <= 0);
      document.getElementById("chk-content").classList.remove("hidden");
    } catch {
      document.getElementById("chk-error").classList.remove("hidden");
    }
  }

  document.getElementById("chk-claim-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("chk-submit-err");
    const okBox = document.getElementById("chk-claim-ok");
    const btn = document.getElementById("chk-submit-btn");
    errBox.classList.add("hidden");
    okBox.classList.add("hidden");
    btn.disabled = true;

    try {
      const payload = {
        recipient_address: document.getElementById("claim-addr").value.trim(),
      };
      const contact = document.getElementById("claim-contact").value.trim();
      const pin = document.getElementById("claim-pin").value.trim();
      if (contact) payload.recipient_contact = contact;
      if (pin) payload.pin_code = pin;

      const res = await fetch(`/api/v1/public/checks/${encodeURIComponent(code)}/claim`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);

      okBox.textContent = `Чек активирован. Заявка #${data.claim_id} на ${data.amount_usdt} ${data.asset} (${data.network}) отправлена владельцу на выплату.`;
      okBox.classList.remove("hidden");
      document.getElementById("chk-claim-form").classList.add("hidden");
      document.getElementById("chk-status").textContent = "Заявка создана";
      document.getElementById("chk-status").className = "badge";
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
      btn.disabled = false;
    }
  });

  void init();
})();
