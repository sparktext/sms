// "Call me now" hot leads ringing / banner (was inline in base_app.html)
// "Call me now" hot leads: ring until this person clicks Call or Ignore; a red banner for the whole team
// until someone clicks Call. The server pushes every change over the live connection ("urgent_refresh"), so
// while it's connected nothing is checked on a timer; while it's down, every 5 s.
(function () {
  const HOT_URL = window.APP_CONFIG.urls.hotLeads;
  const RING_EVERY_MS = 4000;          // a chime every few seconds...
  const RING_FOR_MS = 120000;          // ...for 2 minutes per lead, then a quiet pulse (the banner stays)
  let leads = [], serverOffset = 0, busy = {}, lastJson = "";
  const banner = document.getElementById("hot-lead-banner");
  const cards = document.getElementById("hot-lead-cards");
  if (!banner || !cards) return;

  const csrf = () => ((document.cookie.match(/(^|;)\s*csrftoken=([^;]+)/) || [])[2] || "");
  // Each "call me now" rings for 2 minutes from when THIS ask first showed (a lead asking again later, on the
  // same calendar entry, rings again). Shared by every open tab.
  function firstSeen(l) {
    const id = l.id + ":" + (l.ring_key || l.asked_at_ms) + (l.escalated ? ":escalated" : "");
    const key = "sparktext:hot:" + id;
    try {
      const v = parseInt(localStorage.getItem(key) || "0", 10);
      if (v) return v;
      localStorage.setItem(key, String(Date.now()));
    } catch (e) {}
    firstSeen.mem = firstSeen.mem || {};
    return (firstSeen.mem[id] = firstSeen.mem[id] || Date.now());
  }
  const ringing = (l) => l.ring && Date.now() - firstSeen(l) < RING_FOR_MS;
  const waited = (l) => {
    const secs = Math.max(0, Math.floor((Date.now() + serverOffset - l.asked_at_ms) / 1000));
    return Math.floor(secs / 60) + ":" + String(secs % 60).padStart(2, "0");
  };
  const prettyPhone = (p) => {
    const m = String(p || "").match(/^\+1(\d{3})(\d{3})(\d{4})$/);
    return m ? "+1 (" + m[1] + ") " + m[2] + "-" + m[3] : String(p || "");
  };
  const clock = (l, before) => { const n = el("span", "", before + waited(l)); n.dataset.hotClock = l.id; n.dataset.before = before; return n; };
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text) n.textContent = text; return n; };

  async function post(url) {
    const res = await fetch(url, { method: "POST", headers: { "X-CSRFToken": csrf(), "X-Requested-With": "XMLHttpRequest" } });
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok || data.status !== "success") throw new Error(data.message || "Something went wrong. Please try again.");
    return data;
  }
  // Called: the lead is yours and the ringing stops for everyone; then the card asks how the call went
  const asking = {};
  async function callLead(l, btn) {
    if (busy[l.id]) return;
    busy[l.id] = true;
    if (btn) btn.disabled = true;
    try {
      const data = await post("/calls/hot/" + l.id + "/answer/");
      asking[l.id] = Object.assign({}, l, { chat_url: data.chat_url || l.chat_url, askedLocallyAt: Date.now() });
      leads = leads.filter((x) => x.id !== l.id);
      render();
    } catch (err) {
      if (window.showGlobalToast) window.showGlobalToast({ type: "needs_human", title: "Couldn't take the call", body: err.message });
      refresh();
    } finally { busy[l.id] = false; if (btn) btn.disabled = false; }
  }
  // Copy the lead's number (to dial from a phone or softphone). Copying isn't taking the call: only Call
  // stops the ringing for everyone, so the button says so.
  async function copyNumber(l, btn) {
    let ok = false;
    try { await navigator.clipboard.writeText(l.phone); ok = true; } catch (e) {
      try {
        const t = document.createElement("textarea");
        t.value = l.phone; t.setAttribute("readonly", ""); t.style.position = "fixed"; t.style.opacity = "0";
        document.body.appendChild(t); t.select(); ok = document.execCommand("copy"); t.remove();
      } catch (e2) {}
    }
    const original = btn.innerHTML;
    btn.textContent = ok ? "✓ Copied" : "Copy failed";
    setTimeout(() => { btn.innerHTML = original; }, 2000);
    if (ok && window.showGlobalToast) {
      window.showGlobalToast({ type: "needs_human", title: "📋 " + l.phone + " copied",
                               body: "Click Called once you've called, so your team knows you've got it." });
    }
  }
  const copyButton = (l, cls) => {
    const b = el("button", cls, "📋 Copy number");
    b.type = "button";
    b.title = "Copy " + l.phone;
    b.addEventListener("click", () => copyNumber(l, b));
    return b;
  };

  // After Called: the lead's stage. The four call results as buttons, any other stage from a short list
  const stagesList = () => { try { return JSON.parse(document.getElementById("lead-stages")?.textContent || "[]"); } catch (e) { return []; } };
  const CALL_STAGES = ["No Answer", "Voicemail", "Talked"];
  async function saveStage(l, stage, control) {
    if (busy[l.id]) return;
    busy[l.id] = true;
    control.disabled = true;
    try {
      const res = await fetch("/calls/" + l.id + "/outcome/", { method: "POST", body: new URLSearchParams({ stage }),
        headers: { "X-CSRFToken": csrf(), "X-Requested-With": "XMLHttpRequest" } });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== "success") throw new Error(data.message || "Couldn't save that. Please try again.");
      delete asking[l.id];
      const chat = data.chat_url || l.chat_url;
      if (!NO_TRANSCRIPT.includes(stage)) {
        transcribing[l.id] = Object.assign({}, l, { chat_url: chat, draft: loadDraft(l.id), file: null,
                                                    askedLocallyAt: Date.now() });
        render();
        return;
      }
      render();
      goToChat(chat);
    } catch (err) {
      if (window.showGlobalToast) window.showGlobalToast({ type: "needs_human", title: "Couldn't save", body: err.message });
    } finally { busy[l.id] = false; control.disabled = false; }
  }
  const goToChat = (chat) => { if (chat && !location.pathname.startsWith(chat)) setTimeout(() => { window.location.href = chat; }, 300); };

  // They talked: "Add the call transcript", pasted or a file (.txt .vtt .srt .md .docx); Skip is fine too
  const NO_TRANSCRIPT = ["Called", "No Answer", "Voicemail"];
  const transcribing = {};
  const draftKey = (id) => "sparktext:transcript:" + id;
  const loadDraft = (id) => { try { return localStorage.getItem(draftKey(id)) || ""; } catch (e) { return ""; } };
  const keepDraft = (id, text) => { try { text ? localStorage.setItem(draftKey(id), text) : localStorage.removeItem(draftKey(id)); } catch (e) {} };
  async function saveTranscript(l, btn) {
    const t = transcribing[l.id];
    if (!t || busy[l.id]) return;
    const cardEl = btn.closest(".hot-card");
    const onCard = cardEl ? cardEl.querySelector('input[type="file"]')?.files?.[0] : null;
    if (onCard) t.file = onCard;
    const typed = cardEl ? cardEl.querySelector("textarea")?.value : null;
    if (typeof typed === "string") t.draft = typed;
    if (!(t.draft || "").trim() && !t.file) {
      if (window.showGlobalToast) window.showGlobalToast({ type: "needs_human", title: "Nothing to save", body: "Paste the transcript or choose a file, or click Skip." });
      return;
    }
    busy[l.id] = true;
    btn.disabled = true;
    try {
      const body = new FormData();
      body.append("text", t.draft);
      if (t.file) body.append("file", t.file);
      const res = await fetch("/calls/" + l.id + "/transcript/save/", { method: "POST", body,
        headers: { "X-CSRFToken": csrf(), "X-Requested-With": "XMLHttpRequest" } });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== "success") throw new Error(data.message || "Couldn't save the transcript. Please try again.");
      delete transcribing[l.id];
      keepDraft(l.id, "");
      render();
      goToChat(data.chat_url || t.chat_url);
    } catch (err) {
      if (window.showGlobalToast) window.showGlobalToast({ type: "needs_human", title: "Couldn't save", body: err.message });
    } finally { busy[l.id] = false; btn.disabled = false; }
  }
  function transcriptCard(l) {
    const t = transcribing[l.id];
    const card = el("div", "hot-card pointer-events-auto overflow-hidden rounded-2xl bg-white border border-gray-200 shadow-xl");
    card.dataset.id = l.id;
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", "Call transcript for " + l.name);
    const body = el("div", "p-4");
    body.appendChild(el("p", "text-xs font-medium text-gray-500", "Talked with " + l.name));
    body.appendChild(el("p", "mt-0.5 text-base font-bold text-gray-900", "Add the call transcript"));
    const text = el("textarea", "mt-3 w-full h-28 px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500 resize-none");
    text.placeholder = "Paste the transcript here…";
    text.value = t.draft;
    text.addEventListener("input", () => { if (transcribing[l.id]) transcribing[l.id].draft = text.value; keepDraft(l.id, text.value); });
    body.appendChild(text);
    const fileRow = el("label", "mt-2 flex items-center gap-2 text-xs text-gray-600 cursor-pointer");
    const fileInput = el("input", "block w-full text-xs text-gray-600 file:mr-2 file:px-3 file:py-1.5 file:rounded-lg file:border file:border-gray-200 file:bg-white file:text-gray-700 file:text-xs file:font-medium file:cursor-pointer");
    fileInput.type = "file";
    fileInput.accept = ".txt,.vtt,.srt,.md,.docx,.pdf";
    if (t.file) { try { const dt = new DataTransfer(); dt.items.add(t.file); fileInput.files = dt.files; } catch (e) {} }
    fileInput.addEventListener("change", () => { if (transcribing[l.id]) transcribing[l.id].file = fileInput.files[0] || null; });
    fileRow.appendChild(fileInput);
    body.appendChild(fileRow);
    body.appendChild(el("p", "mt-1 text-[11px] text-gray-400", "Or upload a file: .pdf, .docx, .txt, .vtt, .srt or .md"));
    const actions = el("div", "mt-3 flex items-center justify-end gap-2");
    const skip = el("button", "px-3 py-2 text-sm font-medium text-gray-500 hover:text-gray-800 rounded-xl cursor-pointer", "Skip");
    skip.type = "button";
    skip.addEventListener("click", async () => {
      skip.disabled = true;
      try {
        await fetch("/calls/" + l.id + "/transcript/skip/", { method: "POST",
          headers: { "X-CSRFToken": csrf(), "X-Requested-With": "XMLHttpRequest" } });
      } catch (e) {}
      delete transcribing[l.id];
      keepDraft(l.id, "");
      render();
      goToChat(t.chat_url);
    });
    const save = el("button", "px-4 py-2 text-sm font-semibold text-white bg-brand-600 hover:bg-brand-700 rounded-xl cursor-pointer disabled:opacity-60", "Save");
    save.type = "button";
    save.addEventListener("click", () => saveTranscript(l, save));
    actions.append(skip, save);
    body.appendChild(actions);
    card.appendChild(body);
    return card;
  }
  function outcomeCard(l) {
    const card = el("div", "hot-card pointer-events-auto overflow-hidden rounded-2xl bg-white border border-gray-200 shadow-xl");
    card.dataset.id = l.id;
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", "Lead stage for " + l.name);
    const body = el("div", "p-4");
    body.appendChild(el("p", "text-xs font-medium text-gray-500", "Called " + l.name));
    body.appendChild(el("p", "mt-0.5 text-base font-bold text-gray-900", "Lead stage?"));
    const grid = el("div", "mt-3 grid grid-cols-3 gap-2");
    stagesList().filter((st) => CALL_STAGES.includes(st.value)).forEach((st) => {
      const b = el("button", "px-3 py-2.5 text-sm font-semibold rounded-xl border cursor-pointer disabled:opacity-60 " +
        (st.value === "Talked" ? "text-white bg-emerald-600 border-emerald-600 hover:bg-emerald-700"
                               : "text-gray-800 bg-white border-gray-200 hover:bg-gray-50"), st.label);
      b.type = "button";
      b.addEventListener("click", () => saveStage(l, st.value, b));
      grid.appendChild(b);
    });
    body.appendChild(grid);
    const other = el("select", "mt-2 w-full text-sm px-3 py-2 rounded-xl border border-gray-200 bg-white text-gray-700 cursor-pointer");
    other.setAttribute("aria-label", "Other stage");
    other.appendChild(new Option("Other stage…", ""));
    stagesList().filter((st) => !CALL_STAGES.includes(st.value)).forEach((st) => other.appendChild(new Option(st.label, st.value)));
    other.addEventListener("change", () => { if (other.value) saveStage(l, other.value, other); });
    body.appendChild(other);
    card.appendChild(body);
    return card;
  }

  async function ignoreLead(l) {
    try { await post("/calls/hot/" + l.id + "/ignore/"); } catch (e) {}
    l.ring = false;
    render();
    refresh();
  }

  function render() {
    // banner: every hot lead nobody has called yet
    banner.textContent = "";
    banner.className = leads.length ? "mb-4 rounded-2xl border border-rose-300 bg-gradient-to-r from-rose-50 to-orange-50 shadow-sm divide-y divide-rose-200" : "hidden";
    leads.forEach((l) => {
      const row = el("div", "px-4 py-3 flex flex-col sm:flex-row sm:items-center gap-2 sm:gap-4");
      const text = el("div", "min-w-0 flex-1");
      text.appendChild(el("p", "text-sm font-bold text-rose-900", "🔥 " + l.name + " wants a call right now"));
      const sub = el("p", "text-[11px] text-rose-800/90", l.phone ? prettyPhone(l.phone) + " · " : "");
      sub.appendChild(clock(l, "waiting "));
      sub.appendChild(document.createTextNode(l.waiting_for ? " · waiting for " + l.waiting_for : " · nobody has taken it yet"));
      text.appendChild(sub);
      row.appendChild(text);
      const actions = el("div", "flex items-center gap-2 shrink-0");
      if (l.phone) actions.appendChild(copyButton(l, "px-2.5 py-1.5 text-xs font-semibold border border-rose-300 bg-white rounded-lg text-rose-900 hover:bg-rose-50 cursor-pointer"));
      if (l.chat_url) { const a = el("a", "px-2.5 py-1.5 text-xs font-semibold border border-rose-300 bg-white rounded-lg text-rose-900 hover:bg-rose-50", "Open chat"); a.href = l.chat_url; actions.appendChild(a); }
      if (l.can_call) { const b = el("button", "px-3 py-1.5 text-xs font-bold text-white bg-rose-600 hover:bg-rose-700 rounded-lg shadow-sm cursor-pointer disabled:opacity-60", "📞 Called"); b.type = "button"; b.addEventListener("click", () => callLead(l, b)); actions.appendChild(b); }
      row.appendChild(actions);
      banner.appendChild(row);
    });
    // ringing cards: only on the screens it rings for, until Called or Ignore
    cards.textContent = "";
    Object.values(asking).forEach((l) => cards.appendChild(outcomeCard(l)));
    Object.values(transcribing).forEach((l) => cards.appendChild(transcriptCard(l)));
    leads.filter((l) => l.ring).forEach((l) => {
      const card = el("div", "hot-card pointer-events-auto overflow-hidden rounded-2xl bg-white border border-rose-200 " + (ringing(l) ? "hot-ringing" : ""));
      card.dataset.id = l.id;
      card.setAttribute("role", "alertdialog");
      card.setAttribute("aria-label", l.name + " wants a call right now");

      // header strip: what this is, a live dot while ringing, and how long they've waited
      const head = el("div", "flex items-center justify-between gap-2 px-4 py-2 text-white " +
        (l.escalated ? "bg-gradient-to-r from-rose-800 to-rose-600" : "bg-gradient-to-r from-rose-600 to-orange-500"));
      const what = el("span", "flex items-center gap-2 text-[11px] font-bold uppercase tracking-wider");
      const live = el("span", "hot-live relative h-2 w-2");
      live.append(el("span", "absolute inline-flex h-full w-full rounded-full bg-white opacity-75 animate-ping"),
                  el("span", "relative inline-flex h-2 w-2 rounded-full bg-white"));
      what.append(live, el("span", "hot-bell", "🔥"),
                  document.createTextNode(l.escalated ? "Still waiting · nobody has called"
                    : (l.asks > 1 ? "Asked again · still waiting" : "Hot lead · wants a call now")));
      const timer = el("span", "text-[11px] font-semibold tabular-nums opacity-90");
      timer.appendChild(clock(l, ""));
      head.append(what, timer);
      card.appendChild(head);

      // who: initial, name, the number (with a copy icon right next to it)
      const body = el("div", "p-4");
      const who = el("div", "flex items-center gap-3");
      who.appendChild(el("div", "w-11 h-11 shrink-0 rounded-full bg-rose-100 text-rose-700 text-base font-bold flex items-center justify-center",
        (l.name || "#").trim().charAt(0).toUpperCase()));
      const info = el("div", "min-w-0 flex-1");
      info.appendChild(el("p", "text-base font-bold text-gray-900 truncate", l.name));
      if (l.phone) {
        const line = el("div", "flex items-center gap-1");
        line.appendChild(el("span", "font-mono text-sm text-gray-700 tracking-tight", prettyPhone(l.phone)));
        const copy = el("button", "inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[11px] font-semibold text-gray-500 hover:text-rose-700 hover:bg-rose-50 cursor-pointer");
        copy.type = "button";
        copy.title = "Copy " + l.phone;
        copy.setAttribute("aria-label", "Copy number " + l.phone);
        copy.innerHTML = '<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2" stroke-width="2"/><path stroke-linecap="round" stroke-width="2" d="M5 15V6a2 2 0 012-2h9"/></svg><span>Copy</span>';
        copy.addEventListener("click", () => copyNumber(l, copy));
        line.appendChild(copy);
        info.appendChild(line);
      }
      who.appendChild(info);
      body.appendChild(who);
      const note = el("p", "mt-2.5 text-[11px] text-gray-500",
        l.waiting_for ? "Their agent: " + l.waiting_for : "First to click Called gets the lead.");
      if (l.asks > 1) note.prepend(el("span", "mr-1.5 px-1.5 py-0.5 rounded-md bg-rose-100 text-rose-700 font-bold", "Asked " + l.asks + "×"));
      body.appendChild(note);

      // actions
      const actions = el("div", "mt-3 flex items-center gap-2");
      const callBtn = el("button", "flex-1 inline-flex items-center justify-center gap-2 px-3 py-2.5 text-sm font-bold text-white bg-rose-600 hover:bg-rose-700 rounded-xl shadow-sm cursor-pointer disabled:opacity-60");
      callBtn.type = "button";
      callBtn.innerHTML = '<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 5a2 2 0 012-2h3.28a1 1 0 01.948.684l1.498 4.493a1 1 0 01-.502 1.21l-2.257 1.13a11.042 11.042 0 005.516 5.516l1.13-2.257a1 1 0 011.21-.502l4.493 1.498a1 1 0 01.684.949V19a2 2 0 01-2 2h-1C9.716 21 3 14.284 3 6V5z"/></svg><span>Called</span>';
      callBtn.addEventListener("click", () => callLead(l, callBtn));
      const ignoreBtn = el("button", "px-3.5 py-2.5 text-sm font-semibold text-gray-500 hover:text-gray-800 hover:bg-gray-100 rounded-xl cursor-pointer", "Ignore");
      ignoreBtn.type = "button";
      ignoreBtn.addEventListener("click", () => ignoreLead(l));
      actions.append(callBtn, ignoreBtn);
      body.appendChild(actions);
      card.appendChild(body);
      cards.appendChild(card);
    });
  }

  async function refresh() {
    try {
      const res = await fetch(HOT_URL, { headers: { "X-Requested-With": "XMLHttpRequest", "X-Background-Poll": "1" } });
      if (!res.ok) return;
      const data = await res.json();
      if (data.server_now_ms) serverOffset = data.server_now_ms - Date.now();
      leads = data.leads || [];
      // calls I clicked Called on without giving the stage yet (the question follows me from page to page)
      const ask = Array.isArray(data.ask_stage) ? data.ask_stage : null;
      if (ask) {
        Object.keys(asking).forEach((id) => {
          const justCalled = asking[id].askedLocallyAt && Date.now() - asking[id].askedLocallyAt < 15000;
          if (!justCalled && !ask.some((a) => String(a.id) === id)) delete asking[id];   // answered elsewhere
        });
      }
      (ask || []).forEach((a) => { if (asking[a.id]) Object.assign(asking[a.id], a); else asking[a.id] = Object.assign({}, a); });
      const toTranscribe = Array.isArray(data.ask_transcript) ? data.ask_transcript : null;
      if (toTranscribe) {
        Object.keys(transcribing).forEach((id) => {
          const justAsked = transcribing[id].askedLocallyAt && Date.now() - transcribing[id].askedLocallyAt < 15000;
          if (!justAsked && !toTranscribe.some((a) => String(a.id) === id)) delete transcribing[id];
        });
        toTranscribe.forEach((a) => {
          if (transcribing[a.id]) Object.assign(transcribing[a.id], a);   // same object: keeps the chosen file
          else transcribing[a.id] = Object.assign({ draft: loadDraft(a.id), file: null }, a);
        });
      }
      const json = JSON.stringify([leads.map((l) => [l.id, l.asked_at_ms, l.ring_key, l.asks, l.ring, l.can_call, l.waiting_for, l.escalated]),
                                   Object.keys(asking), Object.keys(transcribing)]);
      if (json !== lastJson) { lastJson = json; render(); }        // re-draw only when something changed
    } catch (e) {}
  }
  window.refreshHotLeads = refresh;

  // The clocks tick every second. A hot lead stops showing an hour after they asked (the server's rule,
  // show_until_ms): an open page follows it by itself, nothing has to be pushed for that.
  setInterval(() => {
    const now = Date.now() + serverOffset;
    const current = leads.filter((l) => !l.show_until_ms || l.show_until_ms > now);
    if (current.length !== leads.length) { leads = current; lastJson = ""; render(); }
    document.querySelectorAll("[data-hot-clock]").forEach((n) => {
      const l = leads.find((x) => String(x.id) === n.dataset.hotClock);
      if (l) n.textContent = n.dataset.before + waited(l);
    });
  }, 1000);

  // The chime: every few seconds while a lead rings for this person, from ONE tab only (not a chorus)
  setInterval(() => {
    const ringingNow = leads.filter(ringing);
    cards.querySelectorAll(".hot-card").forEach((c) => c.classList.toggle("hot-ringing", ringingNow.some((l) => String(l.id) === c.dataset.id)));
    if (!ringingNow.length || typeof window.playGlobalNotificationChime !== "function") return;
    try {
      const last = parseInt(localStorage.getItem("sparktext:hot:lastChime") || "0", 10);
      if (Date.now() - last < RING_EVERY_MS - 800) return;             // another tab just rang
      localStorage.setItem("sparktext:hot:lastChime", String(Date.now()));
    } catch (e) {}
    window.playGlobalNotificationChime();
  }, RING_EVERY_MS);
  // Checking: none while the live connection is up (it pushes every change, and its heartbeat notices a dead
  // connection); every 5 s while it's down; and once when it comes back (anything pushed meanwhile was missed)
  const POLL_OFFLINE_MS = 5000;
  let live = false, pollTimer = null;
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (live) return;
    pollTimer = setTimeout(async () => { await refresh(); schedulePoll(); }, POLL_OFFLINE_MS);
  }
  window.addEventListener("sparktext:live", (e) => {
    const up = !!(e.detail && e.detail.up);
    if (up === live) return;
    live = up;
    if (up) refresh();
    schedulePoll();
  });
  schedulePoll();
  refresh();
})();

