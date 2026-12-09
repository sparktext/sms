// Lead page: save bar, panel resize, consent, conversation + reply, slide-in chat panel (was inline in contact_detail.html)
const CONTACT_PAGE = JSON.parse(document.getElementById("contact-config").textContent);

// Sticky save bar: counts what changed in this form (against the values the page loaded with). Once anything
// has, the bar sticks to the bottom of the screen with the count, Discard and Save, and leaving asks first.
(function () {
  const form = document.getElementById("editContactForm");
  const bar = document.getElementById("contactSaveBar");
  if (!form || !bar) return;
  const pill = document.getElementById("contactUnsaved");
  const text = document.getElementById("contactUnsavedText");
  const discard = document.getElementById("contactDiscard");
  const STICKY = ["sticky", "bottom-0", "z-20", "shadow-[0_-10px_24px_-14px_rgba(15,23,42,0.35)]"];
  let submitting = false;

  function changedCount() {
    let n = 0;
    for (const el of form.elements) {
      if (!el.name || el.disabled || ["hidden", "submit", "button", "reset"].includes(el.type)) continue;
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked !== el.defaultChecked) n += 1;
      } else if (el.tagName === "SELECT") {
        if ([...el.options].some((o) => o.selected !== o.defaultSelected)) n += 1;
      } else if ((el.value || "").trim() !== (el.defaultValue || "").trim()) {
        n += 1;
      }
    }
    return n;
  }

  function refresh() {
    const n = changedCount();
    const label = n + (n === 1 ? " unsaved change" : " unsaved changes");
    if (text.textContent !== label) text.textContent = label;   // (the observer below would loop on a rewrite)
    pill.classList.toggle("hidden", !n);
    discard.classList.toggle("hidden", !n);
    STICKY.forEach((c) => bar.classList.toggle(c, n > 0));
    return n;
  }

  form.addEventListener("input", refresh);
  form.addEventListener("change", refresh);
  new MutationObserver(refresh).observe(form, { childList: true, subtree: true });   // e.g. a list created here

  discard.addEventListener("click", () => {
    form.reset();
    // let the lead details re-check their highlights and search filter
    const lead = form.querySelector("input[data-original]");
    if (lead) lead.dispatchEvent(new Event("input", { bubbles: true }));
    const search = document.getElementById("leadSearch");
    if (search) search.dispatchEvent(new Event("input", { bubbles: true }));
    refresh();
  });

  form.addEventListener("submit", () => { submitting = true; });
  window.addEventListener("beforeunload", (e) => {
    if (submitting || !changedCount()) return;
    e.preventDefault();
    e.returnValue = "";
  });
  refresh();
})();


