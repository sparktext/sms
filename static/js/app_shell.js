// Side menu, availability, call reminders, Ctrl+K quick search (was inline in base_app.html)
function toggleSidebar() {
  document
    .getElementById("sidebar")
    .classList.toggle("-translate-x-full");
  document.getElementById("mobile-overlay").classList.toggle("hidden");
}

function syncSidebarCollapseAria() {
  const collapsed = document.documentElement.classList.contains("sidebar-collapsed");
  const btn = document.getElementById("sidebar-collapse-btn");
  if (btn) {
    btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
    btn.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
  }
}

function toggleSidebarCollapse() {
  const isCollapsed = document.documentElement.classList.toggle("sidebar-collapsed");
  try { localStorage.setItem(sidebarCollapseKey(), isCollapsed ? "true" : "false"); } catch (e) { /* not saved */ }
  syncSidebarCollapseAria();
}

syncSidebarCollapseAria();

function getCsrfToken() {
  const input = document.querySelector('[name=csrfmiddlewaretoken]');
  if (input && input.value) return input.value;
  const match = document.cookie.match(/(^|;)\s*csrftoken=([^;]+)/);
  return match ? decodeURIComponent(match[2]) : '';
}

function updateAvailabilityUI(isAvailable) {
  const btn = document.getElementById("nav-availability-btn");
  const textEl = document.getElementById("nav-availability-text");
  const statusBadge = document.getElementById("nav-availability-badge-status");
  const optTrue = document.getElementById("avail-opt-true");
  const optFalse = document.getElementById("avail-opt-false");
  const checkTrue = document.getElementById("avail-check-true");
  const checkFalse = document.getElementById("avail-check-false");
  const dotTrue = document.getElementById("avail-opt-dot-true");

  if (btn) {
    const dot = btn.querySelector("span:first-child");
    if (isAvailable) {
      btn.className = "inline-flex items-center gap-1.5 px-2.5 sm:px-3 py-1.5 rounded-full text-xs font-semibold border transition cursor-pointer shadow-2xs whitespace-nowrap shrink-0 bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100/80";
      if (dot) dot.className = "w-2 h-2 rounded-full bg-emerald-500 animate-pulse";
      if (textEl) textEl.innerText = "Available for Leads";
    } else {
      btn.className = "inline-flex items-center gap-1.5 px-2.5 sm:px-3 py-1.5 rounded-full text-xs font-semibold border transition cursor-pointer shadow-2xs whitespace-nowrap shrink-0 bg-gray-50 text-gray-600 border-gray-200 hover:bg-gray-100";
      if (dot) dot.className = "w-2 h-2 rounded-full bg-gray-400";
      if (textEl) textEl.innerText = "Away / Paused";
    }
  }

  if (statusBadge) {
    if (isAvailable) {
      statusBadge.className = "px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-100 text-emerald-800";
      statusBadge.innerText = "Active on Duty";
    } else {
      statusBadge.className = "px-2 py-0.5 rounded-full text-[10px] font-bold bg-gray-100 text-gray-700";
      statusBadge.innerText = "Currently Away";
    }
  }

  if (optTrue) {
    optTrue.className = isAvailable
      ? "w-full text-left p-2.5 rounded-xl border transition flex items-start gap-3 cursor-pointer group bg-emerald-50/70 border-emerald-200 text-emerald-900 shadow-2xs"
      : "w-full text-left p-2.5 rounded-xl border transition flex items-start gap-3 cursor-pointer group bg-white border-transparent hover:bg-gray-50 text-gray-700";
  }
  if (optFalse) {
    optFalse.className = !isAvailable
      ? "w-full text-left p-2.5 rounded-xl border transition flex items-start gap-3 cursor-pointer group bg-amber-50/60 border-amber-200 text-gray-900 shadow-2xs"
      : "w-full text-left p-2.5 rounded-xl border transition flex items-start gap-3 cursor-pointer group bg-white border-transparent hover:bg-gray-50 text-gray-700";
  }
  if (checkTrue) checkTrue.classList.toggle("hidden", !isAvailable);
  if (checkFalse) checkFalse.classList.toggle("hidden", isAvailable);
  if (dotTrue) dotTrue.className = isAvailable ? "w-2.5 h-2.5 rounded-full bg-emerald-500 mt-1 shrink-0 group-hover:scale-110 transition ring-2 ring-emerald-300 animate-pulse" : "w-2.5 h-2.5 rounded-full bg-emerald-500 mt-1 shrink-0 group-hover:scale-110 transition";
}

