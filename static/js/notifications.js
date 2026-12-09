// Notifications bell, sounds and the live inbox connection (was inline in base_app.html)
(function() {
  const orgId = window.APP_CONFIG.orgId;
  const currentUserId = window.APP_CONFIG.userId;
  window.currentUserId = currentUserId;
  let orgNotificationSound = window.APP_CONFIG.notificationSound;
  let orgCustomSoundUrl = window.APP_CONFIG.customSoundUrl;

  window.setOrgNotificationSound = function(soundType, customUrl) {
    if (soundType !== undefined && soundType !== null) {
      orgNotificationSound = soundType;
    }
    if (customUrl !== undefined) {
      orgCustomSoundUrl = customUrl;
    }
  };
  const wsScheme = window.location.protocol === "https:" ? "wss://" : "ws://";
  const inboxWsUrl = `${wsScheme}${window.location.host}/ws/inbox/${orgId}/`;
  let globalInboxSocket = null;
  let globalReconnectTimer = null;

  // ─────────────────────────────────────────────────────────────
  // HEADER NOTIFICATION CENTER (Prior Notifications & Targeted Routing)
  // ─────────────────────────────────────────────────────────────
  const storageKey = `sparktext_notifs_${orgId}_${currentUserId}`;

  function getStoredNotifications() {
    try {
      return JSON.parse(localStorage.getItem(storageKey) || "[]");
    } catch (e) {
      return [];
    }
  }

  function saveStoredNotifications(list) {
    try {
      localStorage.setItem(storageKey, JSON.stringify(list.slice(0, 30)));
    } catch (e) {}
    renderNotificationsUI();
  }

  function getActiveConversationId() {
    if (typeof window.currentConvId !== "undefined" && window.currentConvId) {
      const cid = parseInt(window.currentConvId, 10);
      if (!isNaN(cid) && cid > 0) return cid;
    }
    const match = window.location.pathname.match(/\/inbox\/(\d+)/);
    if (match && match[1]) {
      const cid = parseInt(match[1], 10);
      if (!isNaN(cid) && cid > 0) return cid;
    }
    return null;
  }
  window.getActiveConversationId = getActiveConversationId;

  // Marks ALL notifications for a given conversation as read
  window.markConversationNotificationsRead = function(convId) {
    if (!convId) return;
    const targetId = parseInt(convId, 10);
    if (isNaN(targetId) || targetId <= 0) return;
    let changed = false;
    currentNotifications.forEach(x => {
      if (x.conversation_id && parseInt(x.conversation_id, 10) === targetId) {
        if (!x.read) {
          x.read = true;
          changed = true;
        }
      }
    });
    if (changed) {
      saveStoredNotifications(currentNotifications);
    }
  };

  function mergeServerAndStoredNotifications() {
    let list = getStoredNotifications();
    // Filter out any non-needs_human notifications AND any notifications assigned to another agent
    list = list.filter(x => {
      const isTypeOk = x.type === "needs_human" || x.type === "lead_assigned" || x.type === "call_reminder" || x.status === "needs_human";
      if (!isTypeOk) return false;
      if (x.assigned_to_id && parseInt(x.assigned_to_id, 10) !== currentUserId) return false;
      return true;
    });

    const srvDataEl = document.getElementById("initial-notifications-data");
    let srvList = [];
    if (srvDataEl) {
      try {
        srvList = JSON.parse(srvDataEl.textContent || "[]");
      } catch (e) {}
    }
    const activeId = getActiveConversationId();

    // Merge server notifications not already in local storage
    srvList.forEach(srvItem => {
      const exists = srvItem.type === "call_reminder"
        ? list.some(x => x.id === srvItem.id)
        : list.some(x => x.conversation_id === srvItem.conversation_id && x.type === srvItem.type);
      if (!exists) {
        if (activeId && srvItem.conversation_id && parseInt(srvItem.conversation_id, 10) === activeId) {
          srvItem.read = true;
        }
        list.push(srvItem);
      }
    });

    // If currently viewing a conversation, mark all stored notifications for it read immediately
    if (activeId) {
      list.forEach(x => {
        if (x.conversation_id && parseInt(x.conversation_id, 10) === activeId) {
          x.read = true;
        }
      });
    }

    list.sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));
    return list;
  }

  let currentNotifications = mergeServerAndStoredNotifications();
  saveStoredNotifications(currentNotifications);

  // Notifications are kept in this browser, so ones for chats whose lead was deleted would stay and open a dead
  // link: ask which chats still exist and drop the rest
  (function pruneDeletedChats() {
    const ids = [...new Set(currentNotifications.map(x => parseInt(x.conversation_id, 10)).filter(n => n > 0))];
    if (!ids.length) return;
    fetch(window.APP_CONFIG.urls.existingConversations + "?ids=" + ids.slice(0, 100).join(","),
          { headers: { "X-Requested-With": "XMLHttpRequest" } })
      .then(r => r.ok ? r.json() : null)
      .then(data => {
        if (!data || !Array.isArray(data.existing)) return;
        const alive = new Set(data.existing);
        const checked = new Set(ids.slice(0, 100));
        const kept = currentNotifications.filter(x => {
          const cid = parseInt(x.conversation_id, 10);
          return !(cid > 0 && checked.has(cid) && !alive.has(cid));
        });
        if (kept.length !== currentNotifications.length) {
          currentNotifications = kept;
          saveStoredNotifications(currentNotifications);
        }
      })
      .catch(() => {});
  })();

  window.addNotification = function(notif) {
    if (!notif) return;
    // STRICT RULE 1: Only leads marked as needs_human (or lead_assigned), and call reminders, go in the notification center
    if (notif.type !== "needs_human" && notif.type !== "lead_assigned" && notif.type !== "call_reminder" && notif.status !== "needs_human") {
      return;
    }
    // STRICT RULE 2: Targeted routing: If assigned to another agent, reject
    if (notif.assigned_to_id && parseInt(notif.assigned_to_id, 10) !== currentUserId) {
      return;
    }
    const activeId = getActiveConversationId();
    if (activeId && notif.conversation_id && parseInt(notif.conversation_id, 10) === activeId && !document.hidden && document.hasFocus()) {
      notif.read = true;
    }
    // De-duplicate: call reminders by their id, everything else by recent same-conversation entries
    if (notif.type === "call_reminder") {
      if (currentNotifications.some(x => x.id === notif.id)) return;
    } else {
      currentNotifications = currentNotifications.filter(x => !(x.type !== "call_reminder" && x.conversation_id === notif.conversation_id && Math.abs(x.timestamp - notif.timestamp) < 4000));
    }
    currentNotifications.unshift(notif);
    currentNotifications = currentNotifications.slice(0, 30);
    saveStoredNotifications(currentNotifications);
  };

  window.markAllNotificationsRead = function(e) {
    if (e) { e.preventDefault(); e.stopPropagation(); }
    currentNotifications.forEach(x => { x.read = true; });
    saveStoredNotifications(currentNotifications);
  };

  window.clearAllNotifications = function(e) {
    if (e) { e.preventDefault(); e.stopPropagation(); }
    currentNotifications = [];
    saveStoredNotifications(currentNotifications);
  };

  window.markNotificationReadAndNavigate = function(notifId, url) {
    const item = currentNotifications.find(x => x.id === notifId);
    let targetConvId = item ? item.conversation_id : null;
    if (!targetConvId && url) {
      const m = url.match(/\/inbox\/(\d+)/);
      if (m && m[1]) targetConvId = parseInt(m[1], 10);
    }

    if (targetConvId) {
      window.markConversationNotificationsRead(targetConvId);
    } else if (item) {
      item.read = true;
      saveStoredNotifications(currentNotifications);
    }

    // If on the inbox page and selectConversation is available, switch directly without full reload...
    // ...but only when the link IS that chat. A "claim this call" alert links to /calendar/?claim=…: loading
    // that into the chat pane put the whole Calendar page inside the Inbox.
    const opensChat = !url || /^\/inbox\/\d+\/?(\?|#|$)/.test(url);
    if (targetConvId && opensChat && typeof selectConversation === "function" && window.location.pathname.startsWith("/inbox")) {
      selectConversation(targetConvId, url || `/inbox/${targetConvId}/`, true);
      const dropdown = document.getElementById("header-notif-dropdown");
      if (dropdown) dropdown.classList.add("hidden");
      const btn = document.getElementById("header-notif-btn");
      if (btn) btn.setAttribute("aria-expanded", "false");
      return;
    }

    if (url) window.location.href = url;
  };

  window.addEventListener("focus", function() {
    const activeId = getActiveConversationId();
    if (activeId) {
      window.markConversationNotificationsRead(activeId);
    }
  });
  document.addEventListener("visibilitychange", function() {
    if (!document.hidden) {
      const activeId = getActiveConversationId();
      if (activeId) {
        window.markConversationNotificationsRead(activeId);
      }
    }
  });

  window.toggleHeaderNotifications = function(e) {
    if (e) { e.preventDefault(); e.stopPropagation(); }
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
    const dropdown = document.getElementById("header-notif-dropdown");
    const btn = document.getElementById("header-notif-btn");
    if (!dropdown) return;
    const isHidden = dropdown.classList.contains("hidden");
    if (isHidden) {
      dropdown.classList.remove("hidden");
      if (btn) btn.setAttribute("aria-expanded", "true");
      renderNotificationsUI();
    } else {
      dropdown.classList.add("hidden");
      if (btn) btn.setAttribute("aria-expanded", "false");
    }
  };

  document.addEventListener("click", function(e) {
    const container = document.getElementById("header-notif-container");
    const dropdown = document.getElementById("header-notif-dropdown");
    if (dropdown && !dropdown.classList.contains("hidden")) {
      if (container && !container.contains(e.target)) {
        dropdown.classList.add("hidden");
        const btn = document.getElementById("header-notif-btn");
        if (btn) btn.setAttribute("aria-expanded", "false");
      }
    }
  });

  function formatNotifTimeAgo(ts) {
    if (!ts) return "just now";
    const diffSec = Math.floor((Date.now() - ts) / 1000);
    if (diffSec < 45) return "just now";
    if (diffSec < 3600) return Math.floor(diffSec / 60) + "m ago";
    if (diffSec < 86400) return Math.floor(diffSec / 3600) + "h ago";
    return Math.floor(diffSec / 86400) + "d ago";
  }

  function renderNotificationsUI() {
    const badge = document.getElementById("header-notif-badge");
    const countPill = document.getElementById("header-notif-count-pill");
    const listContainer = document.getElementById("header-notif-list");

    const unreadCount = currentNotifications.filter(x => !x.read).length;

    if (badge) {
      if (unreadCount > 0) {
        badge.textContent = unreadCount > 9 ? "9+" : unreadCount;
        badge.classList.remove("hidden");
      } else {
        badge.classList.add("hidden");
      }
    }

    if (countPill) {
      if (unreadCount > 0) {
        countPill.textContent = `${unreadCount} unread`;
        countPill.classList.remove("hidden");
      } else {
        countPill.classList.add("hidden");
      }
    }

    if (!listContainer) return;

    if (currentNotifications.length === 0) {
      listContainer.innerHTML = `
        <div class="py-10 px-4 text-center">
          <div class="w-10 h-10 rounded-full bg-slate-100 text-slate-400 mx-auto flex items-center justify-center mb-2">
            <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" d="M15 17h5l-1.405-1.405A2.032 2.032 0 0118 14.158V11a6.002 6.002 0 00-4-5.659V5a2 2 0 10-4 0v.341C7.67 6.165 6 8.388 6 11v3.159c0 .538-.214 1.055-.595 1.436L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9"/></svg>
          </div>
          <p class="text-xs font-semibold text-gray-700">No notifications</p>
          <p class="text-[11px] text-gray-400 mt-0.5">When human attention or leads need your review, they will appear here.</p>
        </div>
      `;
      return;
    }

    function esc(str) {
      const d = document.createElement("div");
      d.appendChild(document.createTextNode(str || ""));
      return d.innerHTML;
    }

    listContainer.innerHTML = currentNotifications.map(item => {
      const isLead = item.type === "lead_assigned";
      const isCall = item.type === "call_reminder";
      const iconBg = isCall
        ? "bg-indigo-100 text-indigo-700 border-indigo-200"
        : (isLead ? "bg-emerald-100 text-emerald-800 border-emerald-200" : "bg-amber-100 text-amber-700 border-amber-200");
      const icon = item.stage === "reply_waiting" ? "💬" : item.stage === "reply_escalated" ? "🚨"   // lead waiting for a reply
        : isCall ? (["booked", "moved", "cancelled", "pool", "assigned", "escalated"].includes(item.stage) ? "📅" : "📞") : (isLead ? "🎯" : "⚠️");
      const unreadDot = !item.read ? '<span class="w-2 h-2 rounded-full bg-amber-500 shrink-0"></span>' : '';
      const bgClass = !item.read ? 'bg-amber-50/40 hover:bg-amber-50/70' : 'bg-white hover:bg-gray-50';
      const timeAgo = formatNotifTimeAgo(item.timestamp);
      const assignBadge = isCall
        ? `<span class="inline-flex items-center text-[10px] font-semibold text-indigo-700 bg-indigo-50 border border-indigo-200 px-1.5 py-0.2 rounded">${(item.stage || "").startsWith("reply_") ? "⏱" : "📞"} ${esc(item.when_text || "Call")}</span>`
        : item.is_assigned_to_me
        ? '<span class="inline-flex items-center text-[10px] font-semibold text-emerald-800 bg-emerald-50 border border-emerald-200 px-1.5 py-0.2 rounded">Assigned to you</span>'
        : (item.assigned_to_name
          ? `<span class="inline-flex items-center text-[10px] font-semibold text-slate-600 bg-slate-100 border border-slate-200 px-1.5 py-0.2 rounded">Assigned: ${esc(item.assigned_to_name)}</span>`
          : '<span class="inline-flex items-center text-[10px] font-semibold text-amber-800 bg-amber-100/90 border border-amber-200 px-1.5 py-0.2 rounded">Unassigned</span>');

      const itemUrl = item.url || (item.conversation_id ? `/inbox/${item.conversation_id}/` : "/inbox/");

      return `
        <div
          onclick="markNotificationReadAndNavigate('${item.id}', '${itemUrl}')"
          class="flex items-start gap-3 p-3 transition cursor-pointer select-none ${bgClass}"
        >
          <div class="w-8 h-8 rounded-xl ${iconBg} border flex items-center justify-center shrink-0 text-sm font-bold shadow-2xs">
            ${icon}
          </div>
          <div class="flex-1 min-w-0">
            <div class="flex items-center justify-between gap-1">
              <h4 class="text-xs font-bold text-gray-900 truncate">${esc(item.title)}</h4>
              <span class="text-[10px] text-gray-400 font-medium shrink-0">${timeAgo}</span>
            </div>
            <p class="text-[11px] text-gray-600 line-clamp-2 mt-0.5 leading-snug">${esc(item.body)}</p>
            <div class="mt-1.5 flex items-center gap-2">
              ${assignBadge}
            </div>
          </div>
          ${unreadDot}
        </div>
      `;
    }).join("");
  }

  renderNotificationsUI();

  // ==========================================
  // CATCHY SALES NOTIFICATION CHIME & AUDIO ENGINE
  // ==========================================
  let sharedAudioCtx = null;

  function getSharedAudioContext() {
    try {
      if (!sharedAudioCtx) {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) {
          sharedAudioCtx = new AudioCtx();
        }
      }
      if (sharedAudioCtx && sharedAudioCtx.state === "suspended") {
        sharedAudioCtx.resume().catch(() => {});
      }
    } catch (e) {
      console.debug("AudioContext init error:", e);
    }
    return sharedAudioCtx;
  }

  // Proactively unlock AudioContext on user interaction so background tabs can play audio
  const unlockUserAudio = () => {
    const ctx = getSharedAudioContext();
    if (ctx && ctx.state === "running") {
      window.removeEventListener("pointerdown", unlockUserAudio);
      window.removeEventListener("click", unlockUserAudio);
      window.removeEventListener("keydown", unlockUserAudio);
      window.removeEventListener("touchstart", unlockUserAudio);
    }
  };
  window.addEventListener("pointerdown", unlockUserAudio, { passive: true });
  window.addEventListener("click", unlockUserAudio, { passive: true });
  window.addEventListener("keydown", unlockUserAudio, { passive: true });
  window.addEventListener("touchstart", unlockUserAudio, { passive: true });

  // Multi-preset synthesizer engine
  function synthesizePresetChime(soundType) {
    try {
      const ctx = getSharedAudioContext();
      if (!ctx) return;
      if (ctx.state === "suspended") {
        ctx.resume().catch(() => {});
      }
      const now = ctx.currentTime;

      // Broadcast dynamics compressor
      const compressor = ctx.createDynamicsCompressor();
      compressor.threshold.setValueAtTime(-18, now);
      compressor.knee.setValueAtTime(10, now);
      compressor.ratio.setValueAtTime(6, now);
      compressor.attack.setValueAtTime(0.003, now);
      compressor.release.setValueAtTime(0.2, now);
      compressor.connect(ctx.destination);

      const masterGain = ctx.createGain();
      masterGain.gain.setValueAtTime(0.75, now);
      masterGain.connect(compressor);

      if (soundType === "cash_register") {
        // 1. Mechanical clicks
        [0.00, 0.035, 0.07].forEach(t => {
          const clickOsc = ctx.createOscillator();
          const clickGain = ctx.createGain();
          clickOsc.type = "square";
          clickOsc.frequency.setValueAtTime(450, now + t);
          clickOsc.frequency.exponentialRampToValueAtTime(80, now + t + 0.018);
          clickGain.gain.setValueAtTime(0.22, now + t);
          clickGain.gain.exponentialRampToValueAtTime(0.0001, now + t + 0.018);
          clickOsc.connect(clickGain);
          clickGain.connect(masterGain);
          clickOsc.start(now + t);
          clickOsc.stop(now + t + 0.02);
        });

        // 2. Dual metallic bell ring (high A6: 1760Hz + high C7: 2093Hz)
        const ringStart = now + 0.11;
        const ringEnd = ringStart + 0.75;
        [1760, 2093].forEach((freq, idx) => {
          const bellOsc = ctx.createOscillator();
          const bellGain = ctx.createGain();
          bellOsc.type = "sine";
          bellOsc.frequency.setValueAtTime(freq, ringStart);
          bellGain.gain.setValueAtTime(0.0001, ringStart);
          bellGain.gain.linearRampToValueAtTime(0.60 - (idx * 0.1), ringStart + 0.008);
          bellGain.gain.exponentialRampToValueAtTime(0.0001, ringEnd);
          bellOsc.connect(bellGain);
          bellGain.connect(masterGain);
          bellOsc.start(ringStart);
          bellOsc.stop(ringEnd);

          const overtoneOsc = ctx.createOscillator();
          const overtoneGain = ctx.createGain();
          overtoneOsc.type = "triangle";
          overtoneOsc.frequency.setValueAtTime(freq * 1.62, ringStart);
          overtoneGain.gain.setValueAtTime(0.2, ringStart);
          overtoneGain.gain.exponentialRampToValueAtTime(0.0001, ringStart + 0.25);
          overtoneOsc.connect(overtoneGain);
          overtoneGain.connect(masterGain);
          overtoneOsc.start(ringStart);
          overtoneOsc.stop(ringStart + 0.25);
        });

      } else if (soundType === "crystal_bell") {
        // Crystal Bell Ding at 1318.51Hz (E6)
        const bellStart = now;
        const bellEnd = now + 0.85;

        const fund = ctx.createOscillator();
        const fundGain = ctx.createGain();
        fund.type = "sine";
        fund.frequency.setValueAtTime(1318.51, bellStart);
        fundGain.gain.setValueAtTime(0.0001, bellStart);
        fundGain.gain.linearRampToValueAtTime(0.9, bellStart + 0.004);
        fundGain.gain.exponentialRampToValueAtTime(0.0001, bellEnd);
        fund.connect(fundGain);
        fundGain.connect(masterGain);
        fund.start(bellStart);
        fund.stop(bellEnd);

        const harm = ctx.createOscillator();
        const harmGain = ctx.createGain();
        harm.type = "sine";
        harm.frequency.setValueAtTime(2637.02, bellStart);
        harmGain.gain.setValueAtTime(0.35, bellStart);
        harmGain.gain.exponentialRampToValueAtTime(0.0001, bellStart + 0.45);
        harm.connect(harmGain);
        harmGain.connect(masterGain);
        harm.start(bellStart);
        harm.stop(bellStart + 0.45);

      } else if (soundType === "bright_pop") {
        // Crisp Pop & Marimba
        const popOsc = ctx.createOscillator();
        const popGain = ctx.createGain();
        popOsc.type = "sine";
        popOsc.frequency.setValueAtTime(780, now);
        popOsc.frequency.exponentialRampToValueAtTime(320, now + 0.05);
        popGain.gain.setValueAtTime(0.65, now);
        popGain.gain.exponentialRampToValueAtTime(0.0001, now + 0.06);
        popOsc.connect(popGain);
        popGain.connect(masterGain);
        popOsc.start(now);
        popOsc.stop(now + 0.06);

        const pingStart = now + 0.08;
        const pingEnd = pingStart + 0.35;
        const pingOsc = ctx.createOscillator();
        const pingGain = ctx.createGain();
        pingOsc.type = "triangle";
        pingOsc.frequency.setValueAtTime(1567.98, pingStart);
        pingGain.gain.setValueAtTime(0.0001, pingStart);
        pingGain.gain.linearRampToValueAtTime(0.85, pingStart + 0.008);
        pingGain.gain.exponentialRampToValueAtTime(0.0001, pingEnd);
        pingOsc.connect(pingGain);
        pingGain.connect(masterGain);
        pingOsc.start(pingStart);
        pingOsc.stop(pingEnd);

      } else if (soundType === "chime_trio") {
        // Elevate: E5 -> A5 -> C#6
        const trioNotes = [
          { freq: 659.25, start: 0.00, dur: 0.18, gain: 0.65 },
          { freq: 880.00, start: 0.09, dur: 0.18, gain: 0.70 },
          { freq: 1108.73, start: 0.18, dur: 0.60, gain: 0.90 },
        ];
        trioNotes.forEach(n => {
          const start = now + n.start;
          const end = start + n.dur;
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = "sine";
          osc.frequency.setValueAtTime(n.freq, start);
          g.gain.setValueAtTime(0.0001, start);
          g.gain.linearRampToValueAtTime(n.gain, start + 0.01);
          g.gain.exponentialRampToValueAtTime(0.0001, end);
          osc.connect(g);
          g.connect(masterGain);
          osc.start(start);
          osc.stop(end);
        });

      } else if (soundType === "classic_ring") {
        // Classic Digital Ring: A5 -> D6 pulses
        const pulses = [
          { freq: 880, start: 0.00, dur: 0.07 },
          { freq: 1175, start: 0.07, dur: 0.09 },
          { freq: 880, start: 0.20, dur: 0.07 },
          { freq: 1175, start: 0.27, dur: 0.18 },
        ];
        pulses.forEach(p => {
          const start = now + p.start;
          const end = start + p.dur;
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = "sine";
          osc.frequency.setValueAtTime(p.freq, start);
          g.gain.setValueAtTime(0.65, start);
          g.gain.exponentialRampToValueAtTime(0.0001, end);
          osc.connect(g);
          g.connect(masterGain);
          osc.start(start);
          osc.stop(end);
        });

      } else {
        // Default: Sales Flourish (G5 -> B5 -> D6 -> G6)
        const notes = [
          { freq: 783.99, start: 0.00, dur: 0.16, gain: 0.70 },
          { freq: 987.77, start: 0.08, dur: 0.16, gain: 0.75 },
          { freq: 1174.66, start: 0.16, dur: 0.18, gain: 0.85 },
          { freq: 1567.98, start: 0.24, dur: 0.65, gain: 1.00 },
        ];

        notes.forEach(n => {
          const noteStart = now + n.start;
          const noteEnd = noteStart + n.dur;

          const noteGain = ctx.createGain();
          noteGain.gain.setValueAtTime(0.0001, noteStart);
          noteGain.gain.linearRampToValueAtTime(n.gain, noteStart + 0.012);
          noteGain.gain.exponentialRampToValueAtTime(0.0001, noteEnd);
          noteGain.connect(masterGain);

          const oscFund = ctx.createOscillator();
          oscFund.type = "sine";
          oscFund.frequency.setValueAtTime(n.freq, noteStart);
          oscFund.connect(noteGain);
          oscFund.start(noteStart);
          oscFund.stop(noteEnd);

          const oscHarm = ctx.createOscillator();
          oscHarm.type = "triangle";
          oscHarm.frequency.setValueAtTime(n.freq * 2, noteStart);
          const harmGain = ctx.createGain();
          harmGain.gain.setValueAtTime(0.25, noteStart);
          harmGain.gain.exponentialRampToValueAtTime(0.0001, noteStart + Math.min(n.dur * 0.6, 0.22));
          oscHarm.connect(harmGain);
          harmGain.connect(noteGain);
          oscHarm.start(noteStart);
          oscHarm.stop(noteEnd);
        });
      }
    } catch (e) {
      console.debug("Audio synthesis error:", e);
    }
  }

  let lastChimePlayedAt = 0;
  // Global notification chime player (supports presets and custom uploaded audio)
  window.playGlobalNotificationChime = function(soundTypeOverride, customUrlOverride) {
    const now = Date.now();
    if (!soundTypeOverride && (now - lastChimePlayedAt < 600)) {
      return;
    }
    lastChimePlayedAt = now;
    const targetSound = soundTypeOverride || orgNotificationSound || "sales_flourish";
    const targetCustomUrl = customUrlOverride || orgCustomSoundUrl;

    // 1. Play custom audio file if active
    if (targetSound === "custom" && targetCustomUrl) {
      try {
        const audio = new Audio(targetCustomUrl);
        audio.volume = 0.85;
        const p = audio.play();
        if (p !== undefined) {
          p.catch(err => {
            console.debug("Custom audio playback failed, falling back to synthesis:", err);
            synthesizePresetChime("sales_flourish");
          });
        }
        return;
      } catch (err) {
        console.debug("Custom audio init error:", err);
      }
    }

    // 2. Synthesize requested or configured preset
    synthesizePresetChime(targetSound);
  };

  window.previewSound = function(soundType, customUrl) {
    window.playGlobalNotificationChime(soundType, customUrl);
  };

  // ==========================================
  // BACKGROUND TAB ALERT: TITLE FLASHING & DESKTOP NOTIFICATIONS
  // ==========================================
  let titleFlashingTimer = null;
  let originalPageTitle = document.title || "SparkText";
  let activeFlashText = "";

  window.startTitleFlashing = function(alertText) {
    activeFlashText = alertText || "🔔 (1) Needs Agent Attention! — SparkText";
    if (titleFlashingTimer) return;
    if (document.title && !document.title.startsWith("🔔") && !document.title.startsWith("🎯") && !document.title.startsWith("💬")) {
      originalPageTitle = document.title;
    }
    let toggle = false;
    titleFlashingTimer = setInterval(() => {
      document.title = toggle ? activeFlashText : originalPageTitle;
      toggle = !toggle;
    }, 900);
  };

  window.stopTitleFlashing = function() {
    if (titleFlashingTimer) {
      clearInterval(titleFlashingTimer);
      titleFlashingTimer = null;
      if (originalPageTitle) {
        document.title = originalPageTitle;
      }
    }
  };

  window.addEventListener("focus", () => window.stopTitleFlashing());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      window.stopTitleFlashing();
    }
  });

  window.showDesktopNotification = function(toastData) {
    if (!("Notification" in window)) return;
    if (Notification.permission !== "granted") return;
    if (!toastData) return;

    // STRICT FILTER 1: ONLY needs_human, lead_assigned and call reminders trigger desktop notifications
    const isAllowedType = toastData.type === "needs_human" || toastData.type === "lead_assigned" || toastData.type === "call_reminder" || toastData.status === "needs_human";
    if (!isAllowedType) {
      return;
    }

    // STRICT FILTER 2: TARGETED ROUTING RULE
    // If assigned to another agent, NEVER show desktop notification
    const assignedId = toastData.assigned_to_id;
    if (assignedId && parseInt(assignedId, 10) !== currentUserId) {
      return;
    }

    try {
      let title = toastData.title;
      if (!title) {
        if (toastData.type === "lead_assigned") title = "🎯 New Lead Assigned";
        else title = "🔔 Needs Agent Attention";
      }
      const body = toastData.body || "A customer requires human agent assistance.";
      const notif = new Notification(title, {
        body: body,
        icon: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%230f766e' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 19 9.5 9.5 13 14 20 5'/%3E%3C/svg%3E",
        tag: toastData.type === "call_reminder" ? "sparktext-" + toastData.id : "sparktext-" + (toastData.conversation_id || Date.now()),
        renotify: true,
        requireInteraction: toastData.type === "call_reminder" && toastData.stage === "now",
      });
      notif.onclick = function() {
        window.focus();
        const chatUrl = toastData.direct_url || toastData.url || (toastData.conversation_id ? `/inbox/${toastData.conversation_id}/` : "/inbox/");
        window.location.href = chatUrl;
        notif.close();
      };
    } catch (e) {
      console.debug("Desktop notification error:", e);
    }
  };

  // Update the Sidebar Unread Badge in real-time
  window.updateSidebarUnreadCount = function(count) {
    const badge = document.getElementById("sidebar-unread-badge");
    if (!badge) return;
    const num = parseInt(count, 10);
    if (!isNaN(num) && num > 0) {
      badge.textContent = num;
      badge.classList.remove("hidden");
      badge.classList.add("scale-110");
      setTimeout(() => badge.classList.remove("scale-110"), 250);
    } else {
      badge.classList.add("hidden");
      badge.textContent = "0";
    }
  };

  // Display a floating Toast Notification across all pages
  window.showGlobalToast = function(toastData) {
    if (!toastData) return;
    const container = document.getElementById("global-toasts-container");
    if (!container) return;

    const toastId = "toast-" + Date.now() + "-" + Math.floor(Math.random() * 1000);
    const isHandoff = toastData.type === "needs_human";
    const isLeadAssigned = toastData.type === "lead_assigned";
    const isCall = toastData.type === "call_reminder";
    const toast = document.createElement("div");
    toast.id = toastId;

    let cardStyle = "bg-amber-50/98 border-amber-300 text-amber-950";
    let icon = "⚠️";
    let badgeClass = "bg-amber-100 text-amber-700 border-amber-200";
    let actionText = "Open Conversation →";
    let actionBtnClass = "text-amber-800 hover:text-amber-950 font-bold underline";
    let title = toastData.title || "Needs Agent Attention";

    if (isLeadAssigned) {
      cardStyle = "bg-gradient-to-r from-emerald-50/98 to-teal-50/98 border-emerald-300 text-emerald-950 ring-2 ring-emerald-400/30";
      icon = "🎯";
      badgeClass = "bg-emerald-100 text-emerald-800 border-emerald-200";
      actionText = "Jump to Chat →";
      actionBtnClass = "px-2.5 py-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-[11px] shadow-2xs";
      title = toastData.title || "🎯 New Qualified Lead Assigned";
    }
    if (isCall) {
      const callNow = toastData.stage === "now" || toastData.stage === "missed";
      cardStyle = callNow
        ? "bg-gradient-to-r from-indigo-50/98 to-violet-50/98 border-indigo-300 text-indigo-950 ring-2 ring-indigo-400/40"
        : "bg-white/98 border-indigo-200 text-indigo-950";
      icon = toastData.stage === "missed" ? "⚠️"
        : (["booked", "moved", "cancelled", "pool", "assigned", "escalated"].includes(toastData.stage) ? "📅" : "📞");
      badgeClass = "bg-indigo-100 text-indigo-700 border-indigo-200";
      actionText = toastData.conversation_id ? "Open chat →" : "Open →";
      actionBtnClass = "px-2.5 py-1 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white font-bold text-[11px] shadow-2xs";
      title = toastData.title || "📞 Call reminder";
    }

    toast.className = `pointer-events-auto flex items-start gap-3 p-3.5 rounded-2xl shadow-xl border transition-all duration-300 transform translate-y-3 opacity-0 ${cardStyle}`;
    const body = toastData.body || "";
    const chatUrl = toastData.direct_url || toastData.url || (toastData.conversation_id ? `/inbox/${toastData.conversation_id}/` : "/campaigns/");

    function esc(str) {
      const d = document.createElement("div");
      d.appendChild(document.createTextNode(str || ""));
      return d.innerHTML;
    }

    toast.innerHTML = `
      <div class="w-8 h-8 rounded-xl ${badgeClass} border flex items-center justify-center shrink-0 text-sm font-bold shadow-2xs">
        ${icon}
      </div>
      <div class="flex-1 min-w-0 pr-1">
        <div class="flex items-center justify-between gap-1">
          <h4 class="text-xs font-bold truncate ${isCall ? 'text-indigo-950' : (isLeadAssigned ? 'text-emerald-950' : 'text-amber-950')}">${esc(title)}</h4>
          <span class="text-[10px] text-gray-400 font-medium shrink-0">just now</span>
        </div>
        <p class="text-[11px] ${isCall ? 'text-indigo-900/90 font-semibold' : (isLeadAssigned ? 'text-emerald-900/90 font-semibold' : 'text-amber-900/90')} line-clamp-2 mt-0.5 leading-snug">${esc(body)}</p>
        <div class="mt-2.5 flex items-center justify-between gap-2">
          <a href="${chatUrl}" onclick="if (typeof window.markConversationNotificationsRead === 'function') window.markConversationNotificationsRead('${toastData.conversation_id || ''}');" class="inline-flex items-center gap-1 text-[11px] ${actionBtnClass}">
            <span>${actionText}</span>
          </a>
          ${(function() {
            if (isCall) {
              // A call that's due (or overdue): ✓ Called records it; dialling the number from here counts too
              const markable = toastData.event_id && ["soon", "now", "assigned", "missed"].includes(toastData.stage);
              const eventId = markable ? Number(toastData.event_id) : "";
              const phone = toastData.contact_phone
                ? `<a href="tel:${esc(toastData.contact_phone)}" ${markable ? `data-dial-call="${eventId}"` : ""} class="inline-flex items-center gap-1 text-[10px] font-semibold text-indigo-700 bg-indigo-50 border border-indigo-200 px-1.5 py-0.5 rounded shrink-0 hover:bg-indigo-100">📞 ${esc(toastData.contact_phone)}</a>`
                : "";
              const called = markable
                ? `<button type="button" data-mark-called="${eventId}" class="inline-flex items-center text-[10px] font-bold text-white bg-emerald-600 hover:bg-emerald-700 px-1.5 py-0.5 rounded shrink-0 cursor-pointer disabled:opacity-60">✓ Called</button>`
                : "";
              return `<span class="flex items-center gap-1.5 shrink-0">${phone}${called}</span>`;
            }
            const toastAssignedToId = toastData.assigned_to_id;
            const isAssignedToMe = toastAssignedToId && parseInt(toastAssignedToId, 10) === currentUserId;
            if (isAssignedToMe) {
              return '<span class="inline-flex items-center text-[10px] font-semibold text-emerald-800 bg-emerald-100 border border-emerald-200 px-1.5 py-0.2 rounded shrink-0">Assigned to you</span>';
            } else if (toastData.assigned_to_name) {
              return `<span class="inline-flex items-center text-[10px] font-semibold text-slate-700 bg-slate-100 border border-slate-200 px-1.5 py-0.2 rounded shrink-0">Assigned: ${esc(toastData.assigned_to_name)}</span>`;
            } else {
              return '<span class="inline-flex items-center text-[10px] font-semibold text-amber-800 bg-amber-100/90 border border-amber-200 px-1.5 py-0.2 rounded shrink-0">Unassigned</span>';
            }
          })()}
        </div>
      </div>
      <button type="button" onclick="dismissToast('${toastId}')" class="text-gray-400 hover:text-gray-600 text-xs shrink-0 cursor-pointer p-0.5" aria-label="Close">
        ✕
      </button>
    `;

    container.appendChild(toast);

    // ✓ Called / dialling the number: the call counts as made
    const markBtn = toast.querySelector("[data-mark-called]");
    const markDone = () => { if (markBtn) { markBtn.disabled = true; markBtn.textContent = "✓ Done"; } };
    if (markBtn) {
      markBtn.addEventListener("click", async () => {
        markBtn.disabled = true;
        if (await window.markCallMade(markBtn.dataset.markCalled)) {
          markDone();
          setTimeout(() => dismissToast(toastId), 1200);
        } else {
          markBtn.disabled = false;
        }
      });
    }
    const dialLink = toast.querySelector("[data-dial-call]");
    if (dialLink) {
      dialLink.addEventListener("click", () => {
        window.markCallMade(dialLink.dataset.dialCall, { quiet: true }).then((ok) => { if (ok) markDone(); });
      });
    }

    // Animate in
    requestAnimationFrame(() => {
      toast.classList.remove("translate-y-3", "opacity-0");
      toast.classList.add("translate-y-0", "opacity-100");
    });

    // Sync active notification chime if provided in toast
    if (toastData && toastData.notification_sound) {
      orgNotificationSound = toastData.notification_sound;
    }
    if (toastData && toastData.custom_sound_url !== undefined) {
      orgCustomSoundUrl = toastData.custom_sound_url;
    }

    // Play chime
    window.playGlobalNotificationChime();

    // If user is on another tab or window is not focused, trigger title flashing & desktop notification
    if (document.hidden || !document.hasFocus()) {
      const alertTitle = isCall
        ? (toastData.stage === "now" ? "📞 Time to call! — SparkText"
           : (toastData.stage === "missed" ? "⚠️ Call not made — SparkText" : "📞 Call reminder — SparkText"))
        : (isLeadAssigned ? "🎯 (1) New Lead Assigned! — SparkText" : "🔔 (1) Needs Agent Attention! — SparkText");
      window.startTitleFlashing(alertTitle);
      window.showDesktopNotification(toastData);
    }

    // Auto-dismiss (a "time to call" alert stays up for a minute so it isn't missed)
    const stayMs = isCall ? (["now", "missed"].includes(toastData.stage) ? 60000 : 15000) : 6500;
    let timer = setTimeout(() => dismissToast(toastId), stayMs);
    toast.addEventListener("mouseenter", () => clearTimeout(timer));
    toast.addEventListener("mouseleave", () => {
      timer = setTimeout(() => dismissToast(toastId), isCall ? 8000 : 4000);
    });
  };

  // Heartbeat: a connection can die without the browser noticing for minutes (laptop asleep, Wi-Fi change, a
  // tunnel or proxy dropping it), and every push in that time would be lost. Every 25 s we send "ping"; no
  // "pong" within 10 s means it's dead, so we reconnect at once (and the page re-checks what it missed). The
  // pings also stop proxies from closing a quiet connection.
  const PING_EVERY_MS = 25000, PONG_WAIT_MS = 10000;
  let heartbeatTimer = null, pongTimer = null;
  function stopHeartbeat() {
    clearInterval(heartbeatTimer);
    clearTimeout(pongTimer);
    heartbeatTimer = pongTimer = null;
  }
  function pingNow() {
    const sock = globalInboxSocket;
    if (!sock || sock.readyState !== WebSocket.OPEN || pongTimer) return;     // one ping waiting at a time
    try { sock.send(JSON.stringify({ type: "ping" })); } catch (e) {}
    pongTimer = setTimeout(() => {
      pongTimer = null;
      // No answer: give up on it now instead of waiting for the browser to notice
      try { sock.onopen = sock.onmessage = sock.onclose = sock.onerror = null; sock.close(); } catch (e) {}
      socketGone(sock, 0);
    }, PONG_WAIT_MS);
  }
  function socketGone(sock, retryMs) {
    if (sock !== globalInboxSocket) return;                                // one we already gave up on
    stopHeartbeat();
    globalInboxSocket = null;
    window.dispatchEvent(new CustomEvent("sparktext:live", { detail: { up: false } }));
    clearTimeout(globalReconnectTimer);
    globalReconnectTimer = setTimeout(initGlobalInboxSocket, retryMs);
  }
  // Back from sleep, offline or a hidden tab: check the connection straight away (or reconnect now)
  function checkConnectionNow() {
    if (document.hidden) return;
    if (globalInboxSocket) { pingNow(); return; }
    clearTimeout(globalReconnectTimer);
    initGlobalInboxSocket();
  }
  document.addEventListener("visibilitychange", checkConnectionNow);
  window.addEventListener("online", checkConnectionNow);

  // Initialize Global Inbox WebSocket
  function initGlobalInboxSocket() {
    if (globalInboxSocket && (globalInboxSocket.readyState === WebSocket.OPEN || globalInboxSocket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    try {
      const sock = globalInboxSocket = new WebSocket(inboxWsUrl);

      globalInboxSocket.onmessage = function(e) {
        clearTimeout(pongTimer);                  // anything from the server shows the connection is alive
        pongTimer = null;
        try {
          const data = JSON.parse(e.data);
          if (data.type === "pong") return;

          // Real-time notification sound/ringtone synchronization across all agency users
          if (data.event === "notification_sound_update") {
            if (data.notification_sound) {
              orgNotificationSound = data.notification_sound;
            }
            if (data.custom_sound_url !== undefined) {
              orgCustomSoundUrl = data.custom_sound_url;
            }
            const activeLabel = document.getElementById("active-sound-label");
            if (activeLabel && data.notification_sound_display) {
              activeLabel.textContent = data.notification_sound_display;
            }
            return;
          }

          // "Call me now" hot leads changed (new one, someone took it, ignored...): re-check at once
          if (data.event === "urgent_refresh") {
            if (typeof window.refreshHotLeads === "function") window.refreshHotLeads();
            return;
          }

          // Calendar call reminders / bookings for this person
          if (data.event === "call_reminder") {
            const rem = data.reminder || {};
            if (rem.assigned_to_id && parseInt(rem.assigned_to_id, 10) !== currentUserId) return;
            if (typeof window.addNotification === "function") {
              window.addNotification({
                id: rem.id || ("call-" + Date.now()),
                type: "call_reminder",
                stage: rem.stage,
                title: rem.title || "📞 Call reminder",
                body: rem.body || "",
                when_text: rem.when_text || "",
                conversation_id: rem.conversation_id,
                url: rem.url || "/calendar/",
                assigned_to_id: rem.assigned_to_id,
                is_assigned_to_me: true,
                timestamp: rem.timestamp || Date.now(),
                read: false,
              });
            }
            window.showGlobalToast(Object.assign({}, rem, { type: "call_reminder", direct_url: rem.url }));
            window.dispatchEvent(new CustomEvent("call_reminder", { detail: rem }));
            return;
          }

          // Real-time lead claim / assignment synchronization:
          // When an unassigned lead is claimed or assigned to an agent, remove it from other agents' notification lists!
          if (data.event === "conversation_assigned") {
            const convId = data.conversation_id;
            const assignedToId = data.assigned_to_id;
            const isAssignedToMe = Boolean(assignedToId && parseInt(assignedToId, 10) === currentUserId);
            const isAssignedToOther = Boolean(assignedToId && parseInt(assignedToId, 10) !== currentUserId);

            if (isAssignedToOther) {
              // Claimed by or assigned to another agent -> remove from this agent's drawer
              currentNotifications = currentNotifications.filter(item => {
                return parseInt(item.conversation_id, 10) !== parseInt(convId, 10);
              });
              saveStoredNotifications(currentNotifications);
              renderNotificationsUI();
            } else if (isAssignedToMe) {
              // Assigned to this agent -> update badge
              currentNotifications.forEach(item => {
                if (parseInt(item.conversation_id, 10) === parseInt(convId, 10)) {
                  item.assigned_to_id = currentUserId;
                  item.assigned_to_name = "You";
                  item.is_assigned_to_me = true;
                }
              });
              saveStoredNotifications(currentNotifications);
              renderNotificationsUI();
            }
            window.dispatchEvent(new CustomEvent("conversation_assigned", { detail: data }));
            return;
          }

          if (data.event === "inbox_update") {
            // Dynamically sync sound from payload if present
            if (data.notification_sound) {
              orgNotificationSound = data.notification_sound;
            }
            if (data.custom_sound_url !== undefined) {
              orgCustomSoundUrl = data.custom_sound_url;
            }
            if (data.toast && data.toast.notification_sound) {
              orgNotificationSound = data.toast.notification_sound;
            }
            if (data.toast && data.toast.custom_sound_url !== undefined) {
              orgCustomSoundUrl = data.toast.custom_sound_url;
            }

            // 1. Update the sidebar unread badge immediately
            if (data.nav_unread_count !== undefined) {
              window.updateSidebarUnreadCount(data.nav_unread_count);
            }

            // 2. Targeted notification routing:
            // Only notify (toast & chime & notification center) if:
            // - Conversation is unassigned (send to everyone in org)
            // - OR conversation is assigned specifically to this user
            const activeConvId = getActiveConversationId();
            const incomingConvId = data.conversation?.id || data.toast?.conversation_id;
            const isViewingThisChat = Boolean(
              activeConvId &&
              incomingConvId &&
              parseInt(activeConvId, 10) === parseInt(incomingConvId, 10)
            );
            const isTabHidden = document.hidden || !document.hasFocus();
            const isDirectlyActiveInForeground = isViewingThisChat && !isTabHidden;

            const isNeedsHumanOrAssigned = data.toast && (
              data.toast.type === "needs_human" ||
              data.toast.type === "lead_assigned" ||
              data.toast.status === "needs_human"
            );

            if (isNeedsHumanOrAssigned) {
              const toastAssignedToId = data.toast.assigned_to_id || data.conversation?.assigned_to_id;
              const isAssigned = Boolean(toastAssignedToId);
              const isAssignedToMe = Boolean(toastAssignedToId && parseInt(toastAssignedToId, 10) === currentUserId);
              const isAssignedToOther = Boolean(toastAssignedToId && parseInt(toastAssignedToId, 10) !== currentUserId);

              // TARGETED ROUTING RULE:
              // 1. If assigned: ONLY notify the assigned agent (isAssignedToMe).
              // 2. If unassigned: notify everyone in the org.
              if (isAssigned && !isAssignedToMe) {
                return;
              }

              const notifObj = {
                id: "notif-" + Date.now() + "-" + Math.floor(Math.random() * 1000),
                type: data.toast.type || "needs_human",
                title: data.toast.title || "Needs Agent Attention",
                body: data.toast.body || "",
                conversation_id: data.toast.conversation_id || data.conversation?.id,
                url: data.toast.direct_url || (data.toast.conversation_id ? `/inbox/${data.toast.conversation_id}/` : "/inbox/"),
                assigned_to_id: toastAssignedToId,
                assigned_to_name: data.toast.assigned_to_name || (isAssignedToMe ? "You" : null),
                is_assigned_to_me: isAssignedToMe,
                timestamp: Date.now(),
                read: isDirectlyActiveInForeground,
              };

              if (typeof window.addNotification === "function") {
                window.addNotification(notifObj);
              }

              if (isDirectlyActiveInForeground && activeConvId) {
                window.markConversationNotificationsRead(activeConvId);
              }

              if (!isDirectlyActiveInForeground) {
                window.showGlobalToast(data.toast);
              } else {
                window.playGlobalNotificationChime();
              }
            }

            // 3. If on /inbox/, update the active sidebar conversation card
            if (typeof updateSidebarCard === "function" && data.conversation) {
              updateSidebarCard(data.conversation, data);
            }

            // Forward real-time inbox update to any active view listeners (e.g. Dashboard)
            window.dispatchEvent(new CustomEvent("inbox_update", { detail: data }));
          } else if (data.event === "campaign_list_update") {
            // Forward campaign creation/status events to any active view listeners
            window.dispatchEvent(new CustomEvent("campaign_list_update", { detail: data }));
          } else if (data.event === "dashboard_refresh") {
            // An opt-out, availability or deleted leads: the dashboard re-reads its numbers
            window.dispatchEvent(new CustomEvent("dashboard_refresh", { detail: data }));
          }
        } catch (err) {
          console.debug("Global WS message parse error:", err);
        }
      };

      // Up: start the heartbeat and tell the page (the hot-lead banner stops checking on a timer)
      globalInboxSocket.onopen = function() {
        stopHeartbeat();
        heartbeatTimer = setInterval(pingNow, PING_EVERY_MS);
        window.dispatchEvent(new CustomEvent("sparktext:live", { detail: { up: true } }));
      };

      globalInboxSocket.onclose = function() {
        socketGone(sock, 3500);
      };

      globalInboxSocket.onerror = function() {
        try { sock.close(); } catch (e) {}
      };
    } catch (err) {
      console.debug("Global WS error:", err);
    }
  }

  document.addEventListener("DOMContentLoaded", initGlobalInboxSocket);
  if (document.readyState === "complete" || document.readyState === "interactive") {
    initGlobalInboxSocket();
  }
})();