// Resizable columns: the handle sets --contact-right-w on the grid; the width is remembered per browser.
(function () {
  const grid = document.getElementById("contactSplit");
  const handle = document.getElementById("contactSplitHandle");
  if (!grid || !handle) return;
  const KEY = "contactRightPanelWidth";
  const MIN_RIGHT = 300, MIN_LEFT = 440, GAP = 24, STEP = 24;
  const wide = () => window.matchMedia("(min-width: 1536px)").matches;
  const current = () => parseFloat(getComputedStyle(grid).getPropertyValue("--contact-right-w")) || 360;
  const clamp = (w) => {
    const max = Math.max(MIN_RIGHT, grid.clientWidth - GAP - MIN_LEFT);
    return Math.round(Math.min(max, Math.max(MIN_RIGHT, w)));
  };
  function setWidth(w, save) {
    w = clamp(w);
    grid.style.setProperty("--contact-right-w", w + "px");
    handle.setAttribute("aria-valuenow", String(w));
    if (save) { try { localStorage.setItem(KEY, String(w)); } catch (_) {} }
  }
  function reset() {
    grid.style.removeProperty("--contact-right-w");
    try { localStorage.removeItem(KEY); } catch (_) {}
  }

  try {
    const saved = parseFloat(localStorage.getItem(KEY));
    if (saved && wide()) setWidth(saved, false);
  } catch (_) {}

  let dragging = false;
  handle.addEventListener("pointerdown", (e) => {
    if (!wide() || e.button !== 0) return;
    dragging = true;
    try { handle.setPointerCapture(e.pointerId); } catch (_) {}
    handle.setAttribute("data-dragging", "");
    document.body.style.userSelect = "none";
    document.body.style.cursor = "col-resize";
    e.preventDefault();
  });
  handle.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    setWidth(grid.getBoundingClientRect().right - e.clientX - GAP / 2, false);
  });
  const stop = () => {
    if (!dragging) return;
    dragging = false;
    handle.removeAttribute("data-dragging");
    document.body.style.userSelect = "";
    document.body.style.cursor = "";
    setWidth(current(), true);
  };
  handle.addEventListener("pointerup", stop);
  handle.addEventListener("pointercancel", stop);
  handle.addEventListener("dblclick", reset);
  handle.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") { setWidth(current() + STEP, true); e.preventDefault(); }
    else if (e.key === "ArrowRight") { setWidth(current() - STEP, true); e.preventDefault(); }
    else if (e.key === "Home" || e.key === "Escape") { reset(); e.preventDefault(); }
  });
  // keep a saved width valid when the window gets smaller
  window.addEventListener("resize", () => {
    if (grid.style.getPropertyValue("--contact-right-w")) setWidth(current(), false);
  });
})();

function openConsentModal() {
  document.getElementById('consentModal').classList.remove('hidden');
}
function closeConsentModal() {
  document.getElementById('consentModal').classList.add('hidden');
}
function openAuditHistoryModal() {
  document.getElementById('auditHistoryModal').classList.remove('hidden');
}
function closeAuditHistoryModal() {
  document.getElementById('auditHistoryModal').classList.add('hidden');
}
async function confirmDeleteContact() {
  const confirmed = await window.showAppConfirm({
    title: "Delete Lead",
    message: "Are you sure you want to permanently delete this lead? This action cannot be undone.",
    confirmText: "Delete Lead",
  });
  if (confirmed) {
    document.getElementById('deleteContactForm').submit();
  }
}