window.toggleAvailabilityDropdown = function(e) {
  if (e) { e.preventDefault(); e.stopPropagation(); }
  const dropdown = document.getElementById("nav-availability-dropdown");
  const btn = document.getElementById("nav-availability-btn");
  const chevron = document.getElementById("nav-availability-chevron");
  if (!dropdown) return;
  const isHidden = dropdown.classList.contains("hidden");
  // Close notification dropdown if open
  const notifDropdown = document.getElementById("header-notif-dropdown");
  if (notifDropdown && !notifDropdown.classList.contains("hidden")) {
    notifDropdown.classList.add("hidden");
  }
  if (isHidden) {
    dropdown.classList.remove("hidden");
    if (btn) btn.setAttribute("aria-expanded", "true");
    if (chevron) chevron.classList.add("rotate-180");
  } else {
    dropdown.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
    if (chevron) chevron.classList.remove("rotate-180");
  }
};

window.setAvailabilityState = async function(isAvailable, e) {
  if (e) { e.preventDefault(); e.stopPropagation(); }
  const csrf = getCsrfToken();
  const formData = new FormData();
  formData.append("is_available", isAvailable ? "true" : "false");

  try {
    const resp = await fetch(window.APP_CONFIG.urls.toggleAvailability, {
      method: "POST",
      headers: {
        "X-CSRFToken": csrf,
        "X-Requested-With": "XMLHttpRequest",
      },
      body: formData,
    });
    const data = await resp.json();
    if (data.status === "success") {
      updateAvailabilityUI(data.is_available);
      const dropdown = document.getElementById("nav-availability-dropdown");
      const btn = document.getElementById("nav-availability-btn");
      const chevron = document.getElementById("nav-availability-chevron");
      if (dropdown) dropdown.classList.add("hidden");
      if (btn) btn.setAttribute("aria-expanded", "false");
      if (chevron) chevron.classList.remove("rotate-180");

      if (typeof window.showAppToast === "function") {
        const msg = data.is_available
          ? "You are now Available. Inbound customer leads will route to you."
          : "You are now Away. Inbound leads will route to other teammates.";
        window.showAppToast(msg, "info", 3500);
      }
    }
  } catch (err) {
    console.error("Failed to update availability:", err);
  }
};

async function toggleMyGlobalAvailability() {
  const btn = document.getElementById("nav-availability-btn");
  if (!btn) return;
  try {
    const csrf = getCsrfToken();
    const resp = await fetch(window.APP_CONFIG.urls.toggleAvailability, {
      method: "POST",
      headers: {
        "X-CSRFToken": csrf,
        "X-Requested-With": "XMLHttpRequest",
      }
    });
    const data = await resp.json();
    if (data.status === "success") {
      updateAvailabilityUI(data.is_available);
    }
  } catch (e) {
    console.error("Failed to toggle availability:", e);
  }
}

document.addEventListener("click", function(e) {
  const container = document.getElementById("header-availability-container");
  const dropdown = document.getElementById("nav-availability-dropdown");
  const btn = document.getElementById("nav-availability-btn");
  const chevron = document.getElementById("nav-availability-chevron");
  if (dropdown && !dropdown.classList.contains("hidden")) {
    if (container && !container.contains(e.target)) {
      dropdown.classList.add("hidden");
      if (btn) btn.setAttribute("aria-expanded", "false");
      if (chevron) chevron.classList.remove("rotate-180");
    }
  }
});

// ─────────────────────────────────────────────────────────────
// SHARED IN-APP TOASTS & CONFIRMATION MODAL
// ─────────────────────────────────────────────────────────────
function escapeUiText(str) {
  const d = document.createElement("div");
  d.appendChild(document.createTextNode(str || ""));
  return d.innerHTML;
}

window.dismissToast = function(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.classList.add("opacity-0", "translate-y-3");
  setTimeout(() => el.remove(), 250);
};

