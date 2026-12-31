import Cocoa
import ApplicationServices
import Foundation

// MARK: - Strict Draft Protection & Submission State Machine

enum SubmissionOutcomeState: String {
    case confirmed = "confirmed"
    case pendingSend = "pending_send"
    case submissionUnknown = "submission_unknown"
    case preSendFailed = "pre_send_failed"
}

struct SubmissionResult {
    var state: SubmissionOutcomeState
    var code: HelperExitCode
    var error: String?
    var axError: AXError?
    var draftProtected: Bool = false
    var draftLen: Int = 0
}

enum ComposerDraftCheck {
    case empty
    case nonEmpty(length: Int)
    case unreadable(AXError?)
}

/// 严格读取输入框当前草稿：仅在明确读到 .value("") 或已确认控件存在且支持 AXValue 的无值状态时视为空，
/// 任何读取失败 / 属性不支持 / 类型不匹配一律报 .unreadable，绝不覆盖潜在用户输入！
func checkComposerDraftStrict(_ textArea: AXUIElement) -> ComposerDraftCheck {
    switch axReadString(textArea, kAXValueAttribute) {
    case .value(let raw):
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            return .empty
        }
        return .nonEmpty(length: trimmed.count)
    case .missing:
        // 仅确认元素本身支持 kAXValueAttribute 时，noValue 才代表 SwiftUI TextEditor 的空字符串；否则视为不可读！
        var attrs: CFArray?
        if AXUIElementCopyAttributeNames(textArea, &attrs) == .success,
           let names = attrs as? [String],
           names.contains(kAXValueAttribute as String) {
            return .empty
        }
        return .unreadable(.attributeUnsupported)
    case .failure(let err):
        return .unreadable(err)
    }
}

/// 纯函数校验写回文本与目标提示词是否精确一致（绝不仅仅判断非空）。
func promptReadbackMatches(expected: String, actual: String) -> Bool {
    let e = expected.trimmingCharacters(in: .whitespacesAndNewlines)
    let a = actual.trimmingCharacters(in: .whitespacesAndNewlines)
    return !e.isEmpty && e == a
}

/// 纯函数：草稿回滚前的原始逐字全等校验（绝不 trim 空白/换行，哪怕末尾多一个换行也视为被编辑而拒绝清空！）。
func draftExactMatchesForRollback(expected: String, actual: String) -> Bool {
    return !expected.isEmpty && expected == actual
}

/// 写入尝试后的严格空草稿核验：仅当明确读到 `.value("")`（空白字符串）时返回 true；`.missing` 与 `.failure` 一律视为不确定！
func isConfirmedEmptyAfterWrite(_ textArea: AXUIElement) -> Bool {
    if case .value(let raw) = axReadString(textArea, kAXValueAttribute) {
        return raw.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }
    return false
}

enum DraftRollbackResult {
    case rolledBack
    case accountDrifted
    case failed
}

/// 写后未点击发送前的安全草稿回滚：
/// 写入清空前必须完整复核账号契约、同一原主窗口、目标会话选中态、同一输入框引用及原始逐字完全相等（零空白容忍），
/// 任何一项漂移、变化或不确定均拒绝写入旧引用，防止破坏用户编辑或跨窗/跨账号覆盖！
private func tryRollbackOwnDraft(
    _ axApp: AXUIElement,
    originalWindow: AXUIElement,
    convId: String,
    expectedAccount: String,
    originalTextArea: AXUIElement,
    expectedPrompt: String
) -> DraftRollbackResult {
    if !expectedAccount.isEmpty {
        let acctNow = resolveAccountAndConnectedFolders()
        if acctNow.state == .ambiguousOrMissing || !matchesExpectedAccount(expectedAccount, actualAccount: acctNow.alias) {
            return .accountDrifted
        }
    }
    guard let mwNow = getMainWindow(axApp),
          CFEqual(mwNow, originalWindow) else {
        return .failed
    }
    if !convId.isEmpty {
        guard let curSel = findSidebarConversationById(mwNow, convId: convId),
              isElementOrRowSelected(curSel.element) else {
            return .failed
        }
    }
    guard let taNow = findComposerTextArea(mwNow),
          CFEqual(taNow, originalTextArea),
          case .value(let cur) = axReadString(taNow, kAXValueAttribute),
          draftExactMatchesForRollback(expected: expectedPrompt, actual: cur) else {
        return .failed
    }
    let clrErr = AXUIElementSetAttributeValue(taNow, kAXValueAttribute as CFString, "" as CFTypeRef)
    guard clrErr == .success else { return .failed }
    usleep(80_000)
    return isConfirmedEmptyAfterWrite(taNow) ? .rolledBack : .failed
}