// =========================================================================
// Conversation History, Live WebSocket & Inline Reply Composer
// =========================================================================
(function() {
  let activeConvId = CONTACT_PAGE.conversationId;
  let messageCount = CONTACT_PAGE.messageCount;
  let oldestContactMsgId = CONTACT_PAGE.oldestMessageId;
  let hasOlderContactMessages = CONTACT_PAGE.hasOlderMessages;
  let isLoadingOlderContact = false;
  let olderContactTimer = null;
  let chatSocket = null;
  let reconnectTimer = null;

  const chatWindow = document.getElementById('contact-chat-window');
  const replyForm = document.getElementById('contact-reply-form');
  const replyInput = document.getElementById('contact-reply-body');
  const replyCounter = document.getElementById('contact-reply-counter');
  const replySubmit = document.getElementById('contact-reply-submit');
  const replyError = document.getElementById('contact-reply-error');
  const msgCountPill = document.getElementById('contact-msg-count-pill');

  function escHtml(str) {
    const d = document.createElement('div');
    d.textContent = str || '';
    return d.innerHTML;
  }

  function scrollToBottom() {
    if (chatWindow) {
      chatWindow.scrollTop = chatWindow.scrollHeight;
    }
  }

  function updateMessageCounter(delta) {
    messageCount = Math.max(0, messageCount + delta);
    if (msgCountPill) {
      msgCountPill.textContent = `${messageCount} message${messageCount === 1 ? '' : 's'}`;
    }
  }

  function setWsStatus(state) {
    const dot = document.getElementById('contact-ws-dot');
    const text = document.getElementById('contact-ws-text');
    const badge = document.getElementById('contact-ws-badge');
    if (!dot || !text || !badge) return;
    if (state === 'live') {
      badge.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200';
      dot.className = 'w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse';
      text.textContent = 'Live';
    } else if (state === 'connecting') {
      badge.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-amber-50 text-amber-700 border border-amber-200';
      dot.className = 'w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse';
      text.textContent = 'Connecting';
    } else {
      badge.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[10px] font-semibold bg-gray-50 text-gray-500 border border-gray-200';
      dot.className = 'w-1.5 h-1.5 rounded-full bg-gray-400';
      text.textContent = 'Offline';
    }
  }

  function renderDeliveryStatus(status, errorMessage) {
    if (status === 'delivered') return '<span class="text-emerald-600 font-semibold" title="Delivered to carrier">✓✓ Delivered</span>';
    if (status === 'sent') return '<span class="text-gray-500 font-medium" title="Sent to carrier">✓ Sent</span>';
    if (status === 'undelivered') return `<span class="text-rose-600 font-medium" title="${escHtml(errorMessage || 'Undelivered by carrier')}">✕ Undelivered</span>`;
    if (status === 'failed') return `<span class="text-rose-600 font-medium" title="${escHtml(errorMessage || 'Delivery failed')}">✕ Failed</span>`;
    if (status === 'queued' || status === 'sending') return `<span class="text-gray-400 font-medium" title="Waiting for carrier confirmation">⏳ ${status === 'sending' ? 'Sending' : 'Queued'}</span>`;
    return `<span>${escHtml(status || 'Sent')}</span>`;
  }

  function buildContactMessageNode(m) {
    const wrapper = document.createElement('div');
    wrapper.id = `contact-msg-${m.id}`;
    wrapper.setAttribute('data-msg-id', m.id);

    if (m.sender_type === 'system') {
      wrapper.className = 'w-full flex flex-col items-center my-1.5 select-none';
      wrapper.innerHTML = `<span class="px-3 py-1 rounded-full text-[11px] font-medium bg-gray-100 text-gray-600 border border-gray-200/80 shadow-2xs text-center max-w-md">ℹ️ ${escHtml(m.body)}</span>`;
    } else {
      const isOut = m.direction === 'outbound';
      wrapper.className = `flex flex-col ${isOut ? 'items-end' : 'items-start'}`;

      let bubbleClass = 'bg-white text-gray-900 border border-gray-200/90 rounded-bl-xs';
      if (isOut) {
        bubbleClass = (m.sender_type === 'ai')
          ? 'bg-gradient-to-r from-brand-600 to-indigo-600 text-white rounded-br-xs'
          : 'bg-brand-600 text-white rounded-br-xs';
      }

      let metaHtml = `<span>${escHtml(m.created_at || 'Just now')}</span>`;
      if (isOut) {
        metaHtml += `<span>·</span><span id="contact-msg-status-${m.id}">${renderDeliveryStatus(m.status, m.error_message)}</span>`;
        if (m.sender_type === 'ai') {
          metaHtml += `<span class="text-indigo-600 font-bold">· 🤖 AI Assistant</span>`;
        } else if (m.sender_type === 'campaign') {
          metaHtml += `<span class="text-purple-600 font-bold">· 📢 Campaign</span>`;
        } else if (m.sent_by) {
          metaHtml += `<span class="text-gray-400">· by ${escHtml(m.sent_by)}</span>`;
        }
      }

      wrapper.innerHTML = `
        <div class="max-w-md sm:max-w-lg rounded-2xl px-4 py-2.5 text-xs sm:text-sm shadow-2xs leading-relaxed ${bubbleClass}">
          <p class="whitespace-pre-wrap break-words">${escHtml(m.body)}</p>
        </div>
        <div class="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10px] text-gray-400 mt-1 px-1 *:whitespace-nowrap">${metaHtml}</div>
      `;
    }
    return wrapper;
  }

  function appendMessageBubble(m) {
    if (!chatWindow || !m || !m.id) return;
    if (document.getElementById(`contact-msg-${m.id}`)) return;
    if (typeof window.noteContactChatActivity === 'function') window.noteContactChatActivity(m);

    const emptyPlaceholder = document.getElementById('contact-empty-chat');
    if (emptyPlaceholder) emptyPlaceholder.remove();

    const typingEl = document.getElementById('contact-ai-typing-indicator');
    const wrapper = buildContactMessageNode(m);

    if (typingEl && typingEl.parentElement === chatWindow) {
      chatWindow.insertBefore(wrapper, typingEl);
    } else {
      chatWindow.appendChild(wrapper);
    }
    updateMessageCounter(1);

    scrollToBottom();
  }

  function prependOlderContactMessages(messages, hasMore, nextOldestId) {
    if (!chatWindow) return;
    const prevHeight = chatWindow.scrollHeight;
    const prevTop = chatWindow.scrollTop;
    const wasAtBottom = (chatWindow.scrollHeight - chatWindow.scrollTop - chatWindow.clientHeight) <= 32;

    const fragment = document.createDocumentFragment();
    for (const m of messages) {
      if (!m || !m.id || document.getElementById(`contact-msg-${m.id}`)) continue;
      fragment.appendChild(buildContactMessageNode(m));
    }

    hasOlderContactMessages = !!hasMore;
    if (nextOldestId) oldestContactMsgId = nextOldestId;

    const banner = document.getElementById('contact-older-messages-banner');
    if (banner && banner.parentElement === chatWindow) {
      chatWindow.insertBefore(fragment, banner.nextSibling);
      if (!hasOlderContactMessages) banner.remove();
    } else {
      chatWindow.prepend(fragment);
    }

    if (wasAtBottom) {
      chatWindow.scrollTop = chatWindow.scrollHeight;
    } else {
      chatWindow.scrollTop = prevTop + (chatWindow.scrollHeight - prevHeight);
    }
  }

  function scheduleOlderContactLoad(delayMs = 180) {
    clearTimeout(olderContactTimer);
    if (!activeConvId || !hasOlderContactMessages || !oldestContactMsgId) return;
    olderContactTimer = setTimeout(() => {
      if (activeConvId && hasOlderContactMessages && oldestContactMsgId && !isLoadingOlderContact) {
        loadOlderContactMessages(false);
      }
    }, delayMs);
  }

  window.loadOlderContactMessages = function(manual = false) {
    if (!activeConvId || !hasOlderContactMessages || !oldestContactMsgId || isLoadingOlderContact) return;
    isLoadingOlderContact = true;
    const labelEl = document.getElementById('contact-older-messages-label');
    if (labelEl && manual) labelEl.textContent = 'Loading older messages...';

    fetch(`/inbox/${activeConvId}/messages/?before_id=${oldestContactMsgId}&limit=60`, {
      headers: { 'X-Requested-With': 'XMLHttpRequest' }
    })
    .then(res => {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    })
    .then(data => {
      isLoadingOlderContact = false;
      const msgs = Array.isArray(data.messages) ? data.messages : [];
      prependOlderContactMessages(msgs, !!data.has_more, data.oldest_id || 0);
      if (hasOlderContactMessages && msgs.length > 0) {
        scheduleOlderContactLoad(120);
      }
    })
    .catch(err => {
      isLoadingOlderContact = false;
      console.debug('Older contact messages load paused:', err);
      if (labelEl) labelEl.textContent = 'Load older messages';
    });
  };

  // Snapshot the contact edit form so a live consent change never discards unsaved edits
  const editFormEl = document.getElementById('editContactForm');
  const serializeEditForm = () => editFormEl ? new URLSearchParams(new FormData(editFormEl)).toString() : '';
  const editFormInitial = serializeEditForm();

  function handleSendPermissionChange(data) {
    // STOP/START or an inbound text changed whether we may reply. The composer is server-rendered,
    // so reload to swap banner <-> composer, unless that would throw away unsaved contact edits.
    const composerShown = !!document.getElementById('contact-reply-form');
    if (composerShown === !!data.can_send) return;
    if (serializeEditForm() === editFormInitial) {
      window.location.reload();
      return;
    }
    const banner = document.getElementById('contact-send-blocked');
    if (banner && data.can_send) {
      banner.innerHTML = '';
      const msg = document.createElement('div');
      msg.innerHTML = '<strong class="font-bold block mb-0.5">This lead can receive messages again</strong>';
      const p = document.createElement('p');
      p.className = 'text-amber-800 leading-relaxed';
      p.textContent = 'Save your lead changes, then refresh to reply.';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'mt-1.5 px-2.5 py-1 text-[11px] font-semibold text-white bg-brand-600 hover:bg-brand-700 rounded-lg cursor-pointer';
      btn.textContent = 'Refresh now';
      btn.onclick = () => window.location.reload();
      msg.append(p, btn);
      banner.appendChild(msg);
    } else if (window.showAppToast) {
      window.showAppToast(data.block_reason || 'Sending to this lead is now blocked. Refresh to update.', 'error');
    }
  }

  function connectContactWebSocket(convId) {
    if (!convId) return;
    if (chatSocket && (chatSocket.readyState === WebSocket.OPEN || chatSocket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    setWsStatus('connecting');
    const wsScheme = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
    const wsUrl = `${wsScheme}${window.location.host}/ws/chat/${convId}/`;

    try {
      chatSocket = new WebSocket(wsUrl);
      chatSocket.onopen = function() {
        setWsStatus('live');
      };
      chatSocket.onmessage = function(e) {
        try {
          const data = JSON.parse(e.data);
          if (data.event === 'new_message' && data.message) {
            const typingEl = document.getElementById('contact-ai-typing-indicator');
            if (typingEl && data.message.sender_type === 'ai') {
              typingEl.classList.add('hidden');
            }
            appendMessageBubble(data.message);
          } else if (data.event === 'handoff' && data.message) {
            appendMessageBubble(data.message);
          } else if (data.event === 'send_permission') {
            handleSendPermissionChange(data);
          } else if (data.event === 'status_update' && data.message_id) {
            const statusEl = document.getElementById(`contact-msg-status-${data.message_id}`);
            if (statusEl) {
              statusEl.innerHTML = renderDeliveryStatus(data.status, data.error_message);
            }
          } else if (data.event === 'ai_typing') {
            const typingEl = document.getElementById('contact-ai-typing-indicator');
            const typingText = document.getElementById('contact-ai-typing-text');
            if (typingEl) {
              if (data.is_typing) {
                if (typingText) typingText.textContent = `${data.model_name || 'Gemma'} is drafting a reply...`;
                typingEl.classList.remove('hidden');
                scrollToBottom();
              } else {
                typingEl.classList.add('hidden');
              }
            }
          } else if (data.event === 'ai_draft' && data.draft) {
            const card = document.getElementById('contact-ai-draft-card');
            const textEl = document.getElementById('contact-ai-draft-text');
            if (card && textEl) {
              textEl.textContent = data.draft;
              card.classList.remove('hidden');
            }
          }
        } catch (err) {
          console.debug('Contact chat WS parse error:', err);
        }
      };
      chatSocket.onclose = function() {
        setWsStatus('offline');
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(() => connectContactWebSocket(activeConvId), 4000);
      };
      chatSocket.onerror = function() {
        if (chatSocket) chatSocket.close();
      };
    } catch (err) {
      setWsStatus('offline');
    }
  }

  // Character & segment counter
  function updateCharCounter() {
    if (!replyInput || !replyCounter) return;
    const len = replyInput.value.length;
    const segs = len === 0 ? 1 : (len <= 160 ? 1 : Math.ceil(len / 153));
    replyCounter.textContent = `${len} / ${segs === 1 ? 160 : segs * 153} characters · ${segs} segment${segs === 1 ? '' : 's'}`;
  }

  if (replyInput) {
    replyInput.addEventListener('input', updateCharCounter);
    replyInput.addEventListener('keydown', function(e) {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        if (this.value.trim()) {
          replyForm?.requestSubmit();
        }
      }
    });
  }

  if (replyForm) {
    replyForm.addEventListener('submit', async function(e) {
      e.preventDefault();
      const bodyVal = (replyInput?.value || '').trim();
      if (!bodyVal) return;

      if (replyError) replyError.classList.add('hidden');
      if (replySubmit) {
        replySubmit.disabled = true;
        replySubmit.querySelector('span').textContent = 'Sending...';
      }

      try {
        const formData = new FormData(replyForm);
        const resp = await fetch(replyForm.action, {
          method: 'POST',
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
          },
          body: formData,
        });
        const data = await resp.json();
        if (resp.ok && data.status === 'success') {
          replyInput.value = '';
          updateCharCounter();
          if (data.message) {
            appendMessageBubble(data.message);
          }
          if (data.system_message) {
            appendMessageBubble(data.system_message);
          }
          if (data.conversation_id && !activeConvId) {
            activeConvId = data.conversation_id;
            const convInput = document.getElementById('contact-reply-conv-id');
            if (convInput) convInput.value = activeConvId;
            connectContactWebSocket(activeConvId);
          }
        } else {
          if (replyError) {
            replyError.textContent = data.message || 'Failed to send SMS.';
            replyError.classList.remove('hidden');
          }
        }
      } catch (err) {
        if (replyError) {
          replyError.textContent = 'Network error: ' + err.message;
          replyError.classList.remove('hidden');
        }
      } finally {
        if (replySubmit) {
          replySubmit.disabled = false;
          replySubmit.querySelector('span').textContent = 'Send SMS';
        }
      }
    });
  }

  // Shared CSRF + AJAX POST helpers
  const pillTimers = {};
  async function postFormAction(url, params) {
    const csrf = document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
    const resp = await fetch(url, {
      method: 'POST',
      headers: {
        'X-CSRFToken': csrf,
        'X-Requested-With': 'XMLHttpRequest',
        'Content-Type': 'application/x-www-form-urlencoded',
      },
      body: new URLSearchParams(params),
    });
    let data = {};
    try {
      data = await resp.json();
    } catch (e) {}
    return { resp, data };
  }

  function flashSavedPill(id) {
    const pill = document.getElementById(id);
    if (!pill) return;
    pill.classList.remove('hidden');
    if (pillTimers[id]) clearTimeout(pillTimers[id]);
    pillTimers[id] = setTimeout(function() {
      pill.classList.add('hidden');
    }, 2000);
  }

  // AI Draft Actions
  window.discardContactAiDraft = async function() {
    if (!activeConvId) return;
    await postFormAction(`/inbox/${activeConvId}/draft-action/`, { action: 'discard' });
    document.getElementById('contact-ai-draft-card')?.classList.add('hidden');
  };

  window.applyContactAiDraft = function() {
    const txt = document.getElementById('contact-ai-draft-text')?.textContent || '';
    if (replyInput && txt) {
      replyInput.value = txt;
      updateCharCounter();
      replyInput.focus();
    }
    document.getElementById('contact-ai-draft-card')?.classList.add('hidden');
  };

  window.sendContactAiDraft = async function() {
    if (!activeConvId) return;
    const { resp, data } = await postFormAction(`/inbox/${activeConvId}/draft-action/`, { action: 'send' });
    if (resp.ok && data.status === 'success') {
      document.getElementById('contact-ai-draft-card')?.classList.add('hidden');
      if (data.message) {
        appendMessageBubble(data.message);
      } else if (data.message_id) {
        appendMessageBubble({
          id: data.message_id,
          body: data.body,
          direction: 'outbound',
          sender_type: 'human',
          created_at: data.sent_at || 'Just now',
          status: 'sent',
        });
      }
    } else if (replyError) {
      replyError.textContent = data.message || 'Failed to send AI draft.';
      replyError.classList.remove('hidden');
    }
  };

  // On-Demand Gemma AI Summary
  window.generateContactAiSummary = async function() {
    const btn = document.getElementById('btn-generate-ai-summary');
    const btnText = document.getElementById('ai-summary-btn-text');
    const box = document.getElementById('contact-ai-summary-box');
    const textEl = document.getElementById('contact-ai-summary-text');
    const headerEl = document.getElementById('ai-summary-header');
    const csrf = document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';

    if (btn) btn.disabled = true;
    if (btnText) btnText.textContent = 'Summarizing...';

    try {
      const params = new URLSearchParams();
      if (activeConvId) params.append('conversation_id', activeConvId);

      const resp = await fetch(CONTACT_PAGE.urls.summarize, {
        method: 'POST',
        headers: {
          'X-CSRFToken': csrf,
          'X-Requested-With': 'XMLHttpRequest',
          'Content-Type': 'application/x-www-form-urlencoded',
        },
        body: params,
      });
      const data = await resp.json();
      if (resp.ok && data.status === 'success') {
        if (headerEl) {
          headerEl.textContent = data.source === 'ai' ? 'Gemma AI Summary' : 'Conversation Briefing';
        }
        if (textEl) textEl.textContent = data.summary;
        if (box) box.classList.remove('hidden');
      }
    } catch (err) {
      console.debug('AI summary error:', err);
    } finally {
      if (btn) btn.disabled = false;
      if (btnText) btnText.textContent = 'AI Summary';
    }
  };

  // Inline Lead Stage, Assignee & Conversation Status Controls
  window.syncStageDropdowns = function(val) {
    const targetVal = val || '';
    ['contact-stage-select', 'custom-field-stage-select'].forEach(function(id) {
      const el = document.getElementById(id);
      if (!el) return;
      const hasOpt = Array.from(el.options).some(function(opt) { return opt.value === targetVal; });
      if (!hasOpt && targetVal) {
        const opt = document.createElement('option');
        opt.value = targetVal;
        opt.textContent = targetVal;
        el.appendChild(opt);
      }
      el.value = targetVal;
    });
  };

  window.updateContactLeadStage = async function(newStage) {
    window.syncStageDropdowns(newStage);
    const { resp, data } = await postFormAction(CONTACT_PAGE.urls.updateStage, {
      stage: newStage || '',
    });
    if (resp.ok && data.status === 'success') {
      if (data.stage !== undefined) {
        window.syncStageDropdowns(data.stage);
      }
      flashSavedPill('contact-stage-saved-pill');
    }
  };

  window.updateContactAssignedRep = async function(userId) {
    // No conversation yet (never texted): the contact endpoint starts one on the main number, then assigns it
    const url = activeConvId ? `/inbox/${activeConvId}/assign/` : CONTACT_PAGE.urls.assignRep;
    const { resp, data } = await postFormAction(url, {
      assigned_to_id: userId || '',
    });
    if (!(resp.ok && data && data.status === 'success')) {
      const msg = (data && data.message) || "Couldn't change the rep. Please try again.";
      if (typeof window.showAppToast === 'function') window.showAppToast(msg, 'error'); else alert(msg);
      return;
    }
    if (resp.ok && data.status === 'success') {
      const badge = document.getElementById('contact-assigned-badge');
      const badgeName = document.getElementById('contact-assigned-badge-name');
      const assignedName = (userId && data.assigned_to && data.assigned_to !== 'Unassigned') ? data.assigned_to : '';
      if (badgeName) badgeName.textContent = assignedName;
      if (badge) badge.classList.toggle('hidden', !assignedName);
      flashSavedPill('contact-assign-saved-pill');
    }
  };

  window.updateContactConvStatus = async function(newStatus) {
    if (!activeConvId || !newStatus) return;
    const { resp, data } = await postFormAction(`/inbox/${activeConvId}/status/`, {
      status: newStatus,
    });
    if (resp.ok && data.status === 'success') {
      const sel = document.getElementById('contact-conv-status-select');
      if (sel && data.new_status) {
        sel.value = data.new_status;
      }
    }
  };

  let contactChatBooted = false;
  function bootContactChat() {
    if (contactChatBooted) return;
    contactChatBooted = true;
    scrollToBottom();
    if (chatWindow) {
      chatWindow.addEventListener('scroll', function() {
        if (this.scrollTop <= 120 && hasOlderContactMessages && !isLoadingOlderContact) {
          clearTimeout(olderContactTimer);
          window.loadOlderContactMessages(true);
        }
      }, { passive: true });
    }
    if (activeConvId) {
      connectContactWebSocket(activeConvId);
      if (hasOlderContactMessages && oldestContactMsgId > 0) {
        scheduleOlderContactLoad(180);
      }
    }
  }

  // The chat (live connection, older messages) starts right away when it's on screen next to the lead
  // (1536px and wider). On smaller screens it lives in the slide-in panel and starts when that opens.
  window.bootContactChat = bootContactChat;
  const sideBySide = window.matchMedia('(min-width: 1536px)');
  if (sideBySide.matches) bootContactChat();
  else sideBySide.addEventListener('change', (e) => { if (e.matches) bootContactChat(); });
})();

