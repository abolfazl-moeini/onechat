using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

namespace GeminiAgentUia
{
    public sealed class SidebarConvItem
    {
        public string id;
        public string title;
        public string url;
        public string badge;
        public bool isActive;
        public IUIAutomationElement element;
    }

    public sealed class WindowLookupResult
    {
        public IntPtr hwnd;
        public bool running;
        public bool uipiDenied;
        public bool ambiguous;
        public string error;
    }

    public sealed class ModalDismissResult
    {
        public bool hadModal;
        public bool dismissed;
        public string modalKind;
        public string diagnostic;
    }

    public static class WindowAndSidebar
    {
        public static Process GetGeminiMainProcess()
        {
            Process[] procs = Process.GetProcessesByName("Gemini");
            for (int i = 0; i < procs.Length; i++)
            {
                try
                {
                    if (procs[i].MainWindowHandle != IntPtr.Zero)
                    {
                        return procs[i];
                    }
                }
                catch { }
            }
            return procs.Length > 0 ? procs[0] : null;
        }

        public static WindowLookupResult FindGeminiMainWindow()
        {
            WindowLookupResult res = new WindowLookupResult();
            HashSet<uint> pids = new HashSet<uint>();
            bool sawAccessDenied = false;
            Process[] procs = Process.GetProcessesByName("Gemini");
            for (int i = 0; i < procs.Length; i++)
            {
                try
                {
                    string exe = procs[i].MainModule.FileName;
                    string install = Path.GetDirectoryName(AppPaths.DefaultGeminiLauncherExe());
                    string dir = Path.GetDirectoryName(exe);
                    if (string.Equals(dir, install, StringComparison.OrdinalIgnoreCase) ||
                        (string.Equals(Path.GetDirectoryName(dir), install, StringComparison.OrdinalIgnoreCase) &&
                         Path.GetFileName(dir).StartsWith("app-", StringComparison.OrdinalIgnoreCase)))
                        pids.Add((uint)procs[i].Id);
                }
                catch (System.ComponentModel.Win32Exception wex)
                {
                    if (wex.NativeErrorCode == 5) sawAccessDenied = true;
                }
                catch (UnauthorizedAccessException)
                {
                    sawAccessDenied = true;
                }
                catch { }
                finally
                {
                    try { procs[i].Dispose(); } catch { }
                }
            }
            if (pids.Count == 0)
            {
                if (sawAccessDenied)
                {
                    res.running = true;
                    res.uipiDenied = true;
                    res.error = "Windows UIPI elevation mismatch inspecting Gemini.exe; run onechat and Gemini.exe at the same privilege level.";
                    return res;
                }
                res.running = false;
                res.error = "Gemini.exe is not running (strict-background mode never auto-launches apps).";
                return res;
            }
            res.running = true;

            List<IntPtr> candidates = new List<IntPtr>();
            NativeWin32.EnumWindows(delegate(IntPtr hWnd, IntPtr lp) {
                uint pid;
                NativeWin32.GetWindowThreadProcessId(hWnd, out pid);
                if (!pids.Contains(pid)) return true;

                StringBuilder cls = new StringBuilder(128);
                NativeWin32.GetClassName(hWnd, cls, cls.Capacity);
                StringBuilder title = new StringBuilder(128);
                NativeWin32.GetWindowText(hWnd, title, title.Capacity);

                if (cls.ToString() == GeminiUISelectors.MainWindowClass &&
                    title.ToString() == GeminiUISelectors.MainWindowTitle &&
                    NativeWin32.IsWindowVisible(hWnd))
                {
                    candidates.Add(hWnd);
                }
                return true;
            }, IntPtr.Zero);

            if (candidates.Count == 0)
            {
                res.error = "Gemini main window is unavailable or hidden to tray. Please restore the Gemini window.";
                return res;
            }
            if (candidates.Count > 1)
            {
                res.ambiguous = true;
                res.error = string.Format("Found {0} ambiguous Gemini main windows; refusing to guess.", candidates.Count);
                return res;
            }

            IntPtr hwnd = candidates[0];
            if (NativeWin32.IsIconic(hwnd))
            {
                res.error = "Gemini main window is minimized. Electron does not expose the web UIA tree while minimized; please keep it restored behind other windows.";
                return res;
            }
            NativeWin32.RECT r;
            if (NativeWin32.GetWindowRect(hwnd, out r))
            {
                if ((r.Bottom - r.Top) < 200 || (r.Right - r.Left) < 200)
                {
                    res.error = "Gemini main window is too small or collapsed.";
                    return res;
                }
            }
            res.hwnd = hwnd;
            return res;
        }

