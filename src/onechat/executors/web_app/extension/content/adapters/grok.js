(() => {
  "use strict";
  const common = window.OneChatWebCommon;
  const adapter = {
    startUrl: "https://grok.com/",
    conversationUrlRegex: /^https:\/\/grok\.com\/(c|chat)\/([A-Za-z0-9_-]{4,128})/,
    composerSelectors: ['textarea[placeholder*="Ask"]', '[contenteditable="true"][role="textbox"]'],
    sendButtonSelectors: ['button[aria-label*="Send"]', 'button[type="submit"]'],
    stopButtonSelectors: ['button[aria-label*="Stop"]', 'button[data-testid*="stop"]'],
    assistantMessageSelectors: ['[data-testid="assistant-message"]', '[data-message-author-role="assistant"]', '.response-content-markdown'],
    authPatterns: [/log in to grok|sign in to grok|log in or sign up|sign in to continue|please log in/i],
    authSelectors: ['a[href*="login"]', 'button[aria-label*="Sign in"]', 'input[type="password"]'],
    quotaPatterns: [/rate limit|message limit|limit reached|try again in|upgrade to supergrok/i],
    extractConversationId(url) {
      try {
        const parsed = new URL(url);
        if (parsed.origin !== "https://grok.com") return null;
        const match = parsed.pathname.match(/^\/(c|chat)\/([A-Za-z0-9_-]{4,128})\/?$/);
        return match ? `${match[1]}/${match[2]}` : null;
      } catch (_) {
        return null;
      }
    },
    buildConversationUrl(id) { return `https://grok.com/${id}`; },
    async selectMode(mode) {
      const wanted = mode === "deepsearch" ? "DeepSearch" : mode === "think" ? "Think" : null;
      for (const label of ["DeepSearch", "Think"]) {
        const button = common.queryFirst([`button[aria-label*="${label}"]`]);
        if (label === wanted) {
          if (!button) return { modeError: `Grok ${label} control unavailable` };
          if (!(await common.setToggleState(button, true))) {
            return { modeError: `Grok ${label} control could not be enabled` };
          }
        } else if (button && common.isButtonActive(button)) {
          if (!(await common.setToggleState(button, false))) {
            return { modeError: `Grok ${label} control could not be disabled` };
          }
        }
      }
      return {};
    },
    extractResponse(el) {
      const body = common.htmlToMarkdown(el);
      const seen = new Set();
      const unique = [];
      for (const a of el.querySelectorAll('a[href*="x.com/"], a[href^="https://"]')) {
        const href = a.href || "";
        if (!href || seen.has(href) || body.includes(href)) continue;
        seen.add(href);
        const entry = `[${a.innerText.trim() || href}](${href})`;
        if (entry.length > 4) unique.push(entry);
      }
      return body + (unique.length ? `\n\n### Sources\n${unique.join("\n")}` : "");
    },
    extractObservedModel() { return common.queryFirst(['button[aria-label*="model"]'])?.innerText?.trim() || null; }
  };
  window.OneChatSiteAdapters ||= {};
  window.OneChatSiteAdapters["grok_web"] = adapter;
})();
