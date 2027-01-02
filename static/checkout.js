/* ZeroFee Pay v3.0 Hosted Checkout — SSE live updates, partial payments, RU/EN, light default. */
(function () {
  "use strict";

  const THEME_KEY = "zerofee_ui_theme";
  const parts = window.location.pathname.split("/").filter(Boolean);
  const invoiceId = parts[parts.length - 1] || "";

  let currentInvoice = null;
  let timerHandle = null;
  let eventSource = null;
  let lang = "ru";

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

  const I18N = {
    ru: {
      sub: "Прямой перевод без комиссий шлюза",
      notFound: "Счёт не найден",
      orderFallback: "Оплата заказа",
      amountCaption: "К переводу",
      amountCaptionRem: "Осталось доплатить",
      copyAmount: "Скопировать сумму",
      openTonkeeper: "Открыть в Tonkeeper",
      qrCaption: "Сканируйте в кошельке",
      walletLabel: "Адрес кошелька получателя",
      memoLabel: "Обязательный Memo / Комментарий",
      copy: "Копировать",
      copied: "Скопировано",
      copyFail: "Ошибка",
      paidBox: "Платёж подтверждён в блокчейне. Можно закрыть страницу.",
      returnBtn: "Вернуться в магазин",
      leftPrefix: "Осталось:",
      statusPrefix: "Статус:",
      receivedPrefix: "Получено:",
      remainingPrefix: "Осталось:",
      promoPrefix: "Скидка по промокоду",
      step1: "Скопируйте адрес и точную сумму",
      step2: "Отправьте перевод из вашего кошелька",
      step3: "Статус обновится автоматически",
      statusMap: {
        pending: "Ожидает оплаты",
        partially_paid: "Частично оплачен",
        paid: "Оплачено",
        expired: "Время истекло",
        cancelled: "Отменён",
      },
      noteTon: "Укажите точный Memo в комментарии к переводу USDT (сеть TON), чтобы платёж определился автоматически.",
      noteTonNative: "Отправьте точную сумму в нативном TON с обязательным Memo в комментарии.",
      noteExact: "Переведите точную сумму с учётом знаков после запятой. Комиссию сети оплачивает отправитель.",
      toggleLabel: "EN",
    },
    en: {
      sub: "Direct peer-to-peer transfer, 0% gateway fee",
      notFound: "Invoice not found",
      orderFallback: "Order payment",
      amountCaption: "Amount due",
      amountCaptionRem: "Remaining amount",
      copyAmount: "Copy amount",
      openTonkeeper: "Open in Tonkeeper",
      qrCaption: "Scan in your wallet",
      walletLabel: "Recipient wallet address",
      memoLabel: "Required Memo / Comment",
      copy: "Copy",
      copied: "Copied",
      copyFail: "Failed",
      paidBox: "Payment confirmed on-chain. You may close this page.",
      returnBtn: "Return to store",
      leftPrefix: "Time left:",
      statusPrefix: "Status:",
      receivedPrefix: "Received:",
      remainingPrefix: "Remaining:",
      promoPrefix: "Promo discount",
      step1: "Copy the address and exact amount",
      step2: "Send the transfer from your wallet",
      step3: "Status updates automatically",
      statusMap: {
        pending: "Awaiting payment",
        partially_paid: "Partially paid",
        paid: "Paid",
        expired: "Expired",
        cancelled: "Cancelled",
      },
      noteTon: "Include the exact Memo above in your USDT (TON) transfer comment so the payment matches automatically.",
      noteTonNative: "Send the exact native TON amount with the required Memo comment.",
      noteExact: "Send the exact amount including trailing micro-digits. Network gas fees are paid by the sender.",
      toggleLabel: "RU",
    },
  };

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

  function isSafeTonkeeperHref(url) {
    return typeof url === "string" && url.startsWith("https://app.tonkeeper.com/transfer/");
  }

  function networkLabel(network) {
    if (network === "TON") return "USDT / TON";
    if (network === "TON_NATIVE") return "TON Native";
    if (network === "BEP20") return "USDT / BEP20";
    return "USDT / TRC20";
  }

  function bindCopy(btnId, getText) {
    const btn = document.getElementById(btnId);
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(getText());
        btn.textContent = I18N[lang].copied;
        setTimeout(() => {
          btn.textContent = I18N[lang][btnId === "copy-amount" ? "copyAmount" : "copy"];
        }, 1500);
      } catch {
        btn.textContent = I18N[lang].copyFail;
      }
    });
  }

  function updateCountdown() {
    const timerEl = document.getElementById("co-timer");
    const t = I18N[lang];
    if (!currentInvoice) return;
    if (currentInvoice.status !== "pending" && currentInvoice.status !== "partially_paid") {
      timerEl.textContent = `${t.statusPrefix} ${t.statusMap[currentInvoice.status] || currentInvoice.status}`;
      return;
    }
    const left = Math.max(0, currentInvoice.expires_at - Math.floor(Date.now() / 1000));
    const min = String(Math.floor(left / 60)).padStart(2, "0");
    const sec = String(left % 60).padStart(2, "0");
    timerEl.textContent = `${t.leftPrefix} ${min}:${sec}`;
  }

  function applyStaticLabels() {
    const t = I18N[lang];
    document.getElementById("co-sub").textContent = t.sub;
    document.getElementById("co-error-text").textContent = t.notFound;
    document.getElementById("copy-amount").textContent = t.copyAmount;
    document.getElementById("tonkeeper-btn").textContent = t.openTonkeeper;
    document.getElementById("qr-caption").textContent = t.qrCaption;
    document.getElementById("co-wallet-label").textContent = t.walletLabel;
    document.getElementById("co-memo-label").textContent = t.memoLabel;
    document.getElementById("copy-wallet").textContent = t.copy;
    document.getElementById("copy-memo").textContent = t.copy;
    document.getElementById("co-paid-box").textContent = t.paidBox;
    document.getElementById("co-return-link").textContent = t.returnBtn;
    document.getElementById("lang-toggle").textContent = t.toggleLabel;
    document.getElementById("step-1-text").textContent = t.step1;
    document.getElementById("step-2-text").textContent = t.step2;
    document.getElementById("step-3-text").textContent = t.step3;
  }

  function dueAmountText(inv) {
    return inv.status === "partially_paid" ? inv.remaining_amount_usdt : inv.expected_amount_usdt;
  }

  function render(inv) {
    const prevKey = currentInvoice ? `${currentInvoice.status}:${currentInvoice.paid_amount_usdt}` : "";
    const nextKey = `${inv.status}:${inv.paid_amount_usdt}`;
    currentInvoice = inv;
    const t = I18N[lang];
    applyStaticLabels();

    document.getElementById("co-error").classList.add("hidden");
    document.getElementById("co-content").classList.remove("hidden");

    document.getElementById("co-network").textContent = networkLabel(inv.network);
    document.getElementById("co-desc").textContent = inv.description || t.orderFallback;

    const isPartial = inv.status === "partially_paid";
    document.getElementById("co-amount-caption").textContent = isPartial ? t.amountCaptionRem : t.amountCaption;
    document.getElementById("co-amount").textContent = `${dueAmountText(inv)} ${inv.asset || "USDT"}`;
    document.getElementById("co-wallet").textContent = inv.wallet_address;
    document.getElementById("co-invoice-id").textContent = inv.id;

    const fiatEl = document.getElementById("co-fiat-note");
    if (inv.fiat_amount && inv.fiat_currency) {
      fiatEl.textContent = `${inv.fiat_amount} ${inv.fiat_currency} -> ${inv.expected_amount_usdt} ${inv.asset} (${inv.exchange_rate || "live"})`;
      fiatEl.classList.remove("hidden");
    } else {
      fiatEl.classList.add("hidden");
    }

    const promoEl = document.getElementById("co-promo-note");
    if (inv.promo_code && inv.discount_amount_usdt) {
      promoEl.textContent = `${t.promoPrefix} ${inv.promo_code}: -${inv.discount_amount_usdt} ${inv.asset}`;
      promoEl.classList.remove("hidden");
    } else {
      promoEl.classList.add("hidden");
    }

    const partialBox = document.getElementById("co-partial-box");
    if (isPartial) {
      partialBox.classList.remove("hidden");
      document.getElementById("co-partial-received").textContent = `${t.receivedPrefix} ${inv.paid_amount_usdt} ${inv.asset}`;
      document.getElementById("co-partial-left").textContent = `${t.remainingPrefix} ${inv.remaining_amount_usdt} ${inv.asset}`;
      const pct = Math.min(100, Math.max(2, Math.round((Number(inv.paid_amount_usdt) / Number(inv.expected_amount_usdt)) * 100)));
      document.getElementById("co-partial-fill").style.width = `${pct}%`;
    } else {
      partialBox.classList.add("hidden");
    }

    const qrImg = document.getElementById("qr-img");
    if (inv.qr_url && isSafeHref(inv.qr_url)) {
      const targetSrc = prevKey && prevKey !== nextKey ? `${inv.qr_url}?v=${encodeURIComponent(nextKey)}` : inv.qr_url;
      if (qrImg.getAttribute("src") !== targetSrc) qrImg.setAttribute("src", targetSrc);
    }

    const tkBtn = document.getElementById("tonkeeper-btn");
    if ((inv.status === "pending" || isPartial) && isSafeTonkeeperHref(inv.wallet_uri)) {
      tkBtn.href = inv.wallet_uri;
      tkBtn.classList.remove("hidden");
    } else {
      tkBtn.classList.add("hidden");
    }

    const statusEl = document.getElementById("co-status");
    statusEl.textContent = t.statusMap[inv.status] || inv.status;
    statusEl.className = `badge badge-${inv.status}`;

    const memoBox = document.getElementById("co-memo-box");
    const noteEl = document.getElementById("co-note");
    if ((inv.network === "TON" || inv.network === "TON_NATIVE") && inv.memo) {
      memoBox.classList.remove("hidden");
      document.getElementById("co-memo").textContent = inv.memo;
      noteEl.textContent = inv.network === "TON_NATIVE" ? t.noteTonNative : t.noteTon;
    } else {
      memoBox.classList.add("hidden");
      noteEl.textContent = t.noteExact;
    }

    document.getElementById("co-paid-box").classList.toggle("hidden", inv.status !== "paid");
    noteEl.classList.toggle("hidden", inv.status === "paid");
    document.getElementById("co-steps").classList.toggle("hidden", inv.status === "paid");

    const ret = document.getElementById("co-return-link");
    if (inv.status === "paid" && isSafeHref(inv.return_url)) {
      ret.href = inv.return_url;
      ret.classList.remove("hidden");
    } else {
      ret.classList.add("hidden");
    }

    updateCountdown();
  }

  function startSseOrPoll() {
    if ("EventSource" in window) {
      try {
        eventSource = new EventSource(`/api/v1/public/invoices/${encodeURIComponent(invoiceId)}/events`);
        eventSource.onmessage = (ev) => {
          try {
            const inv = JSON.parse(ev.data);
            render(inv);
            if (inv.status === "paid" || inv.status === "expired" || inv.status === "cancelled") {
              eventSource.close();
            }
          } catch {
            // Ignore malformed event
          }
        };
        eventSource.onerror = () => {
          if (eventSource) {
            eventSource.close();
            eventSource = null;
          }
          setTimeout(pollOnce, 4000);
        };
        return;
      } catch {
        // Fallback to polling
      }
    }
    void pollOnce();
  }

  async function pollOnce() {
    try {
      const res = await fetch(`/api/v1/public/invoices/${encodeURIComponent(invoiceId)}`);
      if (!res.ok) {
        document.getElementById("co-content").classList.add("hidden");
        document.getElementById("co-error").classList.remove("hidden");
        return;
      }
      const inv = await res.json();
      render(inv);
      if (inv.status === "pending" || inv.status === "partially_paid") {
        setTimeout(pollOnce, 4000);
      }
    } catch {
      setTimeout(pollOnce, 6000);
    }
  }

  document.getElementById("lang-toggle").addEventListener("click", () => {
    lang = lang === "ru" ? "en" : "ru";
    if (currentInvoice) render(currentInvoice);
    else applyStaticLabels();
  });

  bindCopy("copy-amount", () => (currentInvoice ? dueAmountText(currentInvoice) : ""));
  bindCopy("copy-wallet", () => (currentInvoice ? currentInvoice.wallet_address : ""));
  bindCopy("copy-memo", () => (currentInvoice && currentInvoice.memo ? currentInvoice.memo : ""));

  timerHandle = setInterval(updateCountdown, 1000);
  void timerHandle;
  void pollOnce();
  startSseOrPoll();
})();