        public static IUIAutomationElement GetMainWebDocument(IUIAutomation uia, IntPtr hwnd, out bool uipiDenied)
        {
            uipiDenied = false;
            if (hwnd == IntPtr.Zero) return null;
            UiaCore.WakeChromiumUia(hwnd);
            IUIAutomationElement root = null;
            try
            {
                root = uia.ElementFromHandle(hwnd);
            }
            catch (System.Runtime.InteropServices.COMException cex)
            {
                if (cex.ErrorCode == UiaCore.E_ACCESSDENIED) uipiDenied = true;
                return null;
            }
            catch (UnauthorizedAccessException)
            {
                uipiDenied = true;
                return null;
            }
            catch
            {
                return null;
            }
            if (root == null) return null;

            IUIAutomationTreeWalker walker = uia.ControlViewWalker;
            for (int attempt = 0; attempt < 4; attempt++)
            {
                List<IUIAutomationElement> docs = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, root, 16, delegate(IUIAutomationElement el) {
                    return UiaCore.SafeControlType(el) == UiaCore.CT_Document;
                }, docs, 16);

                for (int i = 0; i < docs.Count; i++)
                {
                    tagRECT rc = UiaCore.SafeRect(docs[i]);
                    int h = rc.bottom - rc.top;
                    if (h > 100)
                    {
                        return docs[i];
                    }
                }
                Thread.Sleep(500);
            }
            return null;
        }

        public static string ReadDocumentUrl(IUIAutomationElement mainDoc)
        {
            if (mainDoc == null) return "";
            string v = UiaCore.SafeValue(mainDoc);
            if (!string.IsNullOrEmpty(v)) return v.Trim();
            return UiaCore.SafeLegacyValue(mainDoc).Trim();
        }

        public static string ReadActiveConversationId(IUIAutomationElement mainDoc)
        {
            string url = ReadDocumentUrl(mainDoc);
            return GeminiUISelectors.ExtractConversationIdFromUrl(url);
        }