window.showAppToast = function(message, type = "info", durationMs = 4500) {
  const container = document.getElementById("global-toasts-container");
  if (!container || !message) return;

  const toastId = "app-toast-" + Date.now() + "-" + Math.floor(Math.random() * 1000);
  const styles = {
    success: {
      card: "bg-white border-emerald-200 text-gray-900",
      iconWrap: "bg-emerald-50 text-emerald-600 border-emerald-200",
      svg: '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />',
    },
    error: {
      card: "bg-white border-rose-200 text-gray-900",
      iconWrap: "bg-rose-50 text-rose-600 border-rose-200",
      svg: '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />',
    },
    warning: {
      card: "bg-white border-amber-200 text-gray-900",
      iconWrap: "bg-amber-50 text-amber-600 border-amber-200",
      svg: '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z" />',
    },
    info: {
      card: "bg-white border-gray-200 text-gray-900",
      iconWrap: "bg-brand-50 text-brand-600 border-brand-200",
      svg: '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />',
    },
  };
  const cfg = styles[type] || styles.info;

  const toast = document.createElement("div");
  toast.id = toastId;
  toast.className = `pointer-events-auto flex items-center gap-3 p-3.5 rounded-2xl shadow-lg border transition-all duration-250 transform translate-y-3 opacity-0 ${cfg.card}`;
  toast.innerHTML = `
    <div class="w-8 h-8 rounded-xl border flex items-center justify-center shrink-0 ${cfg.iconWrap}">
      <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">${cfg.svg}</svg>
    </div>
    <p class="flex-1 text-xs font-medium text-gray-800 leading-snug">${escapeUiText(message)}</p>
    <button type="button" onclick="dismissToast('${toastId}')" class="text-gray-400 hover:text-gray-700 p-1 rounded-lg transition cursor-pointer shrink-0" aria-label="Close">
      <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"/></svg>
    </button>
  `;
  container.appendChild(toast);
  requestAnimationFrame(() => {
    toast.classList.remove("translate-y-3", "opacity-0");
    toast.classList.add("translate-y-0", "opacity-100");
  });
  let timer = setTimeout(() => dismissToast(toastId), durationMs);
  toast.addEventListener("mouseenter", () => clearTimeout(timer));
  toast.addEventListener("mouseleave", () => {
    timer = setTimeout(() => dismissToast(toastId), 2500);
  });
};

// ✓ Called on a booked call (the call alert or the chat banner): it counts as made, so owners/admins aren't
// alerted 10 minutes later that it wasn't. {quiet: true}: just record it (dialling the number from the alert).
const MARK_CALLED_URL = window.APP_CONFIG.urls.markCallMade;
window.markCallMade = async function(eventId, opts) {
  const quiet = !!(opts && opts.quiet);
  if (!eventId) return false;
  try {
    const res = await fetch(MARK_CALLED_URL.replace("/0/", "/" + encodeURIComponent(eventId) + "/"), {
      method: "POST", headers: { "X-CSRFToken": getCsrfToken(), "X-Requested-With": "XMLHttpRequest" },
    });
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok || data.status !== "success") throw new Error(data.message || "Couldn't mark the call as called.");
    window.dispatchEvent(new CustomEvent("call_marked", { detail: { event_id: Number(eventId) } }));
    if (!quiet) window.showAppToast("✓ Marked as called", "success");
    return true;
  } catch (err) {
    if (!quiet) window.showAppToast(err.message, "error");
    return false;
  }
};
// The chat's "Call booked" banner: its button, and keeping it in step when a call is marked elsewhere
window.markCallFromBanner = async function(btn) {
  const banner = btn.closest("[data-upcoming-call]");
  const eventId = banner && banner.dataset.upcomingCallEvent;
  btn.disabled = true;
  if (!(await window.markCallMade(eventId))) btn.disabled = false;
};
window.addEventListener("call_marked", (e) => {
  const id = String((e.detail || {}).event_id || "");
  document.querySelectorAll("[data-upcoming-call]").forEach((banner) => {
    if (banner.dataset.upcomingCallEvent !== id) return;
    const btn = banner.querySelector("[data-mark-called-btn]");
    if (btn) { btn.disabled = true; btn.textContent = "✓ Called"; }
  });
});

let activeConfirmResolver = null;
window.closeAppConfirm = function(result) {
  const modal = document.getElementById("global-confirm-modal");
  if (modal) modal.classList.add("hidden");
  if (activeConfirmResolver) {
    const resolve = activeConfirmResolver;
    activeConfirmResolver = null;
    resolve(!!result);
  }
};