// Conversation panel (below 1536px): slides in from the right; Esc, the X or the dark backdrop close it.
(function () {
  const drawer = document.getElementById('contact-chat-drawer');
  const backdrop = document.getElementById('contact-chat-backdrop');
  const openBtn = document.getElementById('contact-chat-open');
  const dot = document.getElementById('contact-chat-new-dot');
  const count = document.getElementById('contact-chat-open-count');
  if (!drawer) return;
  const sideBySide = () => window.matchMedia('(min-width: 1536px)').matches;
  const scroller = drawer.closest('.overflow-y-auto');
  const isOpen = () => !drawer.classList.contains('invisible') && !drawer.classList.contains('translate-x-full');
  let hideTimer = null;

  window.toggleContactChat = function (open) {
    const show = typeof open === 'boolean' ? open : !isOpen();
    clearTimeout(hideTimer);
    if (show) {
      drawer.classList.remove('invisible');                                         // show it, then slide it in
      void drawer.offsetWidth;                                                      // (start the slide from off-screen)
      drawer.classList.remove('translate-x-full');
    } else {
      drawer.classList.add('translate-x-full');                                     // slide out, then hide it
      hideTimer = setTimeout(() => { if (!isOpen()) drawer.classList.add('invisible'); }, 220);
    }
    if (backdrop) backdrop.classList.toggle('hidden', !show);
    if (openBtn) openBtn.setAttribute('aria-expanded', show ? 'true' : 'false');
    if (scroller) scroller.style.overflowY = show && !sideBySide() ? 'hidden' : '';   // the page behind stays put
    if (show) {
      if (window.bootContactChat) window.bootContactChat();                       // first open: start the chat
      if (dot) dot.classList.add('hidden');
      const win = document.getElementById('contact-chat-window');
      if (win) win.scrollTop = win.scrollHeight;
      const box = drawer.querySelector('#contact-reply-form textarea');
      if (box && !sideBySide()) setTimeout(() => box.focus({ preventScroll: true }), 220);
    }
  };

  // a message arriving while the panel is closed puts a dot on the button
  window.noteContactChatActivity = function (m) {
    if (count && m && !String(m.id).startsWith('temp')) count.textContent = String((parseInt(count.textContent, 10) || 0) + 1);
    if (dot && !sideBySide() && !isOpen() && m && m.direction === 'inbound') dot.classList.remove('hidden');
  };

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen() && !sideBySide()) window.toggleContactChat(false);
  });
  // growing the window to two columns: drop the overlay state
  window.matchMedia('(min-width: 1536px)').addEventListener('change', (e) => { if (e.matches && isOpen()) window.toggleContactChat(false); });
  if (location.hash === '#conversation') window.toggleContactChat(true);
})();