        public static IUIAutomationElement FindSidebarContainer(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            return UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                string nm = UiaCore.SafeName(el);
                string role = UiaCore.SafeAriaRole(el);
                return (role == "region" || role == "navigation") && NameInList(nm, GeminiUISelectors.SidebarRegionNames);
            });
        }

        public static IUIAutomationElement FindRecentChatsNav(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement scope = FindSidebarContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, scope, 12, delegate(IUIAutomationElement el) {
                string nm = UiaCore.SafeName(el);
                string role = UiaCore.SafeAriaRole(el);
                return role == "navigation" && NameInList(nm, GeminiUISelectors.RecentChatsNavNames);
            });
        }

        public static bool IsSidebarVisible(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            if (FindRecentChatsNav(walker, mainDoc) != null) return true;
            IUIAutomationElement closeBtn = UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.CloseSidebarNames);
            });
            return closeBtn != null;
        }

        public static bool EnsureSidebarVisibleExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            if (IsSidebarVisible(walker, mainDoc)) return true;
            IUIAutomationElement openBtn = UiaCore.FindFirst(walker, mainDoc, 10, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.OpenSidebarNames);
            });
            if (openBtn == null) return false;
            if (!UiaCore.InvokeElement(openBtn)) return false;
            return UiaCore.WaitUntil(2.0, 100, delegate() {
                return IsSidebarVisible(walker, mainDoc);
            });
        }

        public static List<SidebarConvItem> ListSidebarConversations(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<SidebarConvItem> items = new List<SidebarConvItem>();
            IUIAutomationElement nav = FindRecentChatsNav(walker, mainDoc);
            if (nav == null) return items;

            List<IUIAutomationElement> links = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, nav, 8, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Hyperlink;
            }, links, 200);

            for (int i = 0; i < links.Count; i++)
            {
                IUIAutomationElement lk = links[i];
                string url = UiaCore.SafeLegacyValue(lk);
                string cid = GeminiUISelectors.ExtractConversationIdFromUrl(url);
                if (string.IsNullOrEmpty(cid)) continue;
                string title = UiaCore.SafeName(lk);
                string cls = UiaCore.SafeClassName(lk);
                string aria = UiaCore.SafeAriaProperties(lk);
                bool active = cls.IndexOf("is-active", StringComparison.OrdinalIgnoreCase) >= 0 ||
                              cls.IndexOf("mdc-list-item--activated", StringComparison.OrdinalIgnoreCase) >= 0 ||
                              aria.IndexOf("current=page", StringComparison.OrdinalIgnoreCase) >= 0;

                SidebarConvItem item = new SidebarConvItem();
                item.id = cid;
                item.title = title;
                item.url = url;
                item.badge = GeminiUISelectors.ClassifySidebarBadge(title);
                item.isActive = active;
                item.element = lk;
                items.Add(item);
            }
            return items;
        }

        public static SidebarConvItem FindSidebarConversationById(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId)
        {
            string normTarget = GeminiUISelectors.NormalizeConversationId(convId);
            List<SidebarConvItem> items = ListSidebarConversations(walker, mainDoc);
            for (int i = 0; i < items.Count; i++)
            {
                if (string.Equals(items[i].id, normTarget, StringComparison.OrdinalIgnoreCase))
                {
                    return items[i];
                }
            }
            return null;
        }

        public static bool IsConversationSelected(IUIAutomationElement mainDoc, SidebarConvItem item, string targetConvId)
        {
            string normTarget = GeminiUISelectors.NormalizeConversationId(targetConvId);
            string urlConvId = ReadActiveConversationId(mainDoc);
            return item != null && !string.IsNullOrEmpty(normTarget) &&
                string.Equals(item.id, normTarget, StringComparison.OrdinalIgnoreCase) &&
                string.Equals(urlConvId, normTarget, StringComparison.OrdinalIgnoreCase);
        }

        public static bool SelectConversationStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string convId, SidebarConvItem item)
        {
            if (IsConversationSelected(mainDoc, item, convId)) return true;
            if (item == null || item.element == null) return false;
            if (!UiaCore.InvokeElement(item.element)) return false;
            return UiaCore.WaitUntil(4.0, 120, delegate() {
                SidebarConvItem refreshed = FindSidebarConversationById(walker, mainDoc, convId);
                return IsConversationSelected(mainDoc, refreshed, convId);
            });
        }

        public static IUIAutomationElement FindComposerContainer(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            return UiaCore.FindFirst(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                string cls = UiaCore.SafeClassName(el);
                return cls.IndexOf("text-input-field", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("text-input-field_", StringComparison.OrdinalIgnoreCase) < 0 &&
                       cls.IndexOf("text-input-field-", StringComparison.OrdinalIgnoreCase) < 0;
            });
        }

        public static IUIAutomationElement FindComposerEditor(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Edit &&
                       UiaCore.SafeClassName(el).IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0;
            });
        }

        public static IUIAutomationElement FindSendButton(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            return UiaCore.FindFirst(walker, container, 14, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.SendButtonExactNames);
            });
        }

        public static IUIAutomationElement FindStopButton(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            StrictSearchResult res = FindStopButtonStrict(walker, mainDoc);
            return res.outcome == StrictSearchOutcome.Found ? res.element : null;
        }

        public static StrictSearchResult FindStopButtonStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc);
            if (container == null) return StrictSearchResult.Uncertain(false);
            return UiaCore.FindFirstStrict(walker, container, 14, delegate(IUIAutomationElement el) {
                if (el.CurrentControlType != UiaCore.CT_Button) return false;
                string nm = (el.CurrentName ?? "").Trim();
                string cls = el.CurrentClassName ?? "";
                if (NameInList(nm, GeminiUISelectors.StopButtonExactNames)) return true;
                for (int i = 0; i < GeminiUISelectors.StopButtonPrefixes.Length; i++)
                {
                    if (nm.StartsWith(GeminiUISelectors.StopButtonPrefixes[i], StringComparison.OrdinalIgnoreCase))
                        return true;
                }
                if (cls.IndexOf("stop-icon", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    cls.IndexOf("stop-button", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
                return false;
            });
        }

        public static bool IsTaskModeActive(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, out IUIAutomationElement taskBtn)
        {
            taskBtn = UiaCore.FindFirst(walker, mainDoc, 16, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.TaskModeButtonNames);
            });
            if (taskBtn == null) return false;
            string aria = UiaCore.SafeAriaProperties(taskBtn);
            return aria.IndexOf("pressed=true", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        public static List<string> ReadAttachedFolderChipNames(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            List<string> names = new List<string>();
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            List<IUIAutomationElement> chips = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, container, 12, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string cls = UiaCore.SafeClassName(el);
                return cls.IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0 &&
                       cls.IndexOf("has-selection", StringComparison.OrdinalIgnoreCase) >= 0;
            }, chips, 16);
            for (int i = 0; i < chips.Count; i++)
            {
                string nm = UiaCore.SafeName(chips[i]).Trim();
                if (!string.IsNullOrEmpty(nm)) names.Add(nm);
            }
            return names;
        }

        public static string DetectCurrentModelNameReadOnly(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement container = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            IUIAutomationElement picker = UiaCore.FindFirst(walker, container, 12, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el);
                for (int i = 0; i < GeminiUISelectors.ModelPickerSubstrings.Length; i++)
                {
                    if (nm.IndexOf(GeminiUISelectors.ModelPickerSubstrings[i], StringComparison.OrdinalIgnoreCase) >= 0)
                        return true;
                }
                return false;
            });
            if (picker == null) return null;
            return GeminiUISelectors.ExtractModelNameFromPickerLabel(UiaCore.SafeName(picker));
        }

        public static ModalDismissResult DismissModalDialogStrict(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            ModalDismissResult res = new ModalDismissResult();
            IUIAutomationElement dialog = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                string role = UiaCore.SafeAriaRole(el);
                return role == "dialog" || role == "alertdialog";
            });
            if (dialog == null) return res;

            string title = UiaCore.SafeName(dialog).ToLowerInvariant();
            string diagKind = "modal_dialog";
            for (int i = 0; i < GeminiUISelectors.RenameModalSubstrings.Length; i++)
            {
                if (title.Contains(GeminiUISelectors.RenameModalSubstrings[i]))
                {
                    diagKind = "rename_chat";
                    break;
                }
            }
            // Do NOT dismiss unrelated tool confirmation dialogs automatically
            if (GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(dialog)) != null)
            {
                return res;
            }

            res.hadModal = true;
            res.modalKind = diagKind;
            if (diagKind != "rename_chat") return res;
            IUIAutomationElement cancelBtn = UiaCore.FindFirst(walker, dialog, 10, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el).Trim().ToLowerInvariant();
                for (int i = 0; i < GeminiUISelectors.ModalCancelLabels.Length; i++)
                {
                    if (nm == GeminiUISelectors.ModalCancelLabels[i]) return true;
                }
                return false;
            });
            if (cancelBtn != null && UiaCore.InvokeElement(cancelBtn))
            {
                bool closed = UiaCore.WaitUntil(2.0, 100, delegate() {
                    return UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                        string r = UiaCore.SafeAriaRole(el);
                        return r == "dialog" || r == "alertdialog";
                    }) == null;
                });
                res.dismissed = closed;
                res.diagnostic = closed ? "clicked_cancel" : "cancel_did_not_close_dialog";
                return res;
            }
            res.dismissed = false;
            res.diagnostic = "no_safe_cancel_button_found";
            return res;
        }

        public static string SanitizeSlotTitle(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                if (c >= 0x20 && c != '\r' && c != '\n' && c != '\t')
                {
                    sb.Append(c);
                }
            }
            string s = sb.ToString().Trim();
            if (s.Length > 60) s = s.Substring(0, 60).Trim();
            return s;
        }

        public static bool NameInList(string candidate, string[] list)
        {
            if (string.IsNullOrEmpty(candidate)) return false;
            string t = candidate.Trim();
            for (int i = 0; i < list.Length; i++)
            {
                if (string.Equals(t, list[i], StringComparison.OrdinalIgnoreCase)) return true;
            }
            return false;
        }

        public static bool StartNewTaskExplicit(IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc)
        {
            IUIAutomationElement newChat = UiaCore.FindFirst(walker, mainDoc, 12, delegate(IUIAutomationElement el) {
                int ct = UiaCore.SafeControlType(el);
                if (ct != UiaCore.CT_Hyperlink && ct != UiaCore.CT_Button) return false;
                return NameInList(UiaCore.SafeName(el), GeminiUISelectors.NewChatNames);
            });
            if (newChat == null) return false;
            if (!UiaCore.InvokeElement(newChat)) return false;
            Thread.Sleep(500);
            if (!UiaCore.WaitUntil(4.0, 150, delegate() {
                return string.IsNullOrEmpty(ReadActiveConversationId(mainDoc)) &&
                    FindComposerEditor(walker, mainDoc) != null;
            })) return false;

            IUIAutomationElement taskBtn;
            if (!IsTaskModeActive(walker, mainDoc, out taskBtn))
            {
                if (taskBtn == null || !UiaCore.InvokeElement(taskBtn)) return false;
                bool ok = UiaCore.WaitUntil(2.5, 100, delegate() {
                    IUIAutomationElement tb2;
                    return IsTaskModeActive(walker, mainDoc, out tb2);
                });
                if (!ok) return false;
            }
            return true;
        }

        private static bool ListContainsFolder(List<string> chips, string mountBase)
        {
            for (int i = 0; i < chips.Count; i++)
            {
                if (string.Equals(chips[i], mountBase, StringComparison.OrdinalIgnoreCase)) return true;
            }
            return false;
        }

        private static bool FolderMenuItemMatches(IUIAutomationElement el, string mountBase, string mountCanonical)
        {
            int ct = UiaCore.SafeControlType(el);
            string role = UiaCore.SafeAriaRole(el);
            if (ct != UiaCore.CT_MenuItem && ct != UiaCore.CT_ListItem && role != "menuitem" && role != "option")
                return false;
            string cls = UiaCore.SafeClassName(el);
            if (cls.IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0) return false;
            string nm = UiaCore.SafeName(el).Trim();
            return FolderLabelMatches(nm, mountBase, mountCanonical);
        }

        private static List<IUIAutomationElement> ListOverlayContainers(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc)
        {
            List<IUIAutomationElement> overlays = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, mainDoc, 18, delegate(IUIAutomationElement el) {
                string r = UiaCore.SafeAriaRole(el);
                return r == "menu" || r == "listbox" || r == "dialog";
            }, overlays, 16);
            return overlays;
        }

        private static IUIAutomationElement FindUniqueFolderOptionInOverlay(
            IUIAutomation uia,
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string mountBase,
            string mountCanonical,
            List<IUIAutomationElement> preOverlays)
        {
            List<IUIAutomationElement> overlays = ListOverlayContainers(walker, mainDoc);
            List<IUIAutomationElement> uniqueMatches = new List<IUIAutomationElement>();
            for (int i = 0; i < overlays.Count; i++)
            {
                bool existedBefore = false;
                if (preOverlays != null)
                {
                    for (int p = 0; p < preOverlays.Count; p++)
                    {
                        if (UiaCore.SameElement(uia, overlays[i], preOverlays[p]))
                        {
                            existedBefore = true;
                            break;
                        }
                    }
                }
                if (existedBefore) continue;
                if (GeminiUISelectors.ExtractToolConfirmationName(UiaCore.SafeName(overlays[i])) != null)
                    continue;
                List<IUIAutomationElement> found = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, overlays[i], 10, delegate(IUIAutomationElement el) {
                    return FolderMenuItemMatches(el, mountBase, mountCanonical);
                }, found, 4);
                for (int j = 0; j < found.Count; j++)
                {
                    bool duplicate = false;
                    for (int k = 0; k < uniqueMatches.Count; k++)
                    {
                        if (UiaCore.SameElement(uia, uniqueMatches[k], found[j]))
                        {
                            duplicate = true;
                            break;
                        }
                    }
                    if (!duplicate) uniqueMatches.Add(found[j]);
                    if (uniqueMatches.Count > 1) return null;
                }
            }
            return uniqueMatches.Count == 1 ? uniqueMatches[0] : null;
        }

        internal static bool FolderLabelMatches(string label, string name, string path)
        {
            if (string.IsNullOrEmpty(path) || string.IsNullOrEmpty(name)) return false;
            if (string.Equals(label, name, StringComparison.OrdinalIgnoreCase) ||
                string.Equals(label, path, StringComparison.OrdinalIgnoreCase)) return true;
            return label.StartsWith(name, StringComparison.OrdinalIgnoreCase) &&
                   label.Length > name.Length && char.IsWhiteSpace(label[name.Length]) &&
                   string.Equals(label.Substring(name.Length).Trim(), path, StringComparison.OrdinalIgnoreCase);
        }

        public static bool EnsureFolderAttachedExplicit(IUIAutomation uia, IUIAutomationTreeWalker walker, IUIAutomationElement mainDoc, string mountBase, string mountCanonical)
        {
            if (string.IsNullOrEmpty(mountBase)) return false;
            List<string> chips = ReadAttachedFolderChipNames(walker, mainDoc);
            bool hasTarget = ListContainsFolder(chips, mountBase);
            if (hasTarget && chips.Count == 1) return true;

            IUIAutomationElement composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            // Try composer's folder-chip button first (shows "Search folders" listbox with exact paths)
            IUIAutomationElement folderChipBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       UiaCore.SafeClassName(el).IndexOf("folder-chip", StringComparison.OrdinalIgnoreCase) >= 0;
            });
            if (folderChipBtn != null)
            {
                List<IUIAutomationElement> preChipOverlays = ListOverlayContainers(walker, mainDoc);
                UiaCore.InvokeElement(folderChipBtn);
                IUIAutomationElement chipMenuItem = null;
                UiaCore.WaitUntil(2.5, 120, delegate() {
                    chipMenuItem = FindUniqueFolderOptionInOverlay(uia, walker, mainDoc, mountBase, mountCanonical, preChipOverlays);
                    return chipMenuItem != null;
                });
                if (chipMenuItem != null)
                {
                    UiaCore.InvokeElement(chipMenuItem);
                    UiaCore.WaitUntil(2.0, 120, delegate() {
                        return ListContainsFolder(ReadAttachedFolderChipNames(walker, mainDoc), mountBase);
                    });
                }
                chips = ReadAttachedFolderChipNames(walker, mainDoc);
                if (chips.Count == 1 && ListContainsFolder(chips, mountBase)) return true;
            }

            // If another folder chip is attached without mountBase, clear it first
            if (!hasTarget && chips.Count > 0)
            {
                composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
                IUIAutomationElement clearBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                    if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                    return UiaCore.SafeClassName(el).IndexOf("clear-folder-button", StringComparison.OrdinalIgnoreCase) >= 0 ||
                           NameInList(UiaCore.SafeName(el), GeminiUISelectors.RemoveFolderNames);
                });
                if (clearBtn != null)
                {
                    UiaCore.InvokeElement(clearBtn);
                    Thread.Sleep(300);
                }
            }

            // Fallback: Upload & tools -> optional Folder submenu -> unique mountBase option inside popup overlay
            composer = FindComposerContainer(walker, mainDoc) ?? mainDoc;
            IUIAutomationElement uploadBtn = UiaCore.FindFirst(walker, composer, 12, delegate(IUIAutomationElement el) {
                return UiaCore.SafeControlType(el) == UiaCore.CT_Button &&
                       NameInList(UiaCore.SafeName(el), GeminiUISelectors.UploadToolsNames);
            });
            if (uploadBtn != null)
            {
                List<IUIAutomationElement> preUploadOverlays = ListOverlayContainers(walker, mainDoc);
                UiaCore.InvokeElement(uploadBtn);
                Thread.Sleep(400);
                IUIAutomationElement folderMenu = UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    int ct = UiaCore.SafeControlType(el);
                    if (ct != UiaCore.CT_MenuItem && UiaCore.SafeAriaRole(el) != "menuitem") return false;
                    return NameInList(UiaCore.SafeName(el), GeminiUISelectors.FolderMenuNames);
                });
                if (folderMenu != null)
                {
                    UiaCore.InvokeElement(folderMenu);
                    Thread.Sleep(350);
                }
                IUIAutomationElement folderItem = null;
                UiaCore.WaitUntil(2.0, 120, delegate() {
                    folderItem = FindUniqueFolderOptionInOverlay(uia, walker, mainDoc, mountBase, mountCanonical, preUploadOverlays);
                    return folderItem != null;
                });
                if (folderItem != null)
                {
                    UiaCore.InvokeElement(folderItem);
                    UiaCore.WaitUntil(2.0, 120, delegate() {
                        return ListContainsFolder(ReadAttachedFolderChipNames(walker, mainDoc), mountBase);
                    });
                }
            }

            chips = ReadAttachedFolderChipNames(walker, mainDoc);
            return chips.Count == 1 && ListContainsFolder(chips, mountBase);
        }

        private static bool IsRenameDialog(IUIAutomationTreeWalker walker, IUIAutomationElement dialog)
        {
            if (dialog == null) return false;
            string diagName = UiaCore.SafeName(dialog);
            if (GeminiUISelectors.ExtractToolConfirmationName(diagName) != null) return false;
            bool matchedRename = false;
            string lowName = diagName.ToLowerInvariant();
            for (int i = 0; i < GeminiUISelectors.RenameModalSubstrings.Length; i++)
            {
                if (lowName.Contains(GeminiUISelectors.RenameModalSubstrings[i]))
                {
                    matchedRename = true;
                    break;
                }
            }
            List<IUIAutomationElement> texts = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, dialog, 8, delegate(IUIAutomationElement el) {
                int ct = UiaCore.SafeControlType(el);
                string r = UiaCore.SafeAriaRole(el);
                return ct == UiaCore.CT_Text || r == "heading";
            }, texts, 24);
            for (int i = 0; i < texts.Count; i++)
            {
                string t = UiaCore.SafeName(texts[i]);
                if (GeminiUISelectors.ExtractToolConfirmationName(t) != null) return false;
                if (!matchedRename)
                {
                    string tl = t.ToLowerInvariant();
                    for (int k = 0; k < GeminiUISelectors.RenameModalSubstrings.Length; k++)
                    {
                        if (tl.Contains(GeminiUISelectors.RenameModalSubstrings[k]))
                        {
                            matchedRename = true;
                            break;
                        }
                    }
                }
            }
            return matchedRename;
        }

        public static bool RenameConversationExplicit(
            IUIAutomationTreeWalker walker,
            IUIAutomationElement mainDoc,
            string convId,
            string newTitle,
            string expectedAccount,
            out string warning)
        {
            warning = null;
            ModalDismissResult preModal = DismissModalDialogStrict(walker, mainDoc);
            if (preModal.hadModal && !preModal.dismissed)
            {
                warning = "pre_existing_modal_blocked_rename";
                return false;
            }
            SidebarConvItem item = FindSidebarConversationById(walker, mainDoc, convId);
            if (item == null)
            {
                warning = "conversation_not_found_in_sidebar";
                return false;
            }
            // Locate unique "More options for <title>" button strictly within this sidebar row
            IUIAutomationElement parent = null;
            try { parent = walker.GetParentElement(item.element); } catch { }
            if (parent == null)
            {
                warning = "sidebar_row_parent_unavailable";
                return false;
            }
            List<IUIAutomationElement> moreBtns = new List<IUIAutomationElement>();
            UiaCore.FindAll(walker, parent, 4, delegate(IUIAutomationElement el) {
                if (UiaCore.SafeControlType(el) != UiaCore.CT_Button) return false;
                string nm = UiaCore.SafeName(el);
                for (int i = 0; i < GeminiUISelectors.MoreOptionsPrefixes.Length; i++)
                {
                    if (nm.StartsWith(GeminiUISelectors.MoreOptionsPrefixes[i], StringComparison.OrdinalIgnoreCase))
                        return true;
                }
                return false;
            }, moreBtns, 3);
            if (moreBtns.Count != 1 || !UiaCore.InvokeElement(moreBtns[0]))
            {
                warning = "more_options_button_not_unique";
                return false;
            }
            IUIAutomationElement renameItem = null;
            UiaCore.WaitUntil(2.5, 120, delegate() {
                List<IUIAutomationElement> items = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    int ct = UiaCore.SafeControlType(el);
                    if (ct != UiaCore.CT_MenuItem && UiaCore.SafeAriaRole(el) != "menuitem") return false;
                    return NameInList(UiaCore.SafeName(el), GeminiUISelectors.RenameMenuNames);
                }, items, 3);
                if (items.Count == 1)
                {
                    renameItem = items[0];
                    return true;
                }
                return false;
            });
            if (renameItem == null || !UiaCore.InvokeElement(renameItem))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_menu_item_not_found";
                return false;
            }
            IUIAutomationElement dialog = null;
            UiaCore.WaitUntil(3.0, 120, delegate() {
                List<IUIAutomationElement> dialogs = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    string r = UiaCore.SafeAriaRole(el);
                    return (r == "dialog" || r == "alertdialog") && IsRenameDialog(walker, el);
                }, dialogs, 3);
                if (dialogs.Count == 1)
                {
                    dialog = dialogs[0];
                    return true;
                }
                return false;
            });
            if (dialog == null)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_did_not_open";
                return false;
            }
            IUIAutomationElement edit = null;
            UiaCore.WaitUntil(2.5, 120, delegate() {
                List<IUIAutomationElement> edits = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, dialog, 10, delegate(IUIAutomationElement el) {
                    return UiaCore.SafeControlType(el) == UiaCore.CT_Edit;
                }, edits, 3);
                if (edits.Count == 1)
                {
                    edit = edits[0];
                    return true;
                }
                return false;
            });
            if (edit == null)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_input_not_found";
                return false;
            }
            string writeErr;
            if (!Submission.WriteEditorExact(edit, newTitle, out writeErr))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_write_failed: " + writeErr;
                return false;
            }
            IUIAutomationElement confirmBtn = null;
            UiaCore.WaitUntil(2.0, 100, delegate() {
                List<IUIAutomationElement> btns = new List<IUIAutomationElement>();
                UiaCore.FindAll(walker, dialog, 10, delegate(IUIAutomationElement el) {
                    if (UiaCore.SafeControlType(el) != UiaCore.CT_Button || !UiaCore.SafeIsEnabled(el)) return false;
                    string nm = UiaCore.SafeName(el).Trim().ToLowerInvariant();
                    for (int i = 0; i < GeminiUISelectors.ModalConfirmForbiddenSubstrings.Length; i++)
                    {
                        if (nm.Contains(GeminiUISelectors.ModalConfirmForbiddenSubstrings[i])) return false;
                    }
                    for (int i = 0; i < GeminiUISelectors.ModalConfirmLabels.Length; i++)
                    {
                        if (nm == GeminiUISelectors.ModalConfirmLabels[i]) return true;
                    }
                    return false;
                }, btns, 3);
                if (btns.Count == 1)
                {
                    confirmBtn = btns[0];
                    return true;
                }
                return false;
            });
            if (confirmBtn == null)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_confirm_button_not_found";
                return false;
            }
            if (!string.IsNullOrEmpty(expectedAccount))
            {
                AccountFolderContext now = AccountAndFolders.ResolveAccountAndConnectedFolders();
                if (now.state == AccountStateNames.AmbiguousOrMissing ||
                    !AccountAndFolders.MatchesExpectedAccount(expectedAccount, now.alias))
                {
                    DismissModalDialogStrict(walker, mainDoc);
                    warning = "account_changed_before_rename_confirm";
                    return false;
                }
            }
            if (!IsRenameDialog(walker, dialog) || !UiaCore.InvokeOnce(confirmBtn))
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_confirm_failed";
                return false;
            }
            bool closed = UiaCore.WaitUntil(3.0, 100, delegate() {
                return UiaCore.FindFirst(walker, mainDoc, 20, delegate(IUIAutomationElement el) {
                    string r = UiaCore.SafeAriaRole(el);
                    return r == "dialog" || r == "alertdialog";
                }) == null;
            });
            if (!closed)
            {
                DismissModalDialogStrict(walker, mainDoc);
                warning = "rename_dialog_stuck_open";
                return false;
            }
            bool reflected = UiaCore.WaitUntil(2.5, 150, delegate() {
                SidebarConvItem check = FindSidebarConversationById(walker, mainDoc, convId);
                if (check == null || string.IsNullOrEmpty(check.title)) return false;
                string trimmed = check.title.Trim();
                return string.Equals(trimmed, newTitle, StringComparison.Ordinal) ||
                       trimmed.StartsWith(newTitle, StringComparison.Ordinal);
            });
            if (!reflected)
            {
                warning = "rename_title_not_reflected_in_sidebar";
                return false;
            }
            return true;
        }
    }
}