window.showAppConfirm = function(options) {
  const opts = typeof options === "string" ? { message: options } : (options || {});
  const modal = document.getElementById("global-confirm-modal");
  if (!modal) return Promise.resolve(false);
  if (activeConfirmResolver) {
    activeConfirmResolver(false);
    activeConfirmResolver = null;
  }

  const titleEl = document.getElementById("global-confirm-title");
  const msgEl = document.getElementById("global-confirm-message");
  const okBtn = document.getElementById("global-confirm-ok");
  const cancelBtn = document.getElementById("global-confirm-cancel");
  const iconWrap = document.getElementById("global-confirm-icon-wrap");

  const isPrimary = opts.variant === "primary";
  if (titleEl) titleEl.textContent = opts.title || (isPrimary ? "Confirm Action" : "Are you sure?");
  if (msgEl) msgEl.textContent = opts.message || "";
  if (cancelBtn) cancelBtn.textContent = opts.cancelText || "Cancel";
  if (okBtn) {
    okBtn.textContent = opts.confirmText || (isPrimary ? "Confirm" : "Delete");
    okBtn.className = isPrimary
      ? "px-4 py-2 text-xs font-semibold text-white bg-brand-600 hover:bg-brand-700 rounded-xl shadow-xs transition cursor-pointer"
      : "px-4 py-2 text-xs font-semibold text-white bg-rose-600 hover:bg-rose-700 rounded-xl shadow-xs transition cursor-pointer";
  }
  if (iconWrap) {
    iconWrap.className = isPrimary
      ? "w-10 h-10 rounded-xl bg-brand-50 text-brand-600 border border-brand-200 flex items-center justify-center shrink-0"
      : "w-10 h-10 rounded-xl bg-rose-50 text-rose-600 border border-rose-200 flex items-center justify-center shrink-0";
  }

  modal.classList.remove("hidden");
  setTimeout(() => okBtn?.focus(), 30);

  return new Promise((resolve) => {
    activeConfirmResolver = resolve;
  });
};

// ─────────────────────────────────────────────────────────────
// GLOBAL QUICK-JUMP SEARCH (Ctrl+K / Cmd+K)
// ─────────────────────────────────────────────────────────────
const QUICK_JUMP_NAV = window.APP_CONFIG.quickJump;
let quickJumpSeq = 0;
let quickJumpTimer = null;
let quickJumpIndex = 0;

(function syncShortcutHint() {
  const kbd = document.getElementById("quick-jump-shortcut-label");
  if (kbd && /Mac|iPhone|iPad/i.test(navigator.platform || "")) {
    kbd.textContent = "⌘K";
  }
})();

window.openQuickJump = function() {
  const modal = document.getElementById("quick-jump-modal");
  const input = document.getElementById("quick-jump-input");
  if (!modal || !input) return;
  modal.classList.remove("hidden");
  input.value = "";
  renderQuickJumpResults("", { contacts: [], conversations: [], campaigns: [] });
  setTimeout(() => input.focus(), 25);
};

window.closeQuickJump = function() {
  const modal = document.getElementById("quick-jump-modal");
  if (modal) modal.classList.add("hidden");
  clearTimeout(quickJumpTimer);
};

function setActiveQuickJumpItem(nextIndex) {
  const items = Array.from(document.querySelectorAll("#quick-jump-results .quick-jump-item"));
  if (!items.length) {
    quickJumpIndex = 0;
    return;
  }
  quickJumpIndex = ((nextIndex % items.length) + items.length) % items.length;
  items.forEach((el, idx) => {
    if (idx === quickJumpIndex) {
      el.classList.add("bg-brand-50/80", "text-brand-900");
      el.scrollIntoView({ block: "nearest" });
    } else {
      el.classList.remove("bg-brand-50/80", "text-brand-900");
    }
  });
}

