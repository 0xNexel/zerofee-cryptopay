/* ZeroFee CryptoPay Hosted Checkout — zero innerHTML, safe URL validation. */
(function () {
  "use strict";

  const parts = window.location.pathname.split("/").filter(Boolean);
  const invoiceId = parts[parts.length - 1] || "";

  let currentInvoice = null;
  let timerHandle = null;

  function isSafeHref(url) {
    if (!url) return false;
    if (url.startsWith("/") && !url.startsWith("//")) return true;
    try {
      const u = new URL(url, window.location.origin);
      return u.protocol === "http:" || u.protocol === "https:";
    } catch {
      return false;
    }
  }

  function bindCopy(btnId, getText) {
    const btn = document.getElementById(btnId);
    const orig = btn.textContent;
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(getText());
        btn.textContent = "Скопировано ✓";
        setTimeout(() => { btn.textContent = orig; }, 1600);
      } catch {
        btn.textContent = "Не удалось";
      }
    });
  }

  function updateCountdown() {
    const timerEl = document.getElementById("co-timer");
    if (!currentInvoice) return;
    if (currentInvoice.status !== "pending") {
      timerEl.textContent = `Статус: ${currentInvoice.status.toUpperCase()}`;
      return;
    }
    const left = Math.max(0, currentInvoice.expires_at - Math.floor(Date.now() / 1000));
    const min = String(Math.floor(left / 60)).padStart(2, "0");
    const sec = String(left % 60).padStart(2, "0");
    timerEl.textContent = `Осталось: ${min}:${sec}`;
  }

  function render(inv) {
    currentInvoice = inv;
    document.getElementById("co-error").classList.add("hidden");
    document.getElementById("co-content").classList.remove("hidden");

    const netEl = document.getElementById("co-network");
    netEl.textContent = inv.network === "TON" ? "USDT • TON" : "USDT • TRC20";
    netEl.className = inv.network === "TON" ? "badge badge-ton" : "badge badge-trc20";

    document.getElementById("co-desc").textContent = inv.description || "Оплата заказа";
    document.getElementById("co-amount").textContent = `${inv.expected_amount_usdt} USDT`;
    document.getElementById("co-wallet").textContent = inv.wallet_address;
    document.getElementById("co-invoice-id").textContent = inv.id;

    const statusEl = document.getElementById("co-status");
    const labelMap = {
      pending: "Ожидает оплаты",
      paid: "Оплачено",
      expired: "Время истекло",
      cancelled: "Отменён",
    };
    statusEl.textContent = labelMap[inv.status] || inv.status;
    statusEl.className = `badge badge-${inv.status}`;

    const memoBox = document.getElementById("co-memo-box");
    const noteEl = document.getElementById("co-note");
    if (inv.network === "TON" && inv.memo) {
      memoBox.classList.remove("hidden");
      document.getElementById("co-memo").textContent = inv.memo;
      noteEl.textContent =
        "Обязательно укажите Memo выше в комментарии к переводу USDT (сеть TON) — без него платёж не определится автоматически.";
    } else {
      memoBox.classList.add("hidden");
      noteEl.textContent =
        "Переведите точную сумму с учётом последних знаков после запятой (сеть TRON TRC20). Комиссию сети оплачивает отправитель.";
    }

    const paidBox = document.getElementById("co-paid-box");
    paidBox.classList.toggle("hidden", inv.status !== "paid");
    noteEl.classList.toggle("hidden", inv.status === "paid");

    const ret = document.getElementById("co-return-link");
    if (inv.status === "paid" && isSafeHref(inv.return_url)) {
      ret.href = inv.return_url;
      ret.classList.remove("hidden");
    } else {
      ret.classList.add("hidden");
    }

    updateCountdown();
  }

  async function poll() {
    try {
      const res = await fetch(`/api/v1/public/invoices/${encodeURIComponent(invoiceId)}`);
      if (!res.ok) {
        document.getElementById("co-content").classList.add("hidden");
        document.getElementById("co-error").classList.remove("hidden");
        return;
      }
      const inv = await res.json();
      render(inv);
      if (inv.status === "pending") {
        setTimeout(poll, 5000);
      }
    } catch {
      setTimeout(poll, 6000);
    }
  }

  bindCopy("copy-amount", () => currentInvoice ? currentInvoice.expected_amount_usdt : "");
  bindCopy("copy-wallet", () => currentInvoice ? currentInvoice.wallet_address : "");
  bindCopy("copy-memo", () => (currentInvoice && currentInvoice.memo) ? currentInvoice.memo : "");

  poll();
  timerHandle = setInterval(updateCountdown, 1000);
  window.addEventListener("beforeunload", () => { if (timerHandle) clearInterval(timerHandle); });
})();
