(() => {
  "use strict";
  if (window.__ONECHAT_RUNTIME__ === chrome.runtime) return;
  window.__ONECHAT_RUNTIME__ = chrome.runtime;
  const MAX_REPLY_CHARS = 256000;
  const MAX_FRAME_BYTES = 890000;
  const ALERT_SELECTORS = '[role="alert"], [role="dialog"], [role="status"], [data-testid*="toast"], [data-testid*="banner"], [data-testid*="error"], [data-testid*="limit"]';
  const AUTH_CONTAINER_SELECTORS = '[role="dialog"], [role="alert"], form, [data-testid*="modal"], [class*="modal"]';
  const STALE_RE = /conversation not found|thread not found|chat not found|unable to load conversation|error 404|404 not found|page not found/i;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const visible = (el) => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects?.().length);
  const queryFirst = (selectors, root = document) => {
    for (const selector of selectors || []) {
      try {
        const matches = root.querySelectorAll ? [...root.querySelectorAll(selector)] : [];
        for (const match of matches) {
          if (visible(match)) return match;
        }
        if (matches.length === 0 && root.querySelector) {
          const single = root.querySelector(selector);
          if (visible(single)) return single;
        }
      } catch (_) {}
    }
    return null;
  };
  const queryAll = (selectors, root = document) => {
    const found = [];
    for (const selector of selectors || []) {
      try { found.push(...root.querySelectorAll(selector)); } catch (_) {}
    }
    return [...new Set(found)].filter(visible);
  };
  const queryAllInOrder = (selectors, root = document) => {
    const items = queryAll(selectors, root);
    if (items.length > 1) {
      items.sort((a, b) => {
        if (a === b || !a.compareDocumentPosition) return 0;
        const pos = a.compareDocumentPosition(b);
        if (pos & 4) return -1;
        if (pos & 2) return 1;
        return 0;
      });
    }
    return items.filter((el) => !items.some((other) => other !== el && other.contains?.(el)));
  };
  const collectUiElements = (containerSelectors, excludeSelectors = []) => {
    const excluded = new Set(queryAll(excludeSelectors));
    const kept = [];
    for (const el of queryAll([containerSelectors])) {
      if ([...excluded].some((node) => node === el || node.contains?.(el) || el.contains?.(node))) continue;
      kept.push(el);
    }
    return kept;
  };
  const collectUiText = (containerSelectors, excludeSelectors = []) =>
    collectUiElements(containerSelectors, excludeSelectors)
      .map((el) => el.innerText || "")
      .filter(Boolean)
      .join("\n");
  const isUserMessage = (el) => {
    if (!el) return false;
    if (el.closest?.('[data-message-author-role="user"], [data-user-message-bubble], [data-testid*="user-message"]')) return true;
    const role = (el.getAttribute?.("data-message-author-role") || "").toLowerCase();
    const tid = (el.getAttribute?.("data-testid") || "").toLowerCase();
    return role === "user" || tid.includes("user-message") || tid === "user" || el.hasAttribute?.("data-user-message-bubble");
  };
  const hasUiControlOutside = (selectors, excludeSelectors = []) => {
    if (!selectors || !selectors.length) return false;
    const excluded = new Set(queryAll(excludeSelectors));
    for (const el of queryAll(selectors)) {
      if (isUserMessage(el)) continue;
      if (el.closest?.('[data-message-author-role="assistant"]')) continue;
      if ([...excluded].some((node) => node === el || node.contains?.(el))) continue;
      return true;
    }
    return false;
  };
  const detectAuthOrChallenge = (
    extraLoginSelectors = [],
    textPatterns = [],
    composerSelectors = [],
    excludeSelectors = []
  ) => {
    const hasComposer = !!queryFirst(composerSelectors);
    const hasTranscript = queryAll(excludeSelectors).length > 0;
    const bodyText = (document.body?.innerText || "").toLowerCase();
    const challengeEl = queryFirst(['iframe[src*="challenges.cloudflare.com"]', '#cf-turnstile']);
    if (!hasComposer && (challengeEl || (!hasTranscript && /verify(?:ing)? you are human|checking your browser|performing security verification/.test(bodyText)))) {
      return "cloudflare_challenge";
    }
    const exclusions = [
      ...(composerSelectors || []),
      ...(excludeSelectors || []),
      '[data-message-author-role="user"]',
      '[data-user-message-bubble]',
      '[data-testid*="user-message"]',
    ];
    if (hasUiControlOutside(extraLoginSelectors, exclusions)) return "login_required";
    const containerText = collectUiText(AUTH_CONTAINER_SELECTORS, exclusions).toLowerCase();
    const explicitWallRe =
      /log in or sign up|sign in to continue|login required|(?:log in|sign in) to (?:grok|deepseek|chatgpt|perplexity|your account)/;
    if (explicitWallRe.test(containerText)) return "login_required";
    if ((textPatterns || []).some((pattern) => pattern.test(containerText))) return "login_required";
    if (!hasComposer && !hasTranscript && explicitWallRe.test(bodyText)) return "login_required";
    return null;
  };
  const detectQuotaBanner = (patterns, assistantSelectors = [], composerSelectors = []) => {
    const containers = collectUiElements(
      ALERT_SELECTORS,
      [...(assistantSelectors || []), ...(composerSelectors || [])]
    );
    for (const el of containers) {
      const normalized = (el.innerText || "").replace(/\s+/g, " ").trim();
      if (!normalized) continue;
      for (const pattern of patterns || []) {
        const re = pattern instanceof RegExp ? pattern : new RegExp(pattern, "i");
        if (re.test(normalized)) return normalized.slice(0, 240);
      }
    }
    return null;
  };
  const detectStaleBanner = (assistantSelectors = [], composerSelectors = []) => {
    const text = collectUiText(ALERT_SELECTORS, [...(assistantSelectors || []), ...(composerSelectors || [])]);
    return !!(text && STALE_RE.test(text));
  };
  const isButtonEnabled = (btn) => !!btn && !btn.disabled && btn.getAttribute?.("aria-disabled") !== "true";
  const sleepAbortable = (ms, signal) => new Promise((resolve) => {
    if (signal?.aborted) return resolve();
    const onAbort = () => { clearTimeout(t); resolve(); };
    const t = setTimeout(() => { signal?.removeEventListener?.("abort", onAbort); resolve(); }, ms);
    signal?.addEventListener?.("abort", onAbort, { once: true });
  });
  const waitForEnabledSendButton = async (selectors, timeoutMs = 1500, signal = null) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() <= deadline) {
      if (signal?.aborted) return null;
      const btn = queryFirst(selectors);
      if (isButtonEnabled(btn)) return btn;
      await sleepAbortable(50, signal);
    }
    if (signal?.aborted) return null;
    const last = queryFirst(selectors);
    return isButtonEnabled(last) ? last : null;
  };
  const setComposerText = (el, text) => {
    el.focus();
    if (el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement) {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value").set.call(el, text);
      el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
    } else {
      el.textContent = "";
      const range = document.createRange(); range.selectNodeContents(el); range.collapse(false);
      const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
      const inserted = document.execCommand("insertText", false, text);
      if (!inserted) {
        el.textContent = text;
        el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      }
    }
  };
  const htmlToMarkdown = (root) => {
    const walk = (node) => {
      if (node.nodeType === Node.TEXT_NODE) return node.nodeValue.replace(/\s+/g, " ");
      if (node.nodeType !== Node.ELEMENT_NODE) return "";
      const tag = node.tagName.toLowerCase();
      if (["script", "style", "button", "svg"].includes(tag)) return "";
      if (tag === "br") return "\n";
      if (tag === "tr") {
        const cells = [...(node.childNodes || [])]
          .filter((c) => c.nodeType === Node.ELEMENT_NODE && ["td", "th"].includes(c.tagName.toLowerCase()))
          .map((c) => walk(c).replace(/\s*\n\s*/g, " ").trim());
        return cells.length ? `| ${cells.join(" | ")} |\n` : "";
      }
      let inner = [...(node.childNodes || [])].map(walk).join("").trim();
      if (!inner) return "";
      if (tag === "table") return `\n\n${inner}\n\n`;
      if (tag === "thead" || tag === "tbody" || tag === "tfoot") return `${inner}\n`;
      if (tag === "td" || tag === "th") return inner;
      if (/^h[1-6]$/.test(tag)) return `${"#".repeat(Number(tag[1]))} ${inner}\n\n`;
      if (tag === "pre") return `\n\n\`\`\`\n${node.innerText}\n\`\`\`\n\n`;
      if (tag === "li") return `- ${inner}\n`;
      if (tag === "blockquote") return `> ${inner}\n\n`;
      if (tag === "a") {
        const href = node.href || "";
        return /^https?:/i.test(href) ? `[${inner}](${href})` : inner;
      }
      if (["p", "div", "section"].includes(tag)) return `${inner}\n\n`;
      if (tag === "strong" || tag === "b") return `**${inner}**`;
      if (tag === "em" || tag === "i") return `*${inner}*`;
      if (tag === "code") return `\`${inner}\``;
      return inner;
    };
    return walk(root).replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  };
  const truncateFrameText = (buildFrame, rawText, maxBytes = MAX_FRAME_BYTES, maxChars = MAX_REPLY_CHARS) => {
    const encoder = new TextEncoder();
    const fits = (text) => encoder.encode(JSON.stringify(buildFrame(text))).length <= maxBytes;
    if (!fits("")) return { text: "", truncated: true, oversized: true };
    const chars = Array.from(rawText || "");
    const capped = chars.length > maxChars ? chars.slice(0, maxChars) : chars;
    const candidate = capped.join("");
    if (chars.length <= maxChars && fits(candidate)) return { text: rawText || "", truncated: false, oversized: false };
    if (fits(candidate)) return { text: candidate, truncated: true, oversized: false };
    let lo = 0, hi = capped.length;
    while (lo < hi) { const mid = Math.ceil((lo + hi) / 2); if (fits(capped.slice(0, mid).join(""))) lo = mid; else hi = mid - 1; }
    return { text: capped.slice(0, lo).join(""), truncated: true, oversized: false };
  };
  const messageIdentity = (el) =>
    el?.getAttribute?.("data-message-id") ||
    el?.getAttribute?.("data-chatgpt-selection-message-id") ||
    el?.getAttribute?.("data-dil-message-id") ||
    el?.getAttribute?.("data-id") ||
    el?.id ||
    "";
  const waitForTurnCompletion = ({
    adapter, beforeCount, beforeNodes = null, beforeIds = null, beforeSignatures = null,
    submittedPrompt = "", timeoutMs, signal, onProgress, requestedConvId
  }) => new Promise((resolve, reject) => {
    const started = Date.now();
    const normPrompt = (submittedPrompt || "").trim();
    let previous = "", stable = 0, lastProgressTick = 0, sawStop = false;
    let timer = null, settled = false;
    const cleanup = () => {
      if (timer !== null) { clearTimeout(timer); timer = null; }
      signal?.removeEventListener?.("abort", onAbort);
    };
    const doneResolve = (val) => { if (settled) return; settled = true; cleanup(); resolve(val); };
    const doneReject = (err) => { if (settled) return; settled = true; cleanup(); reject(err); };
    const onAbort = () => doneReject(new Error("cancelled"));
    if (signal?.aborted) return onAbort();
    signal?.addEventListener?.("abort", onAbort, { once: true });
    const poll = () => {
      timer = null;
      if (settled) return;
      if (signal?.aborted) return onAbort();
      try {
        const auth = detectAuthOrChallenge(
          adapter.authSelectors, adapter.authPatterns, adapter.composerSelectors, adapter.assistantMessageSelectors
        );
        if (auth) return doneResolve({ status: "auth_required", error: auth });
        const quota = detectQuotaBanner(adapter.quotaPatterns, adapter.assistantMessageSelectors, adapter.composerSelectors);
        if (quota) return doneResolve({ status: "quota_exceeded", error: quota });
        if (requestedConvId && detectStaleBanner(adapter.assistantMessageSelectors, adapter.composerSelectors)) {
          return doneResolve({ status: "stale_conversation", error: "Conversation not found" });
        }
        const messages = queryAllInOrder(adapter.assistantMessageSelectors)
          .filter((el) => !isUserMessage(el));
        const stop = queryFirst(adapter.stopButtonSelectors);
        if (stop) sawStop = true;
        let candidate = null;
        if (messages.length > beforeCount) {
          const tail = messages[messages.length - 1];
          if (!beforeNodes || !beforeNodes.has(tail)) candidate = tail;
        } else if (messages.length > 0 && beforeNodes) {
          const tail = messages[messages.length - 1];
          if (!beforeNodes.has(tail)) {
            const tailId = messageIdentity(tail);
            if (!tailId || !beforeIds?.has(tailId)) candidate = tail;
          }
        }
        let answer = "";
        if (candidate) {
          const extracted = adapter.extractResponse(candidate) || "";
          const trimmed = extracted.trim();
          const isOldRerender = messages.length <= beforeCount && beforeSignatures?.has(trimmed);
          if (trimmed && !isOldRerender) {
            answer = extracted;
          }
        }
        const requiredStable = sawStop ? 2 : 3;
        if (!stop && answer && answer === previous) stable++; else stable = 0;
        if (!stop && stable >= requiredStable) return doneResolve({ status: "ok", text: answer });
        const elapsed = Date.now() - started;
        if (elapsed >= timeoutMs) {
          const stopBtn = queryFirst(adapter.stopButtonSelectors);
          if (stopBtn) try { stopBtn.click(); } catch (_) {}
          return doneResolve({ status: "timeout", error: "Web app timed out" });
        }
        const tick = Math.floor(elapsed / 12000);
        if (tick > lastProgressTick) { lastProgressTick = tick; onProgress?.("Working"); }
        previous = answer;
        timer = setTimeout(poll, 1000);
      } catch (err) {
        doneReject(err);
      }
    };
    poll();
  });
  const isButtonActive = (button) => !!button && (
    button.getAttribute?.("aria-pressed") === "true" ||
    button.getAttribute?.("aria-checked") === "true" ||
    button.getAttribute?.("data-state") === "active"
  );
  const setToggleState = async (button, desired, timeoutMs = 200) => {
    if (!button || !isButtonEnabled(button)) return false;
    if (isButtonActive(button) === desired) return true;
    button.click();
    const deadline = Date.now() + timeoutMs;
    while (Date.now() <= deadline) {
      if (isButtonActive(button) === desired) return true;
      await sleep(25);
    }
    return isButtonActive(button) === desired;
  };
  const clipStr = (val, maxLen) => (val == null ? null : String(val).slice(0, maxLen));
  window.OneChatWebCommon = { queryFirst, queryAll, queryAllInOrder, detectAuthOrChallenge,
    detectQuotaBanner, detectStaleBanner, isButtonEnabled, setComposerText,
    waitForEnabledSendButton, htmlToMarkdown, truncateFrameText, waitForTurnCompletion,
    isButtonActive, setToggleState };

  chrome.runtime.onConnect.addListener((port) => {
    if (port.name !== "onechat") return;
    let activeController = null;
    let activeAdapter = null;
    let turnDone = false;
    const abortActive = () => {
      if (turnDone || !activeController) return;
      const stopBtn = activeAdapter && queryFirst(activeAdapter.stopButtonSelectors);
      if (stopBtn) try { stopBtn.click(); } catch (_) {}
      activeController.abort();
    };
    port.onDisconnect?.addListener?.(abortActive);
    port.onMessage.addListener(async (message) => {
      if (message.type === "cancel") {
        abortActive();
        return;
      }
      if (message.type !== "run_turn") return;
      const adapter = window.OneChatSiteAdapters?.[message.site];
      const send = (frame) => { try { port.postMessage(frame); } catch (_) {} };
      if (!adapter) return send({ type: "turn_result", status: "site_unavailable", error: "Site adapter unavailable" });
      try {
        if (typeof location !== "undefined" && location.origin &&
            new URL(adapter.startUrl).origin !== location.origin) {
          return send({ type: "turn_result", status: "site_unavailable", error: "Document origin mismatch" });
        }
      } catch (_) {}
      activeAdapter = adapter;
      activeController = new AbortController();
      turnDone = false;
      try {
        const auth = detectAuthOrChallenge(
          adapter.authSelectors, adapter.authPatterns, adapter.composerSelectors, adapter.assistantMessageSelectors
        );
        if (auth) return send({ type: "turn_result", status: "auth_required", error: clipStr(auth, 2000) });
        const verifyLocation = () => {
          if (typeof location === "undefined") return null;
          if (location.origin && new URL(adapter.startUrl).origin !== location.origin) {
            return { status: "site_unavailable", error: "Document origin mismatch" };
          }
          const curId = adapter.extractConversationId(location.href);
          if (message.conversation_id) {
            if (curId !== message.conversation_id) {
              return { status: "stale_conversation", error: "Conversation not found" };
            }
          } else if (curId !== null) {
            return { status: "site_unavailable", error: "Fresh request landed inside an existing conversation" };
          }
          return null;
        };
        const locErr1 = verifyLocation();
        if (locErr1) return send({ type: "turn_result", ...locErr1 });
        if (message.conversation_id && detectStaleBanner(adapter.assistantMessageSelectors, adapter.composerSelectors)) {
          return send({ type: "turn_result", status: "stale_conversation", error: "Conversation not found" });
        }
        const modeResult = await adapter.selectMode(message.mode);
        if (modeResult?.quotaError) return send({ type: "turn_result", status: "quota_exceeded", error: clipStr(modeResult.quotaError, 2000) });
        if (modeResult?.modeError) return send({ type: "turn_result", status: "site_unavailable", error: clipStr(modeResult.modeError, 2000) });
        await sleepAbortable(50, activeController.signal);
        if (activeController.signal.aborted) {
          return send({ type: "turn_result", status: "cancelled", error: "Turn cancelled" });
        }
        const locErr2 = verifyLocation();
        if (locErr2) return send({ type: "turn_result", ...locErr2 });
        const beforeList = queryAllInOrder(adapter.assistantMessageSelectors)
          .filter((el) => !el.closest?.('[data-message-author-role="user"]'));
        const beforeNodes = new Set(beforeList);
        const beforeIds = new Set(beforeList.map(messageIdentity).filter(Boolean));
        const beforeSignatures = new Set(
          beforeList.map((el) => { try { return (adapter.extractResponse(el) || "").trim(); } catch (_) { return ""; } }).filter(Boolean)
        );
        const composer = queryFirst(adapter.composerSelectors);
        if (!composer) return send({ type: "turn_result", status: "site_unavailable", error: "Composer not found" });
        if (activeController.signal.aborted) {
          return send({ type: "turn_result", status: "cancelled", error: "Turn cancelled" });
        }
        setComposerText(composer, message.prompt);
        const button = await waitForEnabledSendButton(adapter.sendButtonSelectors, 1500, activeController.signal);
        if (activeController.signal.aborted) {
          return send({ type: "turn_result", status: "cancelled", error: "Turn cancelled" });
        }
        const locErr3 = verifyLocation();
        if (locErr3) return send({ type: "turn_result", ...locErr3 });
        if (button) button.click(); else composer.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
        const answer = await waitForTurnCompletion({ adapter, beforeCount: beforeList.length,
          beforeNodes, beforeIds, beforeSignatures, submittedPrompt: message.prompt,
          timeoutMs: message.timeout_s * 1000, signal: activeController.signal,
          requestedConvId: message.conversation_id,
          onProgress: (text) => send({ type: "progress", stage: "working", message: clipStr(text, 512) || "Working" }) });
        if (answer.status === "timeout") {
          const stopBtn = queryFirst(adapter.stopButtonSelectors);
          if (stopBtn) try { stopBtn.click(); } catch (_) {}
        }
        turnDone = true;
        const current = clipStr(adapter.extractConversationId(location.href), 256);
        const frame = {
          ...answer,
          type: "turn_result",
          conversation_id: current,
          observed_model: clipStr(adapter.extractObservedModel?.() || null, 256),
          error: clipStr(answer.error ?? null, 2000),
          retry_after_s: null,
          truncated: false
        };
        const bounded = truncateFrameText((text) => ({ ...frame, id: message.id, text }), frame.text || "");
        if (bounded.oversized) {
          send({
            type: "turn_result",
            status: "error",
            text: "",
            conversation_id: null,
            observed_model: null,
            retry_after_s: null,
            error: "Response metadata exceeded bridge frame limit",
            truncated: true
          });
        } else {
          send({ ...frame, text: bounded.text, truncated: bounded.truncated });
        }
      } catch (error) {
        turnDone = true;
        send({ type: "turn_result", status: activeController.signal.aborted ? "cancelled" : "error",
          error: clipStr(error?.message || error, 2000) });
      } finally { turnDone = true; activeController = null; activeAdapter = null; }
    });
  });
})();