private func hasSelectedSidebarConversation(_ mw: AXUIElement) -> Bool {
    return listSidebarConversations(mw).contains(where: { isElementOrRowSelected($0.element) })
}

/// 严格提交状态机：
/// 1. 在同一会话内容容器内定位 composer 与 send_button，避免跨窗口/多输入框错位；
/// 2. 写入前草稿保护（失败均返回 pre_send_failed）；
/// 3. 写入全文并精确比对回读（若写后失败则仅清理完全属于本次的草稿，清理失败则转 submission_unknown 隔离）；
/// 4. 点击 send_button 仅执行一次（绝不盲目重发！）；
/// 5. 绑定同一 composer / 内容区 stop_button / 目标会话徽标核验提交态；无法确认一律 submission_unknown。
func submitPromptStrict(
    _ axApp: AXUIElement,
    convId: String,
    prompt: String,
    skipPostWait: Bool,
    expectedAccount: String = "",
    mountCanonical: String = ""
) -> SubmissionResult {
    guard let mw = getMainWindow(axApp) else {
        return SubmissionResult(state: .preSendFailed, code: .appUnavailable, error: "Main window unavailable or ambiguous")
    }
    let originalWindow = mw
    if !convId.isEmpty {
        guard let initialSel = findSidebarConversationById(mw, convId: convId),
              isElementOrRowSelected(initialSel.element) else {
            return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "Target conversation is not selected before write; refusing write")
        }
    } else if hasSelectedSidebarConversation(mw) {
        return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "An existing conversation is selected during setup; refusing write")
    }
    guard let ta = findComposerTextArea(mw) else {
        return SubmissionResult(state: .preSendFailed, code: .sendFailed, error: "Gemini task composer (AXTextArea) not found")
    }
    if axBool(ta, kAXEnabledAttribute) == false {
        return SubmissionResult(state: .preSendFailed, code: .sendFailed, error: "Task composer is currently disabled")
    }

    // 第 1 步：写入前草稿保护
    switch checkComposerDraftStrict(ta) {
    case .empty:
        break
    case .nonEmpty(let len):
        return SubmissionResult(
            state: .preSendFailed,
            code: .strictBackgroundBlocked,
            error: "Composer contains an unsent draft (\(len) chars); refusing to overwrite user input",
            draftProtected: true,
            draftLen: len
        )
    case .unreadable(let err):
        return SubmissionResult(
            state: .preSendFailed,
            code: .sendFailed,
            error: "Unable to read composer content (AXError \(err?.rawValue ?? -1)); refusing write to protect potential draft",
            axError: err,
            draftProtected: true
        )
    }

    // 第 1.5 步：写入前瞬间二次确认账号契约、同一原主窗口、会话选中态、同一输入框引用及空草稿状态
    if !expectedAccount.isEmpty {
        let acctPreWrite = resolveAccountAndConnectedFolders()
        if acctPreWrite.state == .ambiguousOrMissing || !matchesExpectedAccount(expectedAccount, actualAccount: acctPreWrite.alias) {
            return SubmissionResult(state: .preSendFailed, code: .accountAmbiguous, error: "Active account drifted before write; refusing write")
        }
        if !mountCanonical.isEmpty && !acctPreWrite.connectedFolders.contains(mountCanonical) {
            return SubmissionResult(state: .preSendFailed, code: .unmountedOrNoSlot, error: "Mount root authorization expired before write; refusing write")
        }
    }
    guard let wCheck = getMainWindow(axApp),
          CFEqual(wCheck, originalWindow),
          let taCheck = findComposerTextArea(wCheck),
          CFEqual(taCheck, ta) else {
        return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "Main window or composer reference changed before write; aborting")
    }
    if !convId.isEmpty {
        guard let selCheck = findSidebarConversationById(wCheck, convId: convId),
              isElementOrRowSelected(selCheck.element) else {
            return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "Target conversation lost selection before write; aborting")
        }
    } else if hasSelectedSidebarConversation(wCheck) {
        return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "An existing conversation became selected during setup; aborting write")
    }
    // 紧贴 AXUIElementSetAttributeValue 前最后一步复查草稿仍为空，彻底封死磁盘/AX 校验期间用户刚粘贴文本的覆盖窗口！
    switch checkComposerDraftStrict(ta) {
    case .empty:
        break
    case .nonEmpty(let len):
        return SubmissionResult(
            state: .preSendFailed,
            code: .strictBackgroundBlocked,
            error: "Composer gained an unsent draft (\(len) chars) right before write; aborting to protect user input",
            draftProtected: true,
            draftLen: len
        )
    case .unreadable(let err):
        return SubmissionResult(
            state: .preSendFailed,
            code: .sendFailed,
            error: "Unable to read composer content right before write (AXError \(err?.rawValue ?? -1)); refusing blind write",
            axError: err,
            draftProtected: true
        )
    }

    // 第 2 步：写入全文并精确比对回读
    let setErr = AXUIElementSetAttributeValue(ta, kAXValueAttribute as CFString, prompt as CFTypeRef)
    usleep(180_000)
    if setErr != .success {
        // 写入尝试之后：仅明确读到 .value("") 才可证明无残留草稿；.missing/.failure 或非空一律转 submission_unknown 隔离！
        if isConfirmedEmptyAfterWrite(ta) {
            return SubmissionResult(
                state: .preSendFailed,
                code: .sendFailed,
                error: "Failed to write prompt via AXValue (AXError \(setErr.rawValue))",
                axError: setErr
            )
        }
        return SubmissionResult(
            state: .submissionUnknown,
            code: .submissionUnknown,
            error: "Failed to write prompt via AXValue and could not confirm composer is empty (AXError \(setErr.rawValue)); quarantining slot",
            axError: setErr
        )
    }
    guard case .value(let readback) = axReadString(ta, kAXValueAttribute),
          promptReadbackMatches(expected: prompt, actual: readback) else {
        return SubmissionResult(
            state: .submissionUnknown,
            code: .submissionUnknown,
            error: "Prompt readback mismatch; aborting send and quarantining slot"
        )
    }

    // 第 3 步：在实时主窗口内容容器内等待 send_button 启用
    var readySendBtn: AXUIElement? = nil
    let hasSend = waitUntil(timeoutSec: 3.0, intervalMs: 60) {
        guard let wWait = getMainWindow(axApp) else { return false }
        let cWait = findContentContainer(wWait) ?? wWait
        let dWait = (cWait === wWait) ? 18 : 14
        guard let sb = findSendButton(in: cWait, maxDepth: dWait) else {
            return false
        }
        if axBool(sb, kAXEnabledAttribute) == true {
            readySendBtn = sb
            return true
        }
        return false
    }
    guard hasSend, let sendBtn = readySendBtn else {
        switch tryRollbackOwnDraft(
            axApp,
            originalWindow: originalWindow,
            convId: convId,
            expectedAccount: expectedAccount,
            originalTextArea: ta,
            expectedPrompt: prompt
        ) {
        case .rolledBack:
            return SubmissionResult(state: .preSendFailed, code: .sendFailed, error: "send_button not ready; safely cleared draft")
        case .accountDrifted:
            return SubmissionResult(
                state: .submissionUnknown,
                code: .accountAmbiguous,
                error: "send_button not ready and active account drifted during wait; refusing to clear composer and quarantining slot"
            )
        case .failed:
            return SubmissionResult(
                state: .submissionUnknown,
                code: .submissionUnknown,
                error: "send_button not ready and draft could not be safely cleared; quarantining slot"
            )
        }
    }

    // 第 3.5 步：点击前二次绑定全链核验（账号契约 -> 主窗口 -> 目标会话选中态 -> 同一输入框文本 -> 同一 send_button）
    if !expectedAccount.isEmpty {
        let acctPrePress = resolveAccountAndConnectedFolders()
        if acctPrePress.state == .ambiguousOrMissing || !matchesExpectedAccount(expectedAccount, actualAccount: acctPrePress.alias) {
            return SubmissionResult(state: .submissionUnknown, code: .accountAmbiguous, error: "Active account drifted before clicking send; aborting and quarantining slot")
        }
        if !mountCanonical.isEmpty && !acctPrePress.connectedFolders.contains(mountCanonical) {
            return SubmissionResult(state: .submissionUnknown, code: .unmountedOrNoSlot, error: "Mount authorization changed before send")
        }
    }
    guard let mwPrePress = getMainWindow(axApp),
          CFEqual(mwPrePress, originalWindow) else {
        return SubmissionResult(state: .submissionUnknown, code: .submissionUnknown, error: "Main window unavailable or switched before click; quarantining slot")
    }
    if !mountCanonical.isEmpty {
        let folders = resolveAccountAndConnectedFolders().connectedFolders
        let duplicate = hasDuplicateFolderBasename(targetCanonical: mountCanonical, connectedFolders: folders)
        guard hasExactFolderChip(mwPrePress, expectedName: URL(fileURLWithPath: mountCanonical).lastPathComponent,
                                 expectedCanonicalPath: duplicate ? mountCanonical : nil) else {
            return SubmissionResult(state: .submissionUnknown, code: .unmountedOrNoSlot, error: "Folder changed before send")
        }
    }
    if !convId.isEmpty {
        guard let curSel = findSidebarConversationById(mwPrePress, convId: convId),
              isElementOrRowSelected(curSel.element) else {
            return SubmissionResult(state: .submissionUnknown, code: .submissionUnknown, error: "Target conversation lost selection before clicking send; aborting and quarantining slot")
        }
        guard hasStopButtonStrict(mwPrePress) == false else {
            if case .rolledBack = tryRollbackOwnDraft(
                axApp,
                originalWindow: originalWindow,
                convId: convId,
                expectedAccount: expectedAccount,
                originalTextArea: ta,
                expectedPrompt: prompt
            ) {
                return SubmissionResult(state: .preSendFailed, code: .slotUnhealthy, error: "Detected stop_button or uncertain body state before send; rolled back draft and refused send")
            }
            return SubmissionResult(state: .submissionUnknown, code: .slotUnhealthy, error: "Detected stop_button or uncertain body state before send; aborted click and quarantined slot")
        }
    } else if hasSelectedSidebarConversation(mwPrePress) {
        return SubmissionResult(state: .submissionUnknown, code: .slotUnhealthy, error: "An existing conversation became selected before clicking send during setup; quarantining slot")
    }
    guard let taNow = findComposerTextArea(mwPrePress),
          CFEqual(taNow, ta),
          case .value(let prePressText) = axReadString(taNow, kAXValueAttribute),
          promptReadbackMatches(expected: prompt, actual: prePressText) else {
        return SubmissionResult(state: .submissionUnknown, code: .submissionUnknown, error: "Composer reference or content changed before clicking send; refusing send and quarantining slot")
    }
    let contentPrePress = findContentContainer(mwPrePress) ?? mwPrePress
    let depthPrePress = (contentPrePress === mwPrePress) ? 18 : 14
    guard let sendBtnNow = findSendButton(in: contentPrePress, maxDepth: depthPrePress),
          CFEqual(sendBtnNow, sendBtn),
          axBool(sendBtnNow, kAXEnabledAttribute) == true else {
        return SubmissionResult(state: .submissionUnknown, code: .submissionUnknown, error: "send_button changed or became unavailable before click; refusing blind click and quarantining slot")
    }

    let pressErr = axPress(sendBtnNow)
    // 注意：根据 macOS AXUIElement.h，kAXErrorCannotComplete 不一定代表动作未生效，必须进入核验而非直接判未发！
    let waitSec = skipPostWait ? 0.5 : 3.5
    var observedConfirmed = false
    var observedPending = false

    _ = waitUntil(timeoutSec: waitSec, intervalMs: 100) {
        guard let w2 = getMainWindow(axApp) else { return false }
        if !convId.isEmpty {
            guard let item = findSidebarConversationById(w2, convId: convId) else {
                return false
            }
            if item.badge == .pendingSend {
                observedPending = true
                return true
            }
            if item.badge == .inProgress {
                observedConfirmed = true
                return true
            }
            // 目标会话可见且仍处于选中态时，才允许使用当前内容区 stop_button 或原绑定 composer 清空作辅助提交证据
            guard isElementOrRowSelected(item.element) else {
                return false
            }
        }
        if hasStopButtonStrict(w2) == true {
            observedConfirmed = true
            return true
        }
        if let curTa = findComposerTextArea(w2),
           CFEqual(curTa, ta),
           case .value(let v) = axReadString(curTa, kAXValueAttribute),
           v.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            observedConfirmed = true
            return true
        }
        return false
    }

    if observedPending {
        return SubmissionResult(
            state: .pendingSend,
            code: .submissionUnknown,
            error: "Conversation entered offline pendingSend state; quarantining slot",
            axError: pressErr == .success ? nil : pressErr
        )
    }
    if observedConfirmed {
        return SubmissionResult(
            state: .confirmed,
            code: .ok,
            axError: pressErr == .success ? nil : pressErr
        )
    }
    return SubmissionResult(
        state: .submissionUnknown,
        code: .submissionUnknown,
        error: "Send clicked but submission could not be confirmed within verification window (pressErr=\(pressErr.rawValue)); refusing blind retry and quarantining slot",
        axError: pressErr == .success ? nil : pressErr
    )
}