function renderQuickJumpGroup(label, items, iconSvg) {
  if (!items || !items.length) return "";
  const rows = items.map((item) => `
    <a href="${escapeUiText(item.url)}" class="quick-jump-item flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl hover:bg-slate-50 transition text-left">
      <div class="flex items-center gap-3 min-w-0">
        <div class="w-8 h-8 rounded-lg bg-slate-100 text-slate-600 flex items-center justify-center shrink-0">
          <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">${iconSvg}</svg>
        </div>
        <div class="min-w-0">
          <p class="text-xs font-semibold text-gray-900 truncate">${escapeUiText(item.title)}</p>
          <p class="text-[11px] text-gray-500 truncate">${escapeUiText(item.subtitle)}</p>
        </div>
      </div>
      ${item.badge ? `<span class="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-gray-100 text-gray-600 shrink-0">${escapeUiText(item.badge)}</span>` : ""}
    </a>
  `).join("");
  return `
    <div class="py-1.5">
      <div class="px-3.5 py-1 text-[10px] font-bold uppercase tracking-wider text-gray-400">${escapeUiText(label)}</div>
      <div class="space-y-0.5">${rows}</div>
    </div>
  `;
}

function renderQuickJumpResults(query, data) {
  const box = document.getElementById("quick-jump-results");
  if (!box) return;
  const term = (query || "").trim().toLowerCase();
  const navMatches = term
    ? QUICK_JUMP_NAV.filter((n) => (n.title + " " + n.subtitle).toLowerCase().includes(term)).slice(0, 4)
    : QUICK_JUMP_NAV.slice(0, 6);

  let html = "";
  html += renderQuickJumpGroup("Conversations", data.conversations, '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 10h.01M12 10h.01M16 10h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z"/>');
  html += renderQuickJumpGroup("Contacts", data.contacts, '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M16 7a4 4 0 11-8 0 4 4 0 018 0zM12 14a7 7 0 00-7 7h14a7 7 0 00-7-7z"/>');
  html += renderQuickJumpGroup("Campaigns", data.campaigns, '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M11 5.882V19.24a1.76 1.76 0 01-3.417.592l-2.147-6.15M18 13a3 3 0 100-6M5.436 13.683A4.001 4.001 0 017 6h1.832c4.1 0 7.625-1.234 9.168-3v14c-1.543-1.766-5.067-3-9.168-3H7a3.988 3.988 0 01-1.564-.317z"/>');
  html += renderQuickJumpGroup(term ? "Quick Navigation" : "Jump To", navMatches, '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 7l5 5m0 0l-5 5m5-5H6"/>');

  if (!html) {
    html = `<div class="py-10 text-center text-xs text-gray-400">No matching leads, conversations, or campaigns found.</div>`;
  }
  box.innerHTML = html;
  setActiveQuickJumpItem(0);
}

window.handleQuickJumpInput = function(value) {
  const q = (value || "").trim();
  clearTimeout(quickJumpTimer);
  if (!q) {
    renderQuickJumpResults("", { contacts: [], conversations: [], campaigns: [] });
    return;
  }
  const seq = ++quickJumpSeq;
  quickJumpTimer = setTimeout(async () => {
    try {
      const resp = await fetch(`${window.APP_CONFIG.urls.quickSearch}?q=${encodeURIComponent(q)}`, {
        headers: { "X-Requested-With": "XMLHttpRequest" }
      });
      if (!resp.ok || seq !== quickJumpSeq) return;
      const data = await resp.json();
      if (seq === quickJumpSeq) {
        renderQuickJumpResults(q, data);
      }
    } catch (err) {
      console.debug("Quick jump search error:", err);
    }
  }, 160);
};

document.addEventListener("keydown", function(e) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    const modal = document.getElementById("quick-jump-modal");
    if (modal && modal.classList.contains("hidden")) {
      openQuickJump();
    } else {
      closeQuickJump();
    }
    return;
  }

  const confirmModal = document.getElementById("global-confirm-modal");
  if (confirmModal && !confirmModal.classList.contains("hidden") && e.key === "Escape") {
    e.preventDefault();
    closeAppConfirm(false);
    return;
  }

  const qModal = document.getElementById("quick-jump-modal");
  if (!qModal || qModal.classList.contains("hidden")) return;

  if (e.key === "Escape") {
    e.preventDefault();
    closeQuickJump();
  } else if (e.key === "ArrowDown") {
    e.preventDefault();
    setActiveQuickJumpItem(quickJumpIndex + 1);
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    setActiveQuickJumpItem(quickJumpIndex - 1);
  } else if (e.key === "Enter") {
    const items = document.querySelectorAll("#quick-jump-results .quick-jump-item");
    const active = items[quickJumpIndex];
    if (active && active.getAttribute("href")) {
      e.preventDefault();
      window.location.href = active.getAttribute("href");
    }
  }
});

