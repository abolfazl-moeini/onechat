(() => {
  "use strict";
  const common = window.OneChatWebCommon;
  const adapter = {
    startUrl: "https://chat.deepseek.com/",
    conversationUrlRegex: /^https:\/\/chat\.deepseek\.com\/a\/chat\/s\/([A-Za-z0-9-]{8,128})/,
    composerSelectors: ['textarea[placeholder]', '[contenteditable="true"][role="textbox"]'],
    sendButtonSelectors: ['button[aria-label*="Send"]', 'button[type="submit"]'],
    stopButtonSelectors: ['button[aria-label*="Stop"]', 'button[data-testid*="stop"]'],
    assistantMessageSelectors: ['[data-message-author-role="assistant"]', '.ds-markdown', '[class*="assistant"][class*="message"]'],
    authPatterns: [/log in to deepseek|sign in to deepseek|log in or sign up|sign in to continue|please log in/i],
    authSelectors: ['a[href*="login"]', 'button[aria-label*="Sign in"]', 'input[type="password"]'],
    quotaPatterns: [/server is busy|too many requests|rate limit/i],
    extractConversationId(url) {
      try {
        const parsed = new URL(url);
        if (parsed.origin !== "https://chat.deepseek.com") return null;
        return parsed.pathname.match(/^\/a\/chat\/s\/([A-Za-z0-9-]{8,128})\/?$/)?.[1] || null;
      } catch (_) {
        return null;
      }
    },
    buildConversationUrl(id) { return `https://chat.deepseek.com/a/chat/s/${id}`; },
    async selectMode(mode) {
      for (const [needed, label] of [[mode.includes("deepthink"), "DeepThink"],
                                    [mode.includes("search"), "Search"]]) {
        const button = common.queryFirst([`button[aria-label*="${label}"]`]);
        if (needed) {
          if (!button) return { modeError: `DeepSeek ${label} control unavailable` };
          if (!(await common.setToggleState(button, true))) {
            return { modeError: `DeepSeek ${label} control could not be enabled` };
          }
        } else if (button && common.isButtonActive(button)) {
          if (!(await common.setToggleState(button, false))) {
            return { modeError: `DeepSeek ${label} control could not be disabled` };
          }
        }
      }
      return {};
    },
    extractResponse(el) {
      const answer = el.querySelector('[class*="answer"], [data-testid*="answer"]');
      return common.htmlToMarkdown(answer || el);
    },
    extractObservedModel() { return common.queryFirst(['button[aria-label*="model"]'])?.innerText?.trim() || null; }
  };
  window.OneChatSiteAdapters ||= {};
  window.OneChatSiteAdapters["deepseek_web"] = adapter;
})();
