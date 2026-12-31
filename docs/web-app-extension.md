# Web app extension setup

The `web_app` backend connects onechat to a browser's existing signed-in session through
Chrome Native Messaging. It does not export cookies or use the clipboard. The extension
does not solve CAPTCHA, Cloudflare challenges, or sign-in prompts. Use it only when the
provider's terms and your organization's policies allow browser automation.

## Install the extension and native host

1. Run `onechat web extension-path` and note the printed directory (defaults to
   `~/.onechat/web-extension` on macOS/Linux or
   `%LOCALAPPDATA%\onechat\web-extension` on Windows).
2. Open the browser's extensions page, enable Developer mode, choose **Load unpacked**,
   and select the printed directory. Copy the extension's 32-character ID.
3. Install the native host for the browser:

   ```sh
   onechat web install-host --browser chrome --extension-id <extension-id>
   ```

   Replace `chrome` with `brave`, `edge`, `arc`, or `chromium` when appropriate. On
   Windows, the host writes a browser-specific manifest and command wrapper under the
   private state directory and registers the browser's current-user Native Messaging key.
   On macOS and Linux, the manifest is installed under the selected browser's user profile
   directory.
4. Reload the extension and run `onechat web status` (which checks both the local bridge
   process and live extension ping connectivity) and `onechat doctor`. Keep Chrome
   running with the extension enabled when onechat sends a turn.

Default private state is `~/.onechat/web-bridge` on macOS/Linux and
`%LOCALAPPDATA%\onechat\web-bridge` on Windows. `ONECHAT_WEB_BRIDGE_STATE` overrides it
with an absolute path. Keep this directory private and outside any executor workdir. If an
executor configures a custom `web_state_dir`, install the native host with the exact same
`onechat web install-host --state-dir <path>` value; otherwise the Chrome-spawned host
writes `bridge.json` to the default directory and the executor will report the bridge as
down.

## Browser profiles

| Browser | Name passed to installer | Platform manifest location |
|---|---|---|
| Chrome | `chrome` | Google Chrome user profile `NativeMessagingHosts` |
| Brave | `brave` | Brave Browser user profile `NativeMessagingHosts` |
| Edge | `edge` | Microsoft Edge user profile `NativeMessagingHosts` |
| Arc | `arc` | Arc User Data `NativeMessagingHosts` on macOS |
| Chromium | `chromium` | Chromium user profile `NativeMessagingHosts` |

The extension host permissions are limited to Grok, ChatGPT, Perplexity, and DeepSeek.
Site DOM selectors can change without notice and may stop a profile from working.

## Selector calibration runbook

Calibrate one site at a time after updating the extension. Use a throwaway prompt and
verify that the visible response, conversation URL, and selected mode match the site UI.

1. Check composer, send, stop, assistant response, login, and quota selectors while signed
   in and signed out.
2. For Grok, verify fresh turns and both `/c/` and `/chat/` conversation paths. Confirm
   cited X links survive in the response.
3. For ChatGPT, verify default, Search, and Deep Research. A clarifying question is a
   normal assistant answer and may be followed up using the saved conversation ID.
4. For Perplexity, verify default and Pro modes, citations, and that “sign in to continue”
   is reported as authentication required rather than quota exhaustion.
5. For DeepSeek, verify default, Search, DeepThink, and combined mode. Check that final
   answers do not include a separate thought-process panel.
6. Close a managed tab and disconnect Chrome during a turn. onechat should fail promptly
   and allow router failover. If a site auto-restores the last conversation URL when
   opening its start URL, fresh turns fail closed as `site_unavailable` and the adapter's
   `startUrl` should be calibrated to the site's explicit new-chat route.

Never dismiss challenge pages or automate account login. If a provider changes its UI,
update the site's adapter selectors and re-run the hermetic extension checks before
attempting a live calibration.
