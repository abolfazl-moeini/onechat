(() => {
  "use strict";
  const common = window.OneChatWebCommon;
  const adapter = {
    startUrl: "https://chatgpt.com/",
    conversationUrlRegex: /^https:\/\/chatgpt\.com\/c\/([A-Za-z0-9-]{8,128})/,
    composerSelectors: ['textarea[data-testid*="prompt"], textarea[placeholder]', '[contenteditable="true"][role="textbox"]'],
    sendButtonSelectors: ['button[data-testid="send-button"]', 'button[aria-label*="Send"]'],
    stopButtonSelectors: ['button[data-testid="stop-button"]', 'button[aria-label*="Stop"]'],
    assistantMessageSelectors: ['[data-response-body]', '[data-message-author-role="assistant"]', '[data-markdown-text-style]'],
    authPatterns: [/log in or sign up|sign in to continue|please log in/i], authSelectors: ['button[data-testid*="login"]', 'a[href*="auth/login"]'],
    quotaPatterns: [/reached the .* limit|limit resets|too many requests|upgrade to plus/i],
    extractConversationId(url) {
      try {
        const parsed = new URL(url);
        if (parsed.origin !== "https://chatgpt.com") return null;
        return parsed.pathname.match(/^\/c\/([A-Za-z0-9-]{8,128})\/?$/)?.[1] || null;
      } catch (_) {
        return null;
      }
    },
    buildConversationUrl(id) { return `https://chatgpt.com/c/${id}`; },
    async selectMode(mode) {
      const wanted = mode === "search" ? "Search" : mode === "deep_research" ? "Deep research" : mode === "default" ? null : undefined;
      if (wanted === undefined) return { modeError: "Unsupported ChatGPT mode" };
      for (const label of ["Search", "Deep research"]) {
        const button = common.queryFirst([`button[aria-label*="${label}"]`, `button[title*="${label}"]`]);
        if (label === wanted) {
          if (!button) {
            if (mode === "deep_research") {
              const quota = common.detectQuotaBanner(
                adapter.quotaPatterns, adapter.assistantMessageSelectors, adapter.composerSelectors
              );
              if (quota) return { quotaError: quota };
            }
            return { modeError: `ChatGPT ${label} control unavailable` };
          }
          if (!(await common.setToggleState(button, true))) {
            return { modeError: `ChatGPT ${label} control could not be enabled` };
          }
        } else if (button && common.isButtonActive(button)) {
          if (!(await common.setToggleState(button, false))) {
            return { modeError: `ChatGPT ${label} control could not be disabled` };
          }
        }
      }
      return {};
    },
    extractResponse(el) { return common.htmlToMarkdown(el); },
    extractObservedModel() { return common.queryFirst(['button[aria-label*="model"]', 'button[data-testid*="model"]'])?.innerText?.trim() || null; }
  };
  window.OneChatSiteAdapters ||= {};
  window.OneChatSiteAdapters["chatgpt_web"] = adapter;
})();
