"use strict";
const HOST = "com.onechat.web_bridge";
const SITES = {
  grok_web: { url: "https://grok.com/", adapter: "grok.js" },
  chatgpt_web: { url: "https://chatgpt.com/", adapter: "chatgpt.js" },
  perplexity_web: { url: "https://www.perplexity.ai/", adapter: "perplexity.js" },
  deepseek_web: { url: "https://chat.deepseek.com/", adapter: "deepseek.js" }
};
const buildConversationUrl = (site, convId) => {
  if (!convId) return SITES[site]?.url || null;
  const map = {
    grok_web: `https://grok.com/${convId}`,
    chatgpt_web: `https://chatgpt.com/c/${convId}`,
    perplexity_web: `https://www.perplexity.ai/search/${convId}`,
    deepseek_web: `https://chat.deepseek.com/a/chat/s/${convId}`
  };
  return map[site] || null;
};
const normalizeUrlKey = (raw) => {
  try {
    const parsed = new URL(raw);
    return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "") || "/"}`;
  } catch (_) {
    return "";
  }
};
const AUTH_PATH_RE = /\/(?:login|auth|sign[_-]?in|sso|challenge)(?:\/|$)/i;
const CONV_PATH_RE = /\/(?:c|chat|search|a\/chat\/s)\//;
const sameOrigin = (urlA, urlB) => {
  try { return new URL(urlA).origin === new URL(urlB).origin; } catch (_) { return false; }
};
const isAuthRedirect = (site, loadedUrl) => {
  try {
    const config = SITES[site];
    if (!config || !loadedUrl) return false;
    const loaded = new URL(loadedUrl);
    if (loaded.protocol !== "https:" && loaded.protocol !== "http:") return false;
    return !sameOrigin(loadedUrl, config.url) || AUTH_PATH_RE.test(loaded.pathname);
  } catch (_) {
    return false;
  }
};
let nativePort = null, reconnectTimer = null, retry = 0, managedTabs = {}, authTabId = null;
let tabsInitPromise = null, saveChain = Promise.resolve();
const busySites = new Set(), activeRequests = new Map();
const ensureTabsLoaded = () => {
  if (!tabsInitPromise) {
    tabsInitPromise = chrome.storage.session.get(["managedTabs", "authTabId"])
      .then((data) => {
        managedTabs = { ...(data?.managedTabs || {}), ...managedTabs };
        if (authTabId == null && data?.authTabId != null) authTabId = data.authTabId;
      })
      .catch(() => {});
  }
  return tabsInitPromise;
};
const saveTabs = () => {
  const snapshot = { managedTabs: { ...managedTabs }, authTabId };
  saveChain = saveChain.then(() => chrome.storage.session.set(snapshot)).catch(() => {});
  return saveChain;
};
const nativeSend = (frame) => { try { nativePort?.postMessage(frame); } catch (_) {} };
const setAuthBadge = (tabId) => {
  authTabId = tabId;
  saveTabs();
  try {
    chrome.action.setBadgeBackgroundColor({ color: "#D93025" });
    chrome.action.setBadgeText({ text: "AUTH" });
  } catch (_) {}
};
const clearAuthBadge = () => {
  authTabId = null;
  saveTabs();
  try { chrome.action.setBadgeText({ text: "" }); } catch (_) {}
};
const scheduleReconnect = () => {
  if (reconnectTimer || nativePort) return;
  const waits = [2000, 5000, 15000];
  reconnectTimer = setTimeout(() => { reconnectTimer = null; connectNative(); }, waits[Math.min(retry++, 2)]);
};
const connectNative = () => {
  if (nativePort) return;
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  try {
    const port = chrome.runtime.connectNative(HOST);
    nativePort = port;
    port.onMessage.addListener((message) => {
      if (nativePort !== port) return;
      retry = 0;
      return handleNative(message);
    });
    port.onDisconnect.addListener(() => {
      if (nativePort !== port) return;
      nativePort = null;
      for (const [reqId, active] of activeRequests) {
        active.cancelled = true;
        active.abortNav?.();
        if (active.port) {
          try { active.port.postMessage({ type: "cancel" }); } catch (_) {}
          try { active.port.disconnect(); } catch (_) {}
        }
        active.finish?.({ id: reqId, type: "turn_result", status: "cancelled", error: "Native host disconnected" });
      }
      scheduleReconnect();
    });
  } catch (_) { scheduleReconnect(); }
};
chrome.runtime.onStartup.addListener(connectNative);
chrome.runtime.onInstalled.addListener(connectNative);
chrome.alarms.create("keepalive", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name === "keepalive" && !nativePort) connectNative(); });
connectNative();

const navigateAndWait = (tabId, navigateFn, timeoutMs, prevUrl = "", req = null) =>
  new Promise((resolve, reject) => {
    if (req?.cancelled) return reject(new Error("cancelled"));
    let done = false, sawLoading = false, watchedId = tabId;
    let timer = null, listener = null;
    const prevKey = normalizeUrlKey(prevUrl);
    const finish = (err, tab) => {
      if (done) return;
      done = true;
      if (timer !== null) { clearTimeout(timer); timer = null; }
      if (req && req.abortNav === abort) req.abortNav = null;
      if (listener !== null) { chrome.tabs.onUpdated.removeListener(listener); listener = null; }
      err ? reject(err) : resolve(tab);
    };
    const abort = () => finish(new Error("cancelled"));
    if (req) req.abortNav = abort;
    const ready = (tab) => {
      const url = tab?.url || "";
      if (!url || url === "about:blank") return false;
      if (tab.status !== "complete") return false;
      return sawLoading || !prevKey || normalizeUrlKey(url) !== prevKey;
    };
    listener = (id, change, tab) => {
      if (watchedId == null || id !== watchedId) return;
      if (change.status === "loading") { sawLoading = true; return; }
      if (change.status === "complete" && ready({ ...tab, status: "complete" })) finish(null, tab);
    };
    timer = setTimeout(() => finish(new Error("Tab navigation timed out")), timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
    Promise.resolve().then(navigateFn).then((createdOrUpdated) => {
      if (watchedId == null && createdOrUpdated?.id != null) watchedId = createdOrUpdated.id;
      return chrome.tabs.get(watchedId);
    }).then((tab) => {
      if (tab && ready(tab)) finish(null, tab);
    }).catch((err) => finish(err));
  });
const waitForTabComplete = (tabId, timeoutMs, req = null) =>
  navigateAndWait(tabId, () => null, timeoutMs, "", req);
const tabForSite = async (site, timeoutMs, req = null) => {
  const config = SITES[site];
  let tab = managedTabs[site] != null ? await chrome.tabs.get(managedTabs[site]).catch(() => null) : null;
  if (tab && tab.url && !sameOrigin(tab.url, config.url)) {
    delete managedTabs[site];
    await saveTabs();
    tab = null;
  }
  if (!tab) {
    tab = await navigateAndWait(null, async () => {
      const created = await chrome.tabs.create({ url: config.url, active: false });
      managedTabs[site] = created.id;
      if (req) req.tabId = created.id;
      await saveTabs();
      return created;
    }, timeoutMs, "about:blank", req);
    return { tab, created: true };
  }
  return { tab, created: false };
};
const handleRunTurn = async (message) => {
  const { id, site } = message, config = SITES[site];
  if (!config) return nativeSend({ id, type: "turn_result", status: "site_unavailable", error: "Unsupported site" });
  if (busySites.has(site)) return nativeSend({ id, type: "turn_result", status: "site_unavailable", error: "Site is busy" });
  busySites.add(site);
  const deadline = Date.now() + Math.min(message.timeout_s * 1000, 1800000);
  let replied = false;
  const replyOnce = (frame) => {
    if (replied) return;
    replied = true;
    nativeSend(frame);
  };
  const req = { id, site, cancelled: false, tabClosed: false, tabId: null, port: null, abortNav: null, finish: null };
  const cancelReply = () => replyOnce({
    id, type: "turn_result",
    status: req.tabClosed ? "site_unavailable" : "cancelled",
    error: req.tabClosed ? "Managed tab closed" : "Turn cancelled"
  });
  activeRequests.set(id, req);
  try {
    let { tab, created } = await tabForSite(site, Math.max(1, deadline - Date.now()), req);
    req.tabId = tab.id;
    if (req.cancelled) return cancelReply();
    let targetUrl = created ? config.url : null;
    if (!message.conversation_id && tab.url && sameOrigin(tab.url, config.url) &&
        CONV_PATH_RE.test(new URL(tab.url).pathname)) {
      targetUrl = config.url;
      const navBudget = deadline - Date.now();
      if (navBudget <= 0) return replyOnce({ id, type: "turn_result", status: "timeout", error: "Web app timed out" });
      tab = await navigateAndWait(
        tab.id, () => chrome.tabs.update(tab.id, { url: targetUrl }), navBudget, tab.url, req
      );
    } else if (message.conversation_id) {
      targetUrl = buildConversationUrl(site, message.conversation_id);
      const navBudget = deadline - Date.now();
      if (navBudget <= 0) return replyOnce({ id, type: "turn_result", status: "timeout", error: "Web app timed out" });
      if (targetUrl && normalizeUrlKey(tab.url || "") !== normalizeUrlKey(targetUrl)) {
        tab = await navigateAndWait(
          tab.id, () => chrome.tabs.update(tab.id, { url: targetUrl }), navBudget, tab.url || "", req
        );
      } else if (!created) {
        tab = await waitForTabComplete(tab.id, navBudget, req);
      }
    } else if (!created) {
      const navBudget = deadline - Date.now();
      if (navBudget <= 0) return replyOnce({ id, type: "turn_result", status: "timeout", error: "Web app timed out" });
      tab = await waitForTabComplete(tab.id, navBudget, req);
    }
    if (req.cancelled) return cancelReply();
    const loaded = await chrome.tabs.get(tab.id);
    if (isAuthRedirect(site, loaded.url || "")) {
      setAuthBadge(tab.id);
      return replyOnce({
        id, type: "turn_result", status: "auth_required",
        error: "Session expired or sign-in required in Chrome"
      });
    }
    if (!sameOrigin(loaded.url || "", config.url)) {
      return replyOnce({
        id, type: "turn_result", status: "site_unavailable",
        error: "Managed tab failed to load target site"
      });
    }
    if (message.conversation_id && targetUrl && normalizeUrlKey(loaded.url || "") !== normalizeUrlKey(targetUrl)) {
      return replyOnce({
        id, type: "turn_result", status: "stale_conversation",
        error: "Conversation redirected or no longer exists"
      });
    }
    if (!message.conversation_id && loaded.url && sameOrigin(loaded.url, config.url) &&
        CONV_PATH_RE.test(new URL(loaded.url).pathname)) {
      return replyOnce({
        id, type: "turn_result", status: "site_unavailable",
        error: "Fresh request redirected to an existing conversation"
      });
    }
    const remainingMs = deadline - Date.now();
    if (remainingMs <= 0) return replyOnce({ id, type: "turn_result", status: "timeout", error: "Web app timed out" });
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, world: "ISOLATED",
      files: ["content/common.js", `content/adapters/${config.adapter}`] });
    if (req.cancelled) return cancelReply();
    const tabPort = chrome.tabs.connect(tab.id, { name: "onechat" });
    req.port = tabPort;
    await new Promise((resolve) => {
      let finished = false;
      let portTimer = null;
      const finish = (frame) => {
        if (finished) return;
        finished = true;
        if (portTimer !== null) { clearTimeout(portTimer); portTimer = null; }
        req.port = null;
        replyOnce(frame);
        try { tabPort.disconnect(); } catch (_) {}
        resolve();
      };
      req.finish = finish;
      portTimer = setTimeout(() => {
        req.cancelled = true;
        try { tabPort.postMessage({ type: "cancel" }); } catch (_) {}
        finish({ id, type: "turn_result", status: "timeout", error: "Content script timed out" });
      }, Math.max(50, deadline - Date.now() + 1000));
      tabPort.onMessage.addListener((frame) => {
        if (frame.type === "progress") nativeSend({ ...frame, id });
        else if (frame.type === "turn_result") {
          if (frame.status === "auth_required") setAuthBadge(tab.id);
          else if (frame.status === "ok" && (authTabId === tab.id || authTabId == null)) clearAuthBadge();
          finish({ ...frame, id });
        }
      });
      tabPort.onDisconnect.addListener(() => finish({ id, type: "turn_result", status: req.cancelled ? "cancelled" : "site_unavailable", error: req.cancelled ? "Turn cancelled" : "Content script disconnected" }));
      if (req.cancelled) return finish({ id, type: "turn_result", status: "cancelled", error: "Turn cancelled" });
      tabPort.postMessage({ ...message, timeout_s: Math.max(1, Math.ceil((deadline - Date.now()) / 1000)) });
    });
  } catch (error) {
    if (req.tabClosed) {
      replyOnce({ id, type: "turn_result", status: "site_unavailable", error: "Managed tab closed" });
    } else {
      const status = req.cancelled ? "cancelled" : String(error).includes("timed out") ? "timeout" : "site_unavailable";
      replyOnce({ id, type: "turn_result", status, error: String(error?.message || error) });
    }
  } finally {
    activeRequests.delete(id);
    busySites.delete(site);
  }
};
const handleNative = async (message) => {
  await ensureTabsLoaded();
  if (message.type === "ping") return nativeSend({ id: message.id, type: "pong", ok: true,
    extension_version: chrome.runtime.getManifest().version, sites: Object.keys(SITES) });
  if (message.type === "site_status") return nativeSend({ id: message.id, type: "site_status_result", ok: true,
    site: message.site, has_managed_tab: managedTabs[message.site] != null, busy: busySites.has(message.site) });
  if (message.type === "run_turn") return handleRunTurn(message);
  if (message.type === "cancel_turn") {
    const active = activeRequests.get(message.target_id);
    if (active) {
      active.cancelled = true;
      active.abortNav?.();
      if (active.port) {
        try { active.port.postMessage({ type: "cancel" }); } catch (_) {}
        setTimeout(() => {
          active.finish?.({ id: message.target_id, type: "turn_result", status: "cancelled", error: "Turn cancelled" });
          try { active.port.disconnect(); } catch (_) {}
        }, 250);
      } else {
        active.finish?.({ id: message.target_id, type: "turn_result", status: "cancelled", error: "Turn cancelled" });
      }
    }
    return nativeSend({ id: message.id, type: "cancel_result", ok: true, stopped: !!active });
  }
};
chrome.tabs.onRemoved.addListener((tabId) => {
  ensureTabsLoaded().then(() => {
    let changed = false;
    for (const [site, id] of Object.entries(managedTabs)) {
      if (id === tabId) { delete managedTabs[site]; changed = true; }
    }
    if (authTabId === tabId) clearAuthBadge();
    else if (changed) saveTabs();
  });
  for (const [reqId, active] of activeRequests) {
    if (active.tabId === tabId) {
      active.tabClosed = true;
      active.cancelled = true;
      active.abortNav?.();
      active.finish?.({ id: reqId, type: "turn_result", status: "site_unavailable", error: "Managed tab closed" });
    }
  }
});
chrome.action.onClicked.addListener(async () => {
  await ensureTabsLoaded();
  if (authTabId == null) return;
  try { const tab = await chrome.tabs.get(authTabId); await chrome.tabs.update(authTabId, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true }); } catch (_) { clearAuthBadge(); }
});
