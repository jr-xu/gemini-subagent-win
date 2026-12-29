using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using System.Windows.Automation;

partial class GeminiDockUiaHelper {
    const int MAX_RESPONSE_CHARS = 2000000;
    const int MAX_SEND_STDIN_CHARS = 2000000;

    static Stopwatch _cmdSw = null;
    static long _cmdBudgetMs = 0;

    static bool IsCommandTimedOut() {
        return _cmdBudgetMs > 0 && _cmdSw != null && _cmdSw.ElapsedMilliseconds >= _cmdBudgetMs;
    }

    static int RemainingCommandMs() {
        if (_cmdBudgetMs <= 0 || _cmdSw == null) return int.MaxValue;
        long rem = _cmdBudgetMs - _cmdSw.ElapsedMilliseconds;
        return rem <= 0 ? 0 : (rem > int.MaxValue ? int.MaxValue : (int)rem);
    }

    static Dictionary<string, object> CommandTimedOutResult(string message, Dictionary<string, object> result = null) {
        if (result == null) result = new Dictionary<string, object>();
        result["ok"] = false;
        result["error"] = "uia_timeout";
        result["message"] = message;
        return result;
    }

    static Dictionary<string, object> BeforeDispatchTimeout(string cmd, string message) {
        var res = CommandTimedOutResult(message);
        if (cmd == "set_mode" || cmd == "set_model") res["clicked"] = false;
        if (cmd == "inspect" || cmd == "poll" || cmd == "diagnose_uia") {
            res["modal_blocked"] = false;
            res["modal_buttons"] = new List<string>();
            res["controls_summary"] = new Dictionary<string, object> { { "modal_blocked", false } };
        }
        return res;
    }

    static bool TryParseTimeoutFlag(string arg, out long budgetMs) {
        budgetMs = 0;
        const string prefix = "--timeout-ms=";
        if (string.IsNullOrEmpty(arg) || !arg.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return false;
        long parsed;
        if (long.TryParse(arg.Substring(prefix.Length), out parsed) && parsed > 0) {
            budgetMs = Math.Min(3600000L, parsed);
        }
        return true;
    }

    static bool TryReadBoundedStdin(int maxChars, out string payload) {
        payload = "";
        var sb = new StringBuilder();
        var buf = new char[4096];
        int remaining = maxChars + 1;
        while (remaining > 0) {
            int toRead = Math.Min(buf.Length, remaining);
            int n = Console.In.Read(buf, 0, toRead);
            if (n <= 0) break;
            sb.Append(buf, 0, n);
            remaining -= n;
        }
        if (sb.Length > maxChars) return false;
        payload = sb.ToString();
        return true;
    }

    static string DecodeB64(string s) {
        if (string.IsNullOrEmpty(s)) return "";
        return Encoding.UTF8.GetString(Convert.FromBase64String(s));
    }

    static bool CollectTextFallback(AutomationElement el, StringBuilder sb, int d, int maxD, int maxChars,
            ref bool truncated, out string uiaError) {
        var cache = new CacheRequest();
        cache.Add(AutomationElement.ControlTypeProperty);
        cache.Add(AutomationElement.NameProperty);
        cache.TreeScope = TreeScope.Element | TreeScope.Children;
        cache.TreeFilter = Automation.RawViewCondition;
        int nodeBudget = 4096;
        using (cache.Activate()) {
            return CollectTextNodes(el, sb, d, maxD, maxChars, ref truncated, out uiaError, cache, ref nodeBudget);
        }
    }

    static bool CollectTextNodes(AutomationElement el, StringBuilder sb, int d, int maxD, int maxChars,
            ref bool truncated, out string uiaError, CacheRequest cache, ref int nodeBudget) {
        uiaError = "";
        if (el == null) return true;
        if (IsCommandTimedOut()) {
            uiaError = "uia_timeout";
            return false;
        }
        if (d > maxD || sb.Length >= maxChars || nodeBudget <= 0) {
            truncated = true;
            return true;
        }
        nodeBudget--;
        ControlType ct;
        AutomationElementCollection children;
        try {
            // The initial element may come from the response-group cache.
            try { ct = el.Cached.ControlType; }
            catch (InvalidOperationException) { ct = el.Current.ControlType; }
            if (ct == ControlType.Text) {
                string n;
                try { n = el.Cached.Name; }
                catch (InvalidOperationException) { n = el.Current.Name; }
                if (!string.IsNullOrEmpty(n)) {
                    int remaining = maxChars - sb.Length;
                    if (n.Length > remaining) truncated = true;
                    sb.Append(n, 0, Math.Min(n.Length, remaining));
                }
                return true;
            }
            children = el.GetUpdatedCache(cache).CachedChildren;
        } catch (ElementNotAvailableException ex) {
            if (d == 0) { uiaError = ex.Message; return false; }
            return true;
        } catch (InvalidOperationException ex) {
            if (d == 0) { uiaError = ex.Message; return false; }
            return true;
        } catch (COMException ex) {
            if (d == 0) { uiaError = ex.Message; return false; }
            return true;
        }
        bool isBlock = ct == ControlType.Group || ct == ControlType.ListItem || ct == ControlType.Header || ct == ControlType.Document;
        int beforeLen = sb.Length;
        foreach (AutomationElement child in children) {
            if (IsCommandTimedOut()) {
                uiaError = "uia_timeout";
                return false;
            }
            if (d >= maxD || sb.Length >= maxChars || nodeBudget <= 0) {
                truncated = true;
                break;
            }
            if (!CollectTextNodes(child, sb, d + 1, maxD, maxChars, ref truncated, out uiaError, cache, ref nodeBudget))
                return false;
        }
        if (isBlock && sb.Length > beforeLen && sb[sb.Length - 1] != '\n') {
            if (sb.Length < maxChars) sb.Append('\n');
            else truncated = true;
        }
        return true;
    }

    class DocCandidate {
        public AutomationElement Doc;
        public IntPtr Hwnd;
        public string Url;
        public string Name;
        public int Score;
        public bool Offscreen;
        public bool HasValidBounds;
    }

    static CacheRequest MakeWalkDocCache() {
        var cr = new CacheRequest();
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.AutomationIdProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.Add(AutomationElement.BoundingRectangleProperty);
        cr.Add(ValuePattern.Pattern);
        cr.Add(ValuePattern.ValueProperty);
        cr.TreeScope = TreeScope.Element;
        return cr;
    }

    static void WalkForDocs(AutomationElement el, int depth, int maxDepth, IntPtr hWnd, bool winVis,
            List<DocCandidate> found, ref int nodeBudget, ref bool foundBestVisible, CacheRequest docCache,
            bool stopOnBestVisible = true) {
        if (el == null || depth > maxDepth || nodeBudget <= 0 || (stopOnBestVisible && foundBestVisible) || IsCommandTimedOut()) return;
        nodeBudget--;
        ControlType ct = null;
        try { ct = el.Cached.ControlType; }
        catch {
            try { ct = el.Current.ControlType; } catch {}
        }
        if (ct == ControlType.Document) {
            string url = CachedValue(el);
            if (string.IsNullOrEmpty(url)) url = TryValue(el);
            string aid = "";
            string name = "";
            bool docOffscreen = true;
            bool hasBounds = false;
            try { aid = el.Cached.AutomationId ?? ""; } catch { aid = SafeProp(el, AutomationElement.AutomationIdProperty); }
            try { name = el.Cached.Name ?? ""; } catch { name = SafeProp(el, AutomationElement.NameProperty); }
            try {
                docOffscreen = el.Cached.IsOffscreen;
                hasBounds = HasValidBounds(el.Cached.BoundingRectangle);
            } catch {
                try {
                    docOffscreen = el.Current.IsOffscreen;
                    hasBounds = HasValidBounds(el.Current.BoundingRectangle);
                } catch {}
            }
            if (aid == "RootWebArea" || !string.IsNullOrEmpty(url)) {
                if (IsMiniUrl(url)) return;
                int score = 0;
                Uri uri;
                if (IsGeminiAppUrl(url)) score = 100;
                else if (TryGeminiUri(url, out uri)) score = 80;
                else if (IsAccountsLoginUrl(url)) score = 70;
                else if (Uri.TryCreate((url ?? "").Trim(), UriKind.Absolute, out uri)
                        && string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)
                        && !string.Equals(uri.Host, "accounts.google.com", StringComparison.OrdinalIgnoreCase)) score = 40;
                else if ((url ?? "").StartsWith("app://bundle/", StringComparison.OrdinalIgnoreCase)) score = 5;
                if (score > 0) {
                    bool docVisible = winVis && !docOffscreen && hasBounds;
                    if (docVisible) score += 20;
                    else if (winVis && hasBounds) score += 5;
                    else if (winVis) score += 2;
                    found.Add(new DocCandidate {
                        Doc = el, Hwnd = hWnd, Url = url ?? "", Name = name ?? "", Score = score,
                        Offscreen = docOffscreen, HasValidBounds = hasBounds
                    });
                    // Only a truly visible, non-zero-size Gemini app document can short-circuit discovery.
                    if (stopOnBestVisible && docVisible && score >= 120) foundBestVisible = true;
                }
                if (score >= 40) return;
            }
        }
        if (depth >= maxDepth || nodeBudget <= 0 || IsCommandTimedOut()) return;
        AutomationElement child = null;
        try { child = TreeWalker.RawViewWalker.GetFirstChild(el, docCache); } catch {}
        while (child != null) {
            WalkForDocs(child, depth + 1, maxDepth, hWnd, winVis, found, ref nodeBudget, ref foundBestVisible, docCache, stopOnBestVisible);
            if ((stopOnBestVisible && foundBestVisible) || nodeBudget <= 0 || IsCommandTimedOut()) return;
            try { child = TreeWalker.RawViewWalker.GetNextSibling(child, docCache); } catch { break; }
        }
    }

    static DocCandidate FindMainDocWithCandidates(HashSet<uint> pids, out IntPtr primaryWinHwnd,
            out List<DocCandidate> candidates, bool stopOnBestVisible = true) {
        primaryWinHwnd = IntPtr.Zero;
        IntPtr fallbackHwnd = IntPtr.Zero;
        int bestFallbackScore = -1;
        long bestFallbackArea = 0;
        var found = new List<DocCandidate>();
        candidates = found;
        bool foundBestVisible = false;
        EnumWindows((hWnd, lParam) => {
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (!pids.Contains(pid)) return true;
            var sbCls = new StringBuilder(128);
            GetClassName(hWnd, sbCls, sbCls.Capacity);
            string clsName = sbCls.ToString();
            var sbTitle = new StringBuilder(256);
            GetWindowText(hWnd, sbTitle, sbTitle.Capacity);
            string title = sbTitle.ToString();
            RECT r;
            if (!GetNormalWindowRect(hWnd, out r)) return true;
            int w = r.Right - r.Left, h = r.Bottom - r.Top;
            long exStyle = GetExStyle(hWnd);
            if (!IsPrimaryMainWindowMeta(clsName, title, w, h, exStyle)) return true;
            bool vis = IsWindowVisible(hWnd);
            int fbScore = (vis ? 16 : 0)
                + ((w >= 800 && h >= 600) ? 8 : 0)
                + (string.Equals(title.Trim(), "Gemini", StringComparison.OrdinalIgnoreCase) ? 4
                    : (title.IndexOf("Gemini", StringComparison.OrdinalIgnoreCase) >= 0 ? 2 : 0))
                + ((exStyle & WS_EX_TOPMOST) == 0 ? 1 : 0);
            long fbArea = (long)w * h;
            if (fbScore > bestFallbackScore || (fbScore == bestFallbackScore && fbArea > bestFallbackArea)) {
                bestFallbackScore = fbScore;
                bestFallbackArea = fbArea;
                fallbackHwnd = hWnd;
            }
            PokeAccessibility(hWnd);
            if (IsCommandTimedOut()) return false;
            try {
                var docCache = MakeWalkDocCache();
                using (docCache.Activate()) {
                    var root = AutomationElement.FromHandle(hWnd);
                    if (root != null) {
                        int nodeBudget = 3000;
                        WalkForDocs(root, 0, 14, hWnd, vis && !IsIconic(hWnd), found, ref nodeBudget, ref foundBestVisible, docCache, stopOnBestVisible);
                    }
                }
            } catch {}
            return !(stopOnBestVisible && foundBestVisible) && !IsCommandTimedOut();
        }, IntPtr.Zero);

        DocCandidate best = SelectMainDoc(found);
        primaryWinHwnd = best != null ? best.Hwnd : fallbackHwnd;
        return best;
    }

    static DocCandidate SelectMainDoc(List<DocCandidate> found) {
        DocCandidate visibleDoc = null, visibleWindow = null, best = null;
        foreach (var c in found) {
            if (c.Score < 40) continue;
            if (best == null || c.Score > best.Score) best = c;
            // Minimized windows still have WS_VISIBLE. Keep them ahead of unrelated HTTPS helpers.
            if (!IsWindowVisible(c.Hwnd)) continue;
            if (visibleWindow == null || c.Score > visibleWindow.Score) visibleWindow = c;
            if (c.Score >= 70 && !c.Offscreen && c.HasValidBounds && !IsIconic(c.Hwnd)
                    && (visibleDoc == null || c.Score > visibleDoc.Score)) visibleDoc = c;
        }
        return visibleDoc ?? visibleWindow ?? best;
    }

    static DocCandidate FindMainDoc(HashSet<uint> pids, out IntPtr primaryWinHwnd) {
        List<DocCandidate> unused;
        return FindMainDocWithCandidates(pids, out primaryWinHwnd, out unused, stopOnBestVisible: true);
    }

    static bool ReadResponses(AutomationElement doc, out int respCount, out string lastReply,
            out bool truncated, out string uiaError) {
        respCount = 0;
        lastReply = "";
        truncated = false;
        uiaError = "";
        if (doc == null) {
            uiaError = "no_main_doc";
            return false;
        }
        if (IsCommandTimedOut()) {
            uiaError = "uia_timeout";
            return false;
        }
        try {
            var cr = new CacheRequest();
            cr.Add(AutomationElement.AutomationIdProperty);
            cr.Add(AutomationElement.ClassNameProperty);
            cr.TreeScope = TreeScope.Element;
            using (cr.Activate()) {
                var groups = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Group));
                var primary = new List<AutomationElement>();
                var fallback = new List<AutomationElement>();
                foreach (AutomationElement g in groups) {
                    if (IsCommandTimedOut()) {
                        uiaError = "uia_timeout";
                        return false;
                    }
                    try {
                        bool isPrimary;
                        if (IsResponseGroup(g, out isPrimary)) (isPrimary ? primary : fallback).Add(g);
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
                var targets = primary.Count > 0 ? primary : fallback;
                respCount = targets.Count;
                if (respCount == 0) return true;
                if (IsCommandTimedOut()) {
                    uiaError = "uia_timeout";
                    return false;
                }
                var last = targets[targets.Count - 1];
                string txt;
                if (!TryReadText(last, MAX_RESPONSE_CHARS, out txt, out uiaError)) {
                    return false;
                }
                if (txt.Length > MAX_RESPONSE_CHARS) {
                    txt = txt.Substring(0, MAX_RESPONSE_CHARS);
                    truncated = true;
                }
                lastReply = CleanText(txt);
                if (lastReply.Length == 0) {
                    if (IsCommandTimedOut()) {
                        uiaError = "uia_timeout";
                        return false;
                    }
                    var sb = new StringBuilder();
                    string fallbackErr;
                    if (!CollectTextFallback(last, sb, 0, 48, MAX_RESPONSE_CHARS, ref truncated, out fallbackErr)) {
                        uiaError = fallbackErr;
                        return false;
                    }
                    lastReply = CleanText(sb.ToString());
                }
                return true;
            }
        } catch (Exception ex) {
            uiaError = ex.Message;
            return false;
        }
    }

    static int CountResponseGroups(AutomationElement doc) {
        if (doc == null || IsCommandTimedOut()) return -1;
        try {
            var cr = new CacheRequest();
            cr.AutomationElementMode = AutomationElementMode.None;
            cr.Add(AutomationElement.AutomationIdProperty);
            cr.Add(AutomationElement.ClassNameProperty);
            cr.TreeScope = TreeScope.Element;
            using (cr.Activate()) {
                var groups = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Group));
                int primaryCount = 0, fallbackCount = 0;
                foreach (AutomationElement g in groups) {
                    if (IsCommandTimedOut()) return -1;
                    try {
                        bool isPrimary;
                        if (!IsResponseGroup(g, out isPrimary)) continue;
                        if (isPrimary) primaryCount++;
                        else fallbackCount++;
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
                return primaryCount > 0 ? primaryCount : fallbackCount;
            }
        } catch { return -1; }
    }

    static Dictionary<string, object> InspectionFailed(Dictionary<string, object> outObj, string error) {
        outObj["ok"] = false;
        outObj["error"] = "uia_inspect_failed";
        outObj["uia_error"] = error;
        outObj["message"] = error;
        return outObj;
    }

    static Dictionary<string, object> InspectionTimedOut(Dictionary<string, object> outObj, string message) {
        return CommandTimedOutResult(message, outObj);
    }

    static void SetModalState(Dictionary<string, object> result, AutomationElement doc, IntPtr hwnd,
            bool hasInput, int editCount) {
        if ((bool)result["iconic"] || (bool)result["needs_login"] || (bool)result["needs_approval"]) return;
        List<string> buttons;
        bool blocked = DetectBlockingModal(doc, hwnd, out buttons,
            allowHeuristic: !hasInput && editCount == 0,
            scanGenericContainers: !hasInput);
        result["modal_blocked"] = blocked;
        result["modal_buttons"] = buttons;
        ((Dictionary<string, object>)result["controls_summary"])["modal_blocked"] = blocked;
    }

    static void SetLoginState(Dictionary<string, object> result, string url, bool hasLoginBtn,
            bool hasAccount, bool hasNewChat, bool hasQuill) {
        bool needsLogin = IsLoginUrl(url) || hasLoginBtn;
        Uri uri;
        result["needs_login"] = needsLogin;
        result["logged_in"] = !needsLogin && TryGeminiUri(url, out uri)
            && (hasAccount || hasNewChat || (hasQuill && IsGeminiAppUrl(url)));
    }

    static Dictionary<string, object> InspectDoc(DocCandidate cand, bool includeResponses, IntPtr primaryHwnd = default(IntPtr)) {
        var outObj = new Dictionary<string, object> {
            { "has_folder_selection", false }, { "modal_blocked", false }, { "modal_buttons", new List<string>() },
            { "controls_summary", new Dictionary<string, object> { { "modal_blocked", false } } }
        };
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            outObj["ok"] = false;
            outObj["has_doc"] = false;
            if (includeResponses) outObj["response_truncated"] = false;
            outObj["url"] = "";
            outObj["conversation_id"] = "";
            outObj["logged_in"] = false;
            outObj["needs_login"] = false;
            outObj["busy"] = false;
            outObj["needs_approval"] = false;
            outObj["has_input"] = false;
            outObj["input_has_draft"] = false;
            outObj["input_draft_len"] = 0;
            outObj["has_quill"] = false;
            outObj["has_send"] = false;
            outObj["has_response_actions"] = false;
            outObj["response_action_count"] = 0;
            outObj["current_model"] = "";
            outObj["ui_mode"] = "";
            outObj["approval_buttons"] = new List<string>();
            IntPtr targetHwnd = primaryHwnd != IntPtr.Zero ? primaryHwnd : (cand != null ? cand.Hwnd : IntPtr.Zero);
            if (targetHwnd != IntPtr.Zero && IsWindow(targetHwnd)) {
                outObj["hwnd"] = targetHwnd.ToInt64();
                outObj["iconic"] = IsIconic(targetHwnd);
                outObj["window_visible"] = IsWindowVisible(targetHwnd);
            } else {
                outObj["iconic"] = false;
                outObj["window_visible"] = false;
            }
            outObj["controls_summary"] = new Dictionary<string, object> {
                { "modal_blocked", false }, { "ui_mode", "" }, { "has_ui_mode_toggle", false }, { "approval_buttons", outObj["approval_buttons"] }
            };
            return outObj;
        }
        if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "检查 Gemini 页面状态超时。");

        string url = TryValue(cand.Doc);
        if (string.IsNullOrEmpty(url)) url = cand.Url;
        string convId = ExtractConvId(url);
        IntPtr docHwnd = cand.Hwnd != IntPtr.Zero ? cand.Hwnd : primaryHwnd;
        outObj["hwnd"] = docHwnd.ToInt64();
        outObj["iconic"] = false;
        if (docHwnd != IntPtr.Zero && IsWindow(docHwnd)) {
            long exSt = GetExStyle(docHwnd);
            int winAlpha = GetWindowAlpha(docHwnd);
            bool winVis = IsWindowVisible(docHwnd);
            bool winIconic = IsIconic(docHwnd);
            outObj["ex_style"] = exSt;
            outObj["alpha"] = winAlpha;
            outObj["window_visible"] = winVis;
            outObj["iconic"] = winIconic;
        }
        outObj["url"] = url;
        outObj["conversation_id"] = convId;

        bool hasQuill = false;
        int inputDraftLen = 0;
        bool hasInput = false;
        bool hasSend = false;
        bool busy = false;
        bool hasAccount = false;
        bool hasLoginBtn = false;
        var approvalEls = new List<AutomationElement>();
        var highConfApprovalEls = new List<AutomationElement>();
        var strongDenyEls = new List<AutomationElement>();
        var weakDenyEls = new List<AutomationElement>();
        int responseActionCount = 0;
        bool hasNewChat = false;
        bool hasModePicker = false;
        string currentModel = "";
        int bestPickerModelScore = -1;
        bool hasUiModeToggle = false;
        string uiMode = "";
        var approvalNames = new List<string>();
        int editCount = 0, btnCount = 0, linkCount = 0;

        var cond = new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink)
        );
        AutomationElement bestInput = null;
        int bestInputScore = -1;
        bool bestInputQuill = false;
        bool bestInputQuillBlank = false;
        try {
            using (MakeCtrlCache().Activate()) {
                var all = cand.Doc.FindAll(TreeScope.Subtree, cond);
                foreach (AutomationElement el in all) {
                    if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "遍历 Gemini 页面控件超时。");
                    try {
                        var ct = el.Cached.ControlType;
                        string name = (el.Cached.Name ?? "").Trim();
                        string cls = el.Cached.ClassName ?? "";
                        string aid = el.Cached.AutomationId ?? "";
                        bool enabled = el.Cached.IsEnabled;
                        bool offscreen = el.Cached.IsOffscreen;

                        if (ct == ControlType.Edit) {
                            editCount++;
                            bool quill;
                            int inputScore = ScoreInputEdit(el, cand.Doc, out quill);
                            if (inputScore > bestInputScore) {
                                bestInputScore = inputScore;
                                bestInput = el;
                                bestInputQuill = quill;
                                bestInputQuillBlank = quill && IsQuillBlankClass(cls);
                            }
                        } else if (ct == ControlType.Button) {
                            btnCount++;
                            if (enabled && HasFolderChipSelection(cls) && !IsInsideMessageOrSidebar(el, cand.Doc))
                                outObj["has_folder_selection"] = true;
                            if (!busy && enabled && !offscreen && IsDocumentStopButton(el, cand.Doc, name, cls, aid)) busy = true;
                            if (!hasSend && ScoreSendButton(el, cand.Doc) >= 0) hasSend = true;
                            if (!hasAccount && !offscreen && IsAccountControl(name, cls, aid, "")
                                    && !IsInsideMessageContent(el, cand.Doc)) hasAccount = true;
                            if (!hasLoginBtn && !offscreen && IsLoginControl(name, cls, aid, "")
                                    && !IsInsideMessageContent(el, cand.Doc)) hasLoginBtn = true;
                            bool highConf;
                            if (enabled && IsApprovalButton(name, cls, aid, out highConf)) {
                                if ((!offscreen || HasNonEmptyBounds(el))
                                        && !IsInsideProseOrSidebar(el, cand.Doc)) {
                                    approvalEls.Add(el);
                                    approvalNames.Add(string.IsNullOrEmpty(name) ? aid : name);
                                    if (highConf) highConfApprovalEls.Add(el);
                                }
                            }
                            bool isStrongDeny;
                            if (enabled && IsDenyButton(name, cls, aid, out isStrongDeny)
                                    && (!offscreen || HasNonEmptyBounds(el))
                                    && !IsInsideProseOrSidebar(el, cand.Doc)) {
                                if (isStrongDeny) strongDenyEls.Add(el);
                                else weakDenyEls.Add(el);
                            }
                            if (IsResponseActionButton(name, cls, aid)) responseActionCount++;
                            if (!hasNewChat && !offscreen && IsNewChatControl(name, cls, aid, "", false)
                                    && !IsInsideMessageContent(el, cand.Doc)) hasNewChat = true;
                            string mode = ParseUiModeFromControl(name, cls, aid);
                            if (mode != "" && (IsUiModeSegment(cls) || HasUiModeSelectionPattern(el))
                                    && !IsInsideMessageOrSidebar(el, cand.Doc)) {
                                hasUiModeToggle = true;
                                if ((uiMode == "" || IsUiModeSegment(cls)) && IsButtonToggledOn(el)) uiMode = mode;
                            }
                            if (IsModePickerControl(name, cls, aid) && !IsInsideMessageOrSidebar(el, cand.Doc)) {
                                hasModePicker = true;
                                string parsedModel = ParseModelFromLabel(name);
                                if (!string.IsNullOrEmpty(parsedModel)) {
                                    int pScore = ScoreModePickerButton(name, cls, enabled, offscreen);
                                    if (pScore > bestPickerModelScore) {
                                        bestPickerModelScore = pScore;
                                        currentModel = parsedModel;
                                    }
                                }
                            }
                        } else if (ct == ControlType.Hyperlink) {
                            linkCount++;
                            string v = CachedValue(el);
                            if (!hasAccount && !offscreen && IsAccountControl(name, cls, aid, v)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                hasAccount = true;
                            }
                            if (!hasLoginBtn && !offscreen && IsLoginControl(name, cls, aid, v)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                hasLoginBtn = true;
                            }
                            if (!hasNewChat && !offscreen && IsNewChatControl(name, cls, aid, v, true)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                hasNewChat = true;
                            }
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
                if (bestInput != null) {
                    if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "读取输入框草稿超时。");
                    hasInput = true;
                    hasQuill = bestInputQuill;
                    if (bestInputQuillBlank) {
                        inputDraftLen = 0;
                    } else {
                        string rawDraft = CachedValue(bestInput);
                        if (string.IsNullOrEmpty(rawDraft)) {
                            string draftErr;
                            if (!TryReadText(bestInput, 256, out rawDraft, out draftErr))
                                return InspectionFailed(outObj, draftErr);
                        }
                        inputDraftLen = CleanInputText(rawDraft).Length;
                    }
                }
            }
        } catch (Exception ex) {
            return InspectionFailed(outObj, ex.Message);
        }

        if (includeResponses) {
            if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "读取 Gemini 回复超时。");
            int respCount;
            bool responseTruncated;
            string lastReply, respError;
            if (!ReadResponses(cand.Doc, out respCount, out lastReply, out responseTruncated, out respError)) {
                if (respError == "uia_timeout" || IsCommandTimedOut())
                    return InspectionTimedOut(outObj, "读取 Gemini 回复超时。");
                return InspectionFailed(outObj, respError);
            }
            outObj["response_truncated"] = responseTruncated;
            outObj["resp_count"] = respCount;
            outObj["last_reply"] = lastReply;
        } else if (string.IsNullOrEmpty(convId) && IsBareAppUrl(url)) {
            if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "统计 Gemini 回复数量超时。");
            int count = CountResponseGroups(cand.Doc);
            if (count < 0) {
                if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "统计 Gemini 回复数量超时。");
                return InspectionFailed(outObj, "无法读取 Gemini 回复数量。");
            }
            outObj["resp_count"] = count;
        }

        SetLoginState(outObj, url, hasLoginBtn, hasAccount, hasNewChat, hasQuill);
        bool hasStrongPairedDeny = approvalEls.Exists(a => strongDenyEls.Exists(d => SharePermissionContainer(a, d, 4, false, cand.Doc)));
        bool hasTightWeakDeny = !hasStrongPairedDeny && approvalEls.Exists(a => weakDenyEls.Exists(d => SharePermissionContainer(a, d, 3, true, cand.Doc)));
        bool needsApproval = approvalEls.Count > 0 && (hasStrongPairedDeny || hasTightWeakDeny || highConfApprovalEls.Count > 0);

        outObj["ok"] = true;
        outObj["has_doc"] = true;
        outObj["busy"] = busy;
        outObj["needs_approval"] = needsApproval;
        outObj["approval_buttons"] = needsApproval ? approvalNames : new List<string>();
        outObj["has_input"] = hasInput;
        outObj["input_has_draft"] = inputDraftLen > 0;
        outObj["input_draft_len"] = inputDraftLen;
        outObj["has_quill"] = hasQuill;
        outObj["has_send"] = hasSend;
        outObj["has_response_actions"] = responseActionCount > 0;
        outObj["response_action_count"] = responseActionCount;
        outObj["current_model"] = currentModel;
        outObj["ui_mode"] = uiMode;
        outObj["controls_summary"] = new Dictionary<string, object> {
            { "modal_blocked", false }, { "edits", editCount },
            { "buttons", btnCount },
            { "hyperlinks", linkCount },
            { "has_quill", hasQuill },
            { "has_new_chat", hasNewChat },
            { "has_mode_picker", hasModePicker },
            { "has_ui_mode_toggle", hasUiModeToggle },
            { "ui_mode", uiMode },
            { "current_model", currentModel },
            { "has_account", hasAccount },
            { "approval_buttons", outObj["approval_buttons"] }
        };
        try { SetModalState(outObj, cand.Doc, docHwnd, hasInput, editCount); }
        catch (Exception ex) { return InspectionFailed(outObj, ex.Message); }
        if (IsCommandTimedOut()) return InspectionTimedOut(outObj, "检查阻塞对话框超时。");
        return outObj;
    }

    class LandmarkEntry {
        public string ControlType;
        public string AutomationId;
        public string ClassName;
        public bool Enabled;
        public bool Offscreen;
        public int Score;
        public string NamePreview;
    }

    static string ShortControlTypeName(ControlType ct) {
        if (ct == null || string.IsNullOrEmpty(ct.ProgrammaticName)) return "";
        string p = ct.ProgrammaticName;
        return p.StartsWith("ControlType.", StringComparison.Ordinal) ? p.Substring("ControlType.".Length) : p;
    }

    static LandmarkEntry MakeLandmarkEntry(ControlType ct, string aid, string cls, bool enabled, bool offscreen,
            int score, string rawName, bool redactContent) {
        return new LandmarkEntry {
            ControlType = ShortControlTypeName(ct),
            AutomationId = TruncateMeta(aid, 64),
            ClassName = TruncateMeta(cls, 120),
            Enabled = enabled,
            Offscreen = offscreen,
            Score = score,
            NamePreview = RedactNamePreview(rawName, redactContent)
        };
    }

    static Dictionary<string, object> SummarizeLandmark(List<LandmarkEntry> entries, int maxTop = 5) {
        entries.Sort((a, b) => b.Score.CompareTo(a.Score));
        var top = new List<Dictionary<string, object>>();
        int limit = Math.Min(maxTop, entries.Count);
        for (int i = 0; i < limit; i++) {
            var e = entries[i];
            top.Add(new Dictionary<string, object> {
                { "control_type", e.ControlType },
                { "automation_id", e.AutomationId },
                { "class_name", e.ClassName },
                { "enabled", e.Enabled },
                { "offscreen", e.Offscreen },
                { "score", e.Score },
                { "name_preview", e.NamePreview }
            });
        }
        return new Dictionary<string, object> {
            { "found", entries.Count > 0 },
            { "count", entries.Count },
            { "top_candidates", top }
        };
    }

    static List<Dictionary<string, object>> SummarizeDocCandidates(List<DocCandidate> docCandidates, DocCandidate selected) {
        var sorted = new List<DocCandidate>();
        if (docCandidates != null) sorted.AddRange(docCandidates);
        sorted.Sort((a, b) => b.Score.CompareTo(a.Score));
        var outList = new List<Dictionary<string, object>>();
        int limit = Math.Min(10, sorted.Count);
        for (int i = 0; i < limit; i++) {
            var c = sorted[i];
            outList.Add(new Dictionary<string, object> {
                { "score", c.Score },
                { "offscreen", c.Offscreen },
                { "has_valid_bounds", c.HasValidBounds },
                { "url_kind", ClassifyDocUrl(c.Url) },
                { "url", RedactUrl(c.Url) },
                { "selected", selected != null && object.ReferenceEquals(c, selected) }
            });
        }
        return outList;
    }

    static Dictionary<string, object> EmptyDiagnoseLandmarks() {
        return new Dictionary<string, object> {
            { "input_edit", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "send_button", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "stop_button", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "mode_picker", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "folder_chip", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "ui_mode_buttons", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "approval_buttons", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "sidebar_toggle", SummarizeLandmark(new List<LandmarkEntry>()) },
            { "response_groups", SummarizeLandmark(new List<LandmarkEntry>()) }
        };
    }

    static Dictionary<string, object> CmdDiagnoseUia(DocCandidate cand, List<DocCandidate> docCandidates,
            IntPtr primaryHwnd = default(IntPtr)) {
        IntPtr targetHwnd = (cand != null && cand.Hwnd != IntPtr.Zero) ? cand.Hwnd : primaryHwnd;
        bool hasWindow = targetHwnd != IntPtr.Zero && IsWindow(targetHwnd);
        bool winVis = hasWindow && IsWindowVisible(targetHwnd);
        bool winIconic = hasWindow && IsIconic(targetHwnd);
        var outObj = new Dictionary<string, object> {
            { "ok", false },
            { "has_doc", false },
            { "hwnd", hasWindow ? targetHwnd.ToInt64() : 0L },
            { "url", "" },
            { "window_visible", winVis },
            { "iconic", winIconic },
            { "logged_in", false },
            { "needs_login", false },
            { "needs_approval", false },
            { "ui_mode", "" },
            { "model_label", "" },
            { "current_model", "" },
            { "modal_blocked", false }, { "modal_buttons", new List<string>() },
            { "controls_summary", new Dictionary<string, object> { { "modal_blocked", false } } },
            { "doc_candidates", SummarizeDocCandidates(docCandidates, cand) },
            { "landmarks", EmptyDiagnoseLandmarks() }
        };

        if (cand == null || cand.Doc == null || cand.Score < 40) {
            if (!hasWindow) {
                outObj["error"] = "no_window";
                outObj["message"] = "未找到 Gemini Desktop 主窗口。";
            } else {
                outObj["ok"] = true;
            }
            return outObj;
        }

        string rawUrl = TryValue(cand.Doc);
        if (string.IsNullOrEmpty(rawUrl)) rawUrl = cand.Url;
        outObj["url"] = RedactUrl(rawUrl);

        int editCount = 0;
        var inputEntries = new List<LandmarkEntry>();
        var sendEntries = new List<LandmarkEntry>();
        var stopEntries = new List<LandmarkEntry>();
        var modePickerEntries = new List<LandmarkEntry>();
        var folderChipEntries = new List<LandmarkEntry>();
        var uiModeEntries = new List<LandmarkEntry>();
        var approvalEntries = new List<LandmarkEntry>();
        var sidebarEntries = new List<LandmarkEntry>();
        var responseGroupEntries = new List<LandmarkEntry>();

        bool hasQuill = false;
        bool hasAccount = false;
        bool hasLoginBtn = false;
        bool hasNewChat = false;
        string uiMode = "";
        string bestPickerLabel = "";
        int bestPickerScore = -1;
        var approvalEls = new List<AutomationElement>();
        var highConfApprovalEls = new List<AutomationElement>();
        var strongDenyEls = new List<AutomationElement>();
        var weakDenyEls = new List<AutomationElement>();

        var cond = new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink)
        );
        try {
            using (MakeCtrlCache().Activate()) {
                if (IsCommandTimedOut()) return CommandTimedOutResult("UIA 地标诊断超时。", outObj);
                var all = cand.Doc.FindAll(TreeScope.Subtree, cond);
                foreach (AutomationElement el in all) {
                    if (IsCommandTimedOut()) return CommandTimedOutResult("UIA 地标诊断超时。", outObj);
                    try {
                        var ct = el.Cached.ControlType;
                        string name = (el.Cached.Name ?? "").Trim();
                        string cls = el.Cached.ClassName ?? "";
                        string aid = el.Cached.AutomationId ?? "";
                        bool enabled = el.Cached.IsEnabled;
                        bool offscreen = el.Cached.IsOffscreen;

                        if (ct == ControlType.Edit) {
                            editCount++;
                            bool quill;
                            int inputScore = ScoreInputEdit(el, cand.Doc, out quill);
                            if (inputScore >= 0) {
                                if (quill) hasQuill = true;
                                // Strictly redact edit name/value so user draft text can never leak.
                                inputEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, inputScore, "", true));
                            }
                        } else if (ct == ControlType.Button) {
                            int chipScore = ScoreFolderChipButton(el, cand.Doc);
                            if (chipScore >= 0) {
                                folderChipEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, chipScore, "", true));
                            }
                            int sendScore = ScoreSendButtonDiagnostic(el, cand.Doc);
                            if (sendScore >= 0) {
                                sendEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, sendScore, name, false));
                            }
                            if (IsDocumentStopButton(el, cand.Doc, name, cls, aid)) {
                                int stopScore = (IsInputAreaStop(el, cand.Doc) ? 2 : 0)
                                    + (MatchesAnySub(name, STOP_EXACT_OR_SUB) ? 1 : 0)
                                    + (enabled && !offscreen ? 4 : 0);
                                stopEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, stopScore, name, false));
                            }
                            if (IsModePickerControl(name, cls, aid) && !IsInsideMessageOrSidebar(el, cand.Doc)) {
                                int pScore = ScoreModePickerButton(name, cls, enabled, offscreen);
                                modePickerEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, pScore, name, false));
                                if (pScore > bestPickerScore) {
                                    bestPickerScore = pScore;
                                    bestPickerLabel = name;
                                }
                            }
                            string mode = ParseUiModeFromControl(name, cls, aid);
                            if (mode != "" && (IsUiModeSegment(cls) || HasUiModeSelectionPattern(el))
                                    && !IsInsideMessageOrSidebar(el, cand.Doc)) {
                                int mScore = (IsUiModeSegment(cls) ? 10 : 0)
                                    + (enabled ? 2 : 0) + (!offscreen ? 1 : 0);
                                uiModeEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, mScore, name, false));
                                if ((uiMode == "" || IsUiModeSegment(cls)) && IsButtonToggledOn(el)) uiMode = mode;
                            }
                            if (!hasNewChat && !offscreen && IsNewChatControl(name, cls, aid, "", false)
                                    && !IsInsideMessageContent(el, cand.Doc)) hasNewChat = true;
                            if (!hasAccount && !offscreen && IsAccountControl(name, cls, aid, "")
                                    && !IsInsideMessageContent(el, cand.Doc)) hasAccount = true;
                            if (!hasLoginBtn && !offscreen && IsLoginControl(name, cls, aid, "")
                                    && !IsInsideMessageContent(el, cand.Doc)) hasLoginBtn = true;
                            bool highConf;
                            if (enabled && IsApprovalButton(name, cls, aid, out highConf)) {
                                if ((!offscreen || HasNonEmptyBounds(el))
                                        && !IsInsideProseOrSidebar(el, cand.Doc)) {
                                    approvalEls.Add(el);
                                    if (highConf) highConfApprovalEls.Add(el);
                                    int aScore = (highConf ? 10 : 5) + (enabled ? 2 : 0) + (!offscreen ? 1 : 0);
                                    approvalEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, aScore, name, false));
                                }
                            }
                            bool isStrongDeny;
                            if (enabled && IsDenyButton(name, cls, aid, out isStrongDeny)
                                    && (!offscreen || HasNonEmptyBounds(el))
                                    && !IsInsideProseOrSidebar(el, cand.Doc)) {
                                if (isStrongDeny) strongDenyEls.Add(el);
                                else weakDenyEls.Add(el);
                            }
                            bool isCollapseOnly;
                            if (IsSidebarToggleControl(name, cls, aid, out isCollapseOnly)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                int sbScore = (isCollapseOnly ? 4 : 2) + (enabled ? 2 : 0) + (!offscreen ? 1 : 0);
                                sidebarEntries.Add(MakeLandmarkEntry(ct, aid, cls, enabled, offscreen, sbScore, name, false));
                            }
                        } else if (ct == ControlType.Hyperlink) {
                            string v = CachedValue(el);
                            if (!hasNewChat && !offscreen && IsNewChatControl(name, cls, aid, v, true)
                                    && !IsInsideMessageContent(el, cand.Doc)) hasNewChat = true;
                            if (!hasAccount && !offscreen && IsAccountControl(name, cls, aid, v)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                hasAccount = true;
                            }
                            if (!hasLoginBtn && !offscreen && IsLoginControl(name, cls, aid, v)
                                    && !IsInsideMessageContent(el, cand.Doc)) {
                                hasLoginBtn = true;
                            }
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }

            // Lightweight metadata-only scan of response groups; never reads response body text.
            var groupCache = new CacheRequest();
            groupCache.AutomationElementMode = AutomationElementMode.None;
            groupCache.Add(AutomationElement.ControlTypeProperty);
            groupCache.Add(AutomationElement.AutomationIdProperty);
            groupCache.Add(AutomationElement.ClassNameProperty);
            groupCache.Add(AutomationElement.IsEnabledProperty);
            groupCache.Add(AutomationElement.IsOffscreenProperty);
            groupCache.TreeScope = TreeScope.Element;
            using (groupCache.Activate()) {
                if (IsCommandTimedOut()) return CommandTimedOutResult("UIA 地标诊断超时。", outObj);
                var groups = cand.Doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Group));
                foreach (AutomationElement g in groups) {
                    if (IsCommandTimedOut()) return CommandTimedOutResult("UIA 地标诊断超时。", outObj);
                    try {
                        bool isPrimary;
                        if (!IsResponseGroup(g, out isPrimary)) continue;
                        string aid = g.Cached.AutomationId ?? "";
                        string cls = g.Cached.ClassName ?? "";
                        int gScore = isPrimary ? 10 : 5;
                        responseGroupEntries.Add(MakeLandmarkEntry(
                            ControlType.Group, aid, cls, CachedEnabled(g), CachedOffscreen(g), gScore, "", true));
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch (Exception ex) {
            return InspectionFailed(outObj, ex.Message);
        }

        SetLoginState(outObj, rawUrl, hasLoginBtn, hasAccount, hasNewChat, hasQuill);
        bool hasStrongPairedDeny = approvalEls.Exists(a => strongDenyEls.Exists(d => SharePermissionContainer(a, d, 4, false, cand.Doc)));
        bool hasTightWeakDeny = !hasStrongPairedDeny && approvalEls.Exists(a => weakDenyEls.Exists(d => SharePermissionContainer(a, d, 3, true, cand.Doc)));
        bool needsApproval = approvalEls.Count > 0 && (hasStrongPairedDeny || hasTightWeakDeny || highConfApprovalEls.Count > 0);

        outObj["ok"] = true;
        outObj["has_doc"] = true;
        outObj["needs_approval"] = needsApproval;
        outObj["ui_mode"] = uiMode;
        try { SetModalState(outObj, cand.Doc, targetHwnd, inputEntries.Count != 0, editCount); }
        catch (Exception ex) { return InspectionFailed(outObj, ex.Message); }
        if (IsCommandTimedOut()) return CommandTimedOutResult("检查阻塞对话框超时。", outObj);
        outObj["model_label"] = RedactNamePreview(bestPickerLabel, false);
        outObj["current_model"] = ParseModelFromLabel(bestPickerLabel);
        outObj["landmarks"] = new Dictionary<string, object> {
            { "input_edit", SummarizeLandmark(inputEntries) },
            { "send_button", SummarizeLandmark(sendEntries) },
            { "stop_button", SummarizeLandmark(stopEntries) },
            { "mode_picker", SummarizeLandmark(modePickerEntries) },
            { "folder_chip", SummarizeLandmark(folderChipEntries) },
            { "ui_mode_buttons", SummarizeLandmark(uiModeEntries) },
            { "approval_buttons", SummarizeLandmark(approvalEntries) },
            { "sidebar_toggle", SummarizeLandmark(sidebarEntries) },
            { "response_groups", SummarizeLandmark(responseGroupEntries) }
        };
        return outObj;
    }

    static void ValuePatternNudgeFallback(AutomationElement doc, AutomationElement edit, ValuePattern value,
            string expectedText, bool preserveUserInput) {
        try {
            string current;
            int maxChars = Math.Max(256, expectedText.Length + 64);
            string expected = CleanInputText(expectedText);
            if (preserveUserInput && (!TryReadInputText(edit, maxChars, out current)
                    || CleanInputText(current) != expected)) return;
            value.SetValue(expectedText + " ");
            SleepGuardingCloak(80);
            if (preserveUserInput && (!TryReadInputText(edit, maxChars, out current)
                    || CleanInputText(current) != expected)) return;
            try { value.SetValue(expectedText); }
            catch { if (!preserveUserInput) FreshInputValuePattern(doc, edit).SetValue(expectedText); }
            SleepGuardingCloak(100);
        } catch {}
    }

    static bool TryReadInputText(AutomationElement edit, int maxChars, out string text) {
        bool hasValue = TryReadValue(edit, out text);
        if (text == "" && !IsQuillBlankEditor(edit)) {
            string textError;
            // TryReadText also returns an empty string when TextPattern is unavailable.
            return TryReadText(edit, maxChars, out text, out textError) && (hasValue || text != "");
        }
        return hasValue;
    }

    static void NudgeInput(IntPtr mainHwnd, AutomationElement doc, AutomationElement edit, string expectedText,
            bool preserveUserInput) {
        if (doc == null || edit == null) return;
        try {
            object pat;
            if (!edit.TryGetCurrentPattern(ValuePattern.Pattern, out pat)) return;
            var value = (ValuePattern)pat;
            int maxChars = Math.Max(256, expectedText.Length + 64);
            string cleanExpected = CleanInputText(expectedText);
            string current;
            if (!TryReadInputText(edit, maxChars, out current) || CleanInputText(current) != cleanExpected) {
                if (preserveUserInput) return;
                value.SetValue(expectedText);
                SleepGuardingCloak(100);
            }
            bool nudgedByKey = false;
            if (mainHwnd != IntPtr.Zero && GetForegroundWindow() == mainHwnd && edit.Current.HasKeyboardFocus) {
                IntPtr docHandle = new IntPtr(doc.Current.NativeWindowHandle);
                var docRect = doc.Current.BoundingRectangle;
                var editRect = edit.Current.BoundingRectangle;
                bool checkEdit = HasValidBounds(editRect);
                bool checkDoc = HasValidBounds(docRect);
                bool hasRendererHandle = docHandle != IntPtr.Zero && docHandle != mainHwnd;
                if (hasRendererHandle || checkEdit || checkDoc) {
                    IntPtr renderer = IntPtr.Zero;
                    EnumChildWindows(mainHwnd, (ch, lp) => {
                        var cls = new StringBuilder(128);
                        GetClassName(ch, cls, cls.Capacity);
                        RECT cr;
                        if (cls.ToString() != "Chrome_RenderWidgetHostHWND" || !IsWindowVisible(ch)
                                || !GetWindowRect(ch, out cr) || cr.Bottom - cr.Top <= 200) return true;
                        if (hasRendererHandle && docHandle != ch) return true;
                        if (checkEdit) {
                            double x = editRect.Left + editRect.Width / 2, y = editRect.Top + editRect.Height / 2;
                            if (x < cr.Left || x >= cr.Right || y < cr.Top || y >= cr.Bottom) return true;
                        }
                        if (checkDoc && (docRect.Right <= cr.Left || docRect.Left >= cr.Right
                                || docRect.Bottom <= cr.Top || docRect.Top >= cr.Bottom)) return true;
                        renderer = ch;
                        return false;
                    }, IntPtr.Zero);
                    if (renderer != IntPtr.Zero) {
                        string before;
                        bool matches = TryReadInputText(edit, maxChars, out before) && CleanInputText(before) == cleanExpected;
                        if (!matches && preserveUserInput) return;
                        if (matches && edit.Current.HasKeyboardFocus && CanNudgeRenderer(mainHwnd, renderer)) {
                            PostMessage(renderer, WM_KEYDOWN, new IntPtr(0x23), MakeKeyLParam(0x23, false));
                            PostMessage(renderer, WM_KEYUP, new IntPtr(0x23), MakeKeyLParam(0x23, true));
                            PostMessage(renderer, WM_CHAR, new IntPtr(0x20), MakeKeyLParam(0x20, false));
                            SleepGuardingCloak(60);
                            string after;
                            bool read = TryReadInputText(edit, maxChars, out after);
                            bool inserted = read && HasSingleInsertedSpace(before, after);
                            if (preserveUserInput && (!read || (!inserted && CleanInputText(after) != cleanExpected))) return;
                            if (inserted && edit.Current.HasKeyboardFocus && CanNudgeRenderer(mainHwnd, renderer)) {
                                PostMessage(renderer, WM_KEYDOWN, new IntPtr(0x08), MakeKeyLParam(0x08, false));
                                PostMessage(renderer, WM_KEYUP, new IntPtr(0x08), MakeKeyLParam(0x08, true));
                                SleepGuardingCloak(60);
                            }
                            if (!TryReadInputText(edit, maxChars, out current) || CleanInputText(current) != cleanExpected) {
                                if (preserveUserInput) return;
                                value.SetValue(expectedText);
                            }
                            nudgedByKey = true;
                        }
                    }
                }
            }
            if (!nudgedByKey) {
                ValuePatternNudgeFallback(doc, edit, value, expectedText, preserveUserInput);
            }
        } catch {}
    }

    static bool RefuseDraft(Dictionary<string, object> res, int length) {
        if (length == 0) return false;
        res["ok"] = false;
        res["error"] = "user_draft_present";
        res["message"] = "Gemini Desktop 输入框中有未发送的草稿，请先保存或清空草稿后重试。";
        res["input_draft_len"] = length;
        return true;
    }

    static bool RefuseNavigationWithDraft(AutomationElement doc, Dictionary<string, object> res) {
        if (IsCommandTimedOut()) {
            res["ok"] = false;
            res["error"] = "uia_timeout";
            res["message"] = "检查输入框草稿超时。";
            return true;
        }
        string lookupErr;
        var edit = FindInputEditWithError(doc, out lookupErr);
        if (IsCommandTimedOut() || lookupErr == "uia_timeout") {
            res["ok"] = false;
            res["error"] = "uia_timeout";
            res["message"] = "检查输入框草稿超时。";
            return true;
        }
        if (!string.IsNullOrEmpty(lookupErr)) {
            res["ok"] = false;
            res["error"] = "uia_inspect_failed";
            res["uia_error"] = lookupErr;
            res["message"] = lookupErr;
            return true;
        }
        if (edit == null) return false;
        if (IsQuillBlankEditor(edit)) return false;
        string draft = TryValue(edit);
        if (draft.Length == 0) {
            string textErr;
            if (!TryReadText(edit, 256, out draft, out textErr)) {
                res["ok"] = false;
                res["error"] = "uia_inspect_failed";
                res["uia_error"] = textErr;
                res["message"] = textErr;
                return true;
            }
        }
        return RefuseDraft(res, CleanInputText(draft).Length);
    }

    static bool ComposerBlocked(Dictionary<string, object> pre, Dictionary<string, object> res) {
        if (!pre.ContainsKey("ok") || !Convert.ToBoolean(pre["ok"])) {
            res["ok"] = false;
            res["error"] = pre.ContainsKey("error") ? pre["error"] : "uia_inspect_failed";
            if (pre.ContainsKey("uia_error")) res["uia_error"] = pre["uia_error"];
            if (pre.ContainsKey("message")) res["message"] = pre["message"];
            return true;
        }
        if (GetBool(pre, "modal_blocked", false)) {
            ModalBlocked(res, (List<string>)pre["modal_buttons"], false);
            return true;
        }
        if ((bool)pre["needs_login"] || (bool)pre["needs_approval"] || (bool)pre["busy"]) {
            res["ok"] = false;
            res["needs_login"] = pre["needs_login"];
            res["needs_approval"] = pre["needs_approval"];
            res["approval_buttons"] = pre["approval_buttons"];
            res["busy"] = pre["busy"];
            res["error"] = (bool)pre["needs_login"] ? "needs_login" : (bool)pre["needs_approval"] ? "needs_approval" : "dock_busy";
            res["message"] = (bool)pre["needs_login"] ? "请在 Gemini Desktop 中登录 Google 账号。"
                : (bool)pre["needs_approval"] ? "请在 Gemini Desktop 中处理授权请求。"
                : "Gemini Desktop 正在生成回复。";
            return true;
        }
        return RefuseDraft(res, (int)pre["input_draft_len"]);
    }

    static ValuePattern FreshInputValuePattern(AutomationElement doc, AutomationElement edit) {
        var current = FindInputEdit(doc);
        object pat;
        if (current != null && current.TryGetCurrentPattern(ValuePattern.Pattern, out pat)) return (ValuePattern)pat;
        if (edit != null && edit.TryGetCurrentPattern(ValuePattern.Pattern, out pat)) return (ValuePattern)pat;
        throw new InvalidOperationException("Gemini 输入框不支持通过 UIA 写入文本。");
    }

    static bool ClearUnsentPrompt(AutomationElement doc, AutomationElement edit, string expectedCleanText,
            bool preserveUserInput) {
        long savedBudget = _cmdBudgetMs;
        try {
            // Quill may have replaced the edit. Allow a bounded lookup after the soft timeout.
            if (savedBudget > 0 && _cmdSw != null)
                _cmdBudgetMs = Math.Max(savedBudget, _cmdSw.ElapsedMilliseconds + 500);
            try {
                ValuePattern value;
                if (preserveUserInput && expectedCleanText != null) {
                    var editor = FindInputEdit(doc);
                    string text;
                    object pattern;
                    if (editor == null || !editor.TryGetCurrentPattern(ValuePattern.Pattern, out pattern)
                            || !TryReadInputText(editor, Math.Max(256, expectedCleanText.Length + 64), out text)) return false;
                    string clean = CleanInputText(text);
                    if (clean == "") return true;
                    if (clean != expectedCleanText) return false;
                    value = (ValuePattern)pattern;
                } else {
                    value = FreshInputValuePattern(doc, edit);
                }
                if (IsCommandTimedOut()) return false;
                value.SetValue("");
            } catch {} // The provider can throw after applying the change.
            // Only the current editor can confirm that the draft is gone.
            var current = FindInputEdit(doc);
            string remaining;
            return current != null && !IsCommandTimedOut() && TryReadInputText(current, 256, out remaining)
                && CleanInputText(remaining) == "";
        } catch {
            return false;
        } finally {
            _cmdBudgetMs = savedBudget;
        }
    }

    static bool ClearUnsentPrompt(AutomationElement doc, AutomationElement edit) {
        return ClearUnsentPrompt(doc, edit, null, false);
    }

    static bool RefuseConcurrentDraft(Dictionary<string, object> res, string written, string expected) {
        string clean = CleanInputText(written);
        if (clean == expected || !RefuseDraft(res, clean.Length)) return false;
        res["concurrent_user_input"] = true;
        return true;
    }

    static string ClearUnsentPromptStatus(AutomationElement doc, AutomationElement edit) {
        return ClearUnsentPrompt(doc, edit) ? "已清空未发送草稿。" : "未确认清空未发送草稿。";
    }

    static Dictionary<string, object> CmdSend(DocCandidate cand, string text, string expectedId) {
        var res = new Dictionary<string, object>();
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["ok"] = false;
            res["error"] = "no_main_doc";
            res["message"] = "Gemini 主窗口尚未就绪。";
            return res;
        }
        var pre = InspectDoc(cand, false);
        if (ComposerBlocked(pre, res)) return res;
        string preConvId = (string)pre["conversation_id"];
        if (!string.Equals(preConvId, expectedId, StringComparison.OrdinalIgnoreCase)
                || (expectedId == "" && !IsBareAppUrl((string)pre["url"]))) {
            res["ok"] = false;
            res["error"] = "conversation_switch_mismatch";
            return res;
        }
        string curUiMode = (string)pre["ui_mode"];
        if (curUiMode == "chat" || (expectedId == "" && curUiMode != "task")) {
            res["ok"] = false;
            res["error"] = "mode_select_failed";
            return res;
        }
        var edit = FindInputEdit(cand.Doc);
        if (edit == null) {
            res["ok"] = false;
            res["error"] = "input_not_found";
            res["message"] = "未找到 Gemini 输入框。";
            return res;
        }
        object vpObj = null;
        bool hasVp = false;
        string vpError = "";
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                hasVp = edit.TryGetCurrentPattern(ValuePattern.Pattern, out vpObj);
                vpError = "";
                break;
            } catch (ElementNotAvailableException ex) {
                vpError = ex.Message;
            } catch (InvalidOperationException ex) {
                vpError = ex.Message;
            } catch (COMException ex) {
                vpError = ex.Message;
            }
            if (attempt == 0 && !IsCommandTimedOut()) {
                edit = FindInputEdit(cand.Doc);
                if (edit == null) {
                    res["ok"] = false;
                    res["error"] = "input_not_found";
                    res["message"] = "未找到 Gemini 输入框。";
                    return res;
                }
            } else {
                break;
            }
        }
        if (!string.IsNullOrEmpty(vpError)) {
            if (IsCommandTimedOut()) return CommandTimedOutResult("获取输入框写入接口超时。");
            res["ok"] = false;
            res["error"] = "set_value_failed";
            res["message"] = "获取输入框写入接口失败。" + vpError;
            return res;
        }
        if (!hasVp) {
            res["ok"] = false;
            res["error"] = "value_pattern_unsupported";
            res["message"] = "Gemini 输入框不支持通过 UIA 写入文本。";
            return res;
        }
        text = (text ?? "").Replace("\0", "").Replace("\r\n", "\n").Replace("\r", "\n");
        string cleanExpected = CleanInputText(text);
        int maxChars = Math.Max(256, text.Length + 64);
        if (IsCommandTimedOut()) return CommandTimedOutResult("发送前超时。");
        int preRespCount = CountResponseGroups(cand.Doc);
        if (IsCommandTimedOut()) return CommandTimedOutResult("发送前统计回复超时。");
        bool uncloaked = _cloakHwnd == IntPtr.Zero && (cand.Hwnd == IntPtr.Zero || !IsCloakedPrimaryWindow(cand.Hwnd));
        Func<string> cleanup = () => ClearUnsentPrompt(cand.Doc, edit, cleanExpected, uncloaked)
            ? "已清空未发送草稿。" : "未确认清空未发送草稿。";
        string written;
        bool wrotePrompt = false;
        try {
            var value = (ValuePattern)vpObj;
            for (int write = 0; write < 2; write++) {
                if (write != 0) {
                    edit = FindInputEdit(cand.Doc) ?? edit;
                    if (!edit.TryGetCurrentPattern(ValuePattern.Pattern, out vpObj)) throw new InvalidOperationException();
                    value = (ValuePattern)vpObj;
                }
                if (uncloaked) {
                    if (!TryReadInputText(edit, maxChars, out written)) throw new InvalidOperationException();
                    if (RefuseConcurrentDraft(res, written, write == 0 ? "" : cleanExpected)) return res;
                    if (write != 0 && CleanInputText(written) == cleanExpected) break;
                }
                if (IsCommandTimedOut()) return CommandTimedOutResult("写入输入框前超时。" + (wrotePrompt ? cleanup() : ""));
                value.SetValue(text);
                wrotePrompt = true;
                SleepGuardingCloak(write == 0 ? 300 : 200);
                if (IsCommandTimedOut()) return CommandTimedOutResult("写入输入框后超时，" + cleanup());
                bool read = TryReadInputText(FindInputEdit(cand.Doc) ?? edit, maxChars, out written);
                if (read && CleanInputText(written) == cleanExpected && cleanExpected != "") break;
                if (uncloaked && read && RefuseConcurrentDraft(res, written, cleanExpected)) return res;
                if (write != 0 || (uncloaked && !read)) {
                    res["ok"] = false;
                    res["error"] = "input_write_mismatch";
                    res["message"] = "输入框中的文本与任务提示不一致，已取消发送。" + cleanup();
                    return res;
                }
            }
        } catch (Exception ex) {
            if (wrotePrompt) cleanup();
            res["ok"] = false;
            res["error"] = "set_value_failed";
            res["message"] = "写入输入框失败。" + ex.Message;
            return res;
        }

        var sendBtn = FindEnabledSendButton(cand.Doc);
        if (sendBtn == null && !IsCommandTimedOut()) {
            NudgeInput(cand.Hwnd, cand.Doc, FindInputEdit(cand.Doc) ?? edit, text, uncloaked);
            SleepGuardingCloak(350);
            if (!IsCommandTimedOut()) sendBtn = FindEnabledSendButton(cand.Doc);
        }
        if (IsCommandTimedOut()) return CommandTimedOutResult("查找发送按钮超时，" + cleanup());
        if (!TryReadInputText(FindInputEdit(cand.Doc) ?? edit, maxChars, out written)
                || CleanInputText(written) != cleanExpected) {
            if (uncloaked && RefuseConcurrentDraft(res, written, cleanExpected)) return res;
            res["ok"] = false;
            res["error"] = "input_write_mismatch";
            res["message"] = "输入框中的文本与任务提示不一致，已取消发送。" + cleanup();
            return res;
        }
        if (IsCommandTimedOut()) return CommandTimedOutResult("发送前超时，" + cleanup());
        if (sendBtn == null) {
            cleanup();
            res["ok"] = false;
            res["error"] = "send_button_not_found";
            res["message"] = "未找到可用的发送按钮。";
            return res;
        }
        string sendName = "";
        try { sendName = sendBtn.Cached.Name ?? ""; } catch {}
        bool invokeAttempted;
        bool invoked = InvokeElDetailed(sendBtn, out invokeAttempted);
        if (!invokeAttempted) {
            string failUrl = TryValue(cand.Doc);
            cleanup();
            res["ok"] = false;
            res["invoked"] = false;
            res["send_button"] = sendName;
            res["url"] = failUrl;
            res["conversation_id"] = ExtractConvId(failUrl);
            res["error"] = "send_invoke_failed";
            res["message"] = "无法点击发送按钮。";
            return res;
        }
        var sw = Stopwatch.StartNew();
        SleepGuardingCloak(450);
        bool retried = false;
        bool confirmed = false;
        string urlAfter = "";
        var confirmCondition = new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit)
        );
        while (true) {
            if (IsCommandTimedOut()) {
                if (string.IsNullOrEmpty(urlAfter)) urlAfter = TryValue(cand.Doc);
                break;
            }
            bool hasStop = false, hasDraft = false;
            int afterCount = -1;
            string draft = "";
            AutomationElement stillSend = null;
            int stillSendScore = -1;
            try {
                using (MakeCtrlCache().Activate()) {
                    var controls = cand.Doc.FindAll(TreeScope.Subtree, confirmCondition);
                    AutomationElement input = null;
                    bool inputQuill = false;
                    int bestInputScore = -1;
                    foreach (AutomationElement el in controls) {
                        if (IsCommandTimedOut()) break;
                        try {
                            var ct = el.Cached.ControlType;
                            if (ct == ControlType.Edit) {
                                bool quill;
                                int inScore = ScoreInputEdit(el, cand.Doc, out quill);
                                if (inScore > bestInputScore) {
                                    bestInputScore = inScore;
                                    input = el;
                                    inputQuill = quill;
                                }
                            } else if (ct == ControlType.Button && CachedEnabled(el)) {
                                string cls = el.Cached.ClassName ?? "";
                                string name = el.Cached.Name ?? "";
                                string aid = el.Cached.AutomationId ?? "";
                                if (!hasStop && !CachedOffscreen(el) && IsDocumentStopButton(el, cand.Doc, name, cls, aid)) {
                                    hasStop = true;
                                }
                                if (!retried) {
                                    int sScore = ScoreSendButton(el, cand.Doc);
                                    if (sScore > stillSendScore) {
                                        stillSendScore = sScore;
                                        stillSend = el;
                                    }
                                }
                            }
                        } catch (ElementNotAvailableException) { continue; }
                        catch (InvalidOperationException) { continue; }
                        catch (COMException) { continue; }
                    }
                    if (input != null) {
                        try {
                            if (IsQuillBlankClass(input.Cached.ClassName)) {
                                draft = "";
                                hasDraft = true;
                            } else {
                                object pat;
                                if (input.TryGetCachedPattern(ValuePattern.Pattern, out pat)) {
                                    draft = ((ValuePattern)pat).Cached.Value;
                                    if (inputQuill && draft == "") {
                                        string textErr;
                                        hasDraft = TryReadText(input, maxChars, out draft, out textErr);
                                    } else {
                                        hasDraft = draft != null;
                                    }
                                }
                            }
                        } catch (ElementNotAvailableException) {}
                        catch (InvalidOperationException) {}
                        catch (COMException) {}
                    }
                }
            } catch {
                hasStop = hasDraft = false;
                stillSend = null;
            }
            urlAfter = TryValue(cand.Doc);
            string afterId = ExtractConvId(urlAfter);
            bool sameConversation = string.Equals(afterId, preConvId, StringComparison.OrdinalIgnoreCase);
            if (preConvId != "" && ((afterId != "" && !sameConversation) || IsBareAppUrl(urlAfter))) {
                res["ok"] = false;
                res["error"] = "conversation_switch_mismatch";
                res["invoked"] = invoked || invokeAttempted;
                res["url"] = urlAfter;
                res["conversation_id"] = afterId;
                return res;
            }
            bool draftCleared = hasDraft && CleanInputText(draft) == "";
            bool quickConfirmed = hasStop || (preConvId == "" && afterId != "") || draftCleared;
            if (!quickConfirmed && preRespCount >= 0 && !IsCommandTimedOut()) {
                afterCount = CountResponseGroups(cand.Doc);
            }
            if (quickConfirmed || (preRespCount >= 0 && afterCount > preRespCount)) {
                confirmed = true;
                break;
            }
            if (IsCommandTimedOut() || sw.ElapsedMilliseconds >= (retried ? 1500 : 2500)) break;
            // A failed read is not evidence that the previous click was lost.
            if (!retried && sw.ElapsedMilliseconds >= 1200 && sameConversation
                    && (preConvId != "" || IsBareAppUrl(urlAfter))
                    && preRespCount >= 0 && afterCount >= 0 && afterCount <= preRespCount && !hasStop
                    && hasDraft && CleanInputText(draft) == cleanExpected && stillSend != null) {
                if (uncloaked && (!TryReadInputText(FindInputEdit(cand.Doc) ?? edit, maxChars, out written)
                        || CleanInputText(written) != cleanExpected)) break;
                retried = true;
                bool retryAttempted;
                invoked = InvokeElDetailed(stillSend, out retryAttempted) || invoked;
                invokeAttempted = invokeAttempted || retryAttempted;
                sw.Restart();
                SleepGuardingCloak(450);
                continue;
            }
            SleepGuardingCloak(150);
        }
        bool effectiveInvoked = invoked || invokeAttempted;
        res["ok"] = effectiveInvoked && confirmed;
        res["invoked"] = effectiveInvoked;
        res["send_button"] = sendName;
        res["url"] = urlAfter;
        res["conversation_id"] = ExtractConvId(urlAfter);
        if (!(bool)res["ok"]) {
            if (!effectiveInvoked) cleanup();
            res["error"] = !effectiveInvoked ? "send_invoke_failed" : "send_not_confirmed";
            res["message"] = !effectiveInvoked ? "无法点击发送按钮。" : "无法确认消息是否已发送，请先检查对话。";
        }
        return res;
    }

    static Dictionary<string, object> CmdNewChat(DocCandidate cand) {
        var res = new Dictionary<string, object>();
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["ok"] = false;
            res["error"] = "no_main_doc";
            res["message"] = "Gemini 主窗口尚未就绪。";
            return res;
        }
        bool sidebarExpanded = false;
        AutomationElement target = null;
        int bestScore = 0;
        for (int attempt = 0; attempt < 2 && target == null && !IsCommandTimedOut(); attempt++) {
            try {
                using (MakeCtrlCache().Activate()) {
                    var cond = new OrCondition(
                        new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink),
                        new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button)
                    );
                    var items = cand.Doc.FindAll(TreeScope.Subtree, cond);
                    foreach (AutomationElement el in items) {
                        if (IsCommandTimedOut()) break;
                        try {
                            if (!CachedEnabled(el) || CachedOffscreen(el)) continue;
                            string n = (el.Cached.Name ?? "").Trim();
                            string c = el.Cached.ClassName ?? "";
                            string aid = el.Cached.AutomationId ?? "";
                            string v = CachedValue(el);
                            int score = MatchesAnyExact(n, NEW_CHAT_NAMES) ? 3
                                : (MatchesAnySub(c, NEW_CHAT_MARKERS) || MatchesAnySub(aid, NEW_CHAT_MARKERS)) ? 2
                                : el.Cached.ControlType == ControlType.Hyperlink && IsBareAppUrl(v) ? 1 : 0;
                            if (score > bestScore && !IsInsideMessageContent(el, cand.Doc)) {
                                bestScore = score;
                                target = el;
                                if (score == 3) break;
                            }
                        } catch (ElementNotAvailableException) { continue; }
                        catch (InvalidOperationException) { continue; }
                        catch (COMException) { continue; }
                    }
                }
            } catch {}
            if (target == null && attempt == 0 && !IsCommandTimedOut()) {
                sidebarExpanded = TryExpandSidebar(cand.Doc);
                if (sidebarExpanded) res["sidebar_expanded"] = true;
                else break;
            }
        }
        if (IsCommandTimedOut()) return CommandTimedOutResult("新建对话超时。", res);
        if (target == null) {
            res["ok"] = false;
            res["error"] = "new_chat_not_found";
            res["message"] = "未找到新建对话按钮。";
            return res;
        }
        string before = TryValue(cand.Doc);
        bool alreadyBare = IsBareAppUrl(before);
        if (RefuseNavigationWithDraft(cand.Doc, res)) return res;
        bool invokeAttempted;
        bool invoked = InvokeElDetailed(target, out invokeAttempted);
        bool clicked = invoked || invokeAttempted;
        var sw = Stopwatch.StartNew();
        string url = TryValue(cand.Doc);
        while (clicked && sw.ElapsedMilliseconds < 1500 && !IsCommandTimedOut()) {
            if (IsBareAppUrl(url) && (!alreadyBare || sw.ElapsedMilliseconds >= 450)) break;
            SleepGuardingCloak(150);
            url = TryValue(cand.Doc);
        }
        if (IsCommandTimedOut()) {
            res = CommandTimedOutResult("新建对话导航超时。", res);
        } else if (clicked && IsBareAppUrl(url)) {
            res = InspectDoc(cand, false);
            if (sidebarExpanded) res["sidebar_expanded"] = true;
        } else {
            res["ok"] = false;
            res["url"] = url;
            res["conversation_id"] = ExtractConvId(url);
            res["error"] = clicked ? "new_chat_not_navigated" : "new_chat_invoke_failed";
            res["message"] = clicked ? "未能切换到新对话。" : "无法点击新建对话按钮。";
        }
        if (!(bool)res["ok"]) res["clicked"] = clicked;
        return res;
    }

    static Dictionary<string, object> CmdCollapseSidebar(DocCandidate cand) {
        if (cand == null || cand.Doc == null || cand.Score < 40)
            return new Dictionary<string, object> { { "ok", false }, { "error", "no_main_doc" } };
        bool collapsed = TryCollapseSidebar(cand.Doc);
        if (IsCommandTimedOut()) return CommandTimedOutResult("收起侧边栏超时。");
        return new Dictionary<string, object> { { "ok", true }, { "collapsed", collapsed } };
    }

    static Dictionary<string, object> CmdOpenConv(DocCandidate cand, string targetId) {
        var res = new Dictionary<string, object>();
        targetId = (targetId ?? "").Trim();
        if (targetId.Contains("/")) targetId = ExtractConvId(targetId);
        if (!Regex.IsMatch(targetId, "^[A-Za-z0-9_-]+$") || IsReservedConvSegment(targetId)) {
            res["ok"] = false;
            res["error"] = "invalid_conversation_id";
            return res;
        }
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["ok"] = false;
            res["error"] = "no_main_doc";
            res["message"] = "Gemini 主窗口尚未就绪。";
            return res;
        }
        string curUrl = TryValue(cand.Doc);
        string curId = ExtractConvId(curUrl);
        if (string.Equals(curId, targetId, StringComparison.OrdinalIgnoreCase)) {
            var already = InspectDoc(cand, false);
            if (Convert.ToBoolean(already["ok"])) already["already_open"] = true;
            return already;
        }

        bool sidebarExpanded = false;
        AutomationElement sampleSidebarLink;
        AutomationElement sidebarContainer;
        AutomationElement target = TryFindConvLinkInScope(cand.Doc, cand.Doc, targetId, false, out sampleSidebarLink, out sidebarContainer);
        if (target == null && !IsCommandTimedOut()) {
            if (sampleSidebarLink == null) sidebarExpanded = TryExpandSidebar(cand.Doc);
            if (sidebarExpanded) res["sidebar_expanded"] = true;
            target = TryFindConvLinkInScope(cand.Doc, cand.Doc, targetId, true, out sampleSidebarLink, out sidebarContainer);
        }
        if (target == null && sampleSidebarLink != null && !IsCommandTimedOut()) {
            AutomationElement scrollHost;
            var scrollPat = SidebarScrollPattern(cand.Doc, sampleSidebarLink, out scrollHost);
            AutomationElement scanScope = scrollHost ?? sidebarContainer ?? cand.Doc;
            if (scrollPat != null) {
                // If the sidebar is already scrolled down, return to top first so top conversations are not missed.
                try {
                    double startPercent = scrollPat.Current.VerticalScrollPercent;
                    if (startPercent > 0.5) {
                        bool movedToTop = false;
                        bool movedAny = false;
                        try {
                            scrollPat.SetScrollPercent(ScrollPattern.NoScroll, 0.0);
                            SleepGuardingCloak(80);
                            double afterSet = scrollPat.Current.VerticalScrollPercent;
                            if (afterSet <= 0.5) {
                                movedToTop = true;
                            } else if (Math.Abs(afterSet - startPercent) >= 0.01) {
                                movedAny = true;
                            }
                        } catch {}
                        if (!movedToTop) {
                            for (int up = 0; up < 8 && !IsCommandTimedOut(); up++) {
                                double p = scrollPat.Current.VerticalScrollPercent;
                                if (p <= 0.5) { movedToTop = true; break; }
                                scrollPat.Scroll(ScrollAmount.NoAmount, ScrollAmount.LargeDecrement);
                                SleepGuardingCloak(120);
                                double afterUp = scrollPat.Current.VerticalScrollPercent;
                                if (Math.Abs(afterUp - p) >= 0.01) movedAny = true;
                                if (afterUp <= 0.5 || Math.Abs(afterUp - p) < 0.01) { movedToTop = true; break; }
                            }
                        }
                        if ((movedToTop || movedAny) && !IsCommandTimedOut()) {
                            SleepGuardingCloak(180);
                            AutomationElement nextSample, nextContainer;
                            target = TryFindConvLinkInScope(scanScope, cand.Doc, targetId, true, out nextSample, out nextContainer);
                            if (target == null && nextSample == null && scanScope != cand.Doc) {
                                scanScope = cand.Doc;
                                target = TryFindConvLinkInScope(cand.Doc, cand.Doc, targetId, true, out nextSample, out nextContainer);
                            }
                        }
                    }
                } catch {}
            }
            for (int step = 0; target == null && scrollPat != null && step < 8 && !IsCommandTimedOut(); step++) {
                try {
                    double prevPercent = scrollPat.Current.VerticalScrollPercent;
                    if (prevPercent >= 99.5) break;
                    scrollPat.Scroll(ScrollAmount.NoAmount, ScrollAmount.LargeIncrement);
                    SleepGuardingCloak(180);
                    AutomationElement nextSample, nextContainer;
                    target = TryFindConvLinkInScope(scanScope, cand.Doc, targetId, true, out nextSample, out nextContainer);
                    if (target == null && nextSample == null && scanScope != cand.Doc) {
                        scanScope = cand.Doc;
                        target = TryFindConvLinkInScope(cand.Doc, cand.Doc, targetId, true, out nextSample, out nextContainer);
                    }
                    if (target != null) break;
                    double afterPercent = scrollPat.Current.VerticalScrollPercent;
                    if (afterPercent >= 99.5 || Math.Abs(afterPercent - prevPercent) < 0.01) break;
                } catch { break; }
            }
        }
        if (IsCommandTimedOut() && target == null) return CommandTimedOutResult("查找对话超时。", res);
        if (target == null) {
            res["ok"] = false;
            res["error"] = "conversation_not_found";
            res["message"] = "侧边栏中未找到对话 " + targetId;
            res["url"] = curUrl;
            res["conversation_id"] = curId;
            return res;
        }
        if (IsCommandTimedOut()) return CommandTimedOutResult("切换对话超时。", res);
        try {
            object pat;
            if ((CachedOffscreen(target) || target.Current.IsOffscreen)
                    && target.TryGetCurrentPattern(ScrollItemPattern.Pattern, out pat)) {
                ((ScrollItemPattern)pat).ScrollIntoView();
                SleepGuardingCloak(120);
            }
        } catch {}
        if (IsCommandTimedOut()) return CommandTimedOutResult("切换对话超时。", res);
        if (RefuseNavigationWithDraft(cand.Doc, res)) return res;
        bool invokeAttempted;
        bool invoked = InvokeElDetailed(target, out invokeAttempted);
        bool clicked = invoked || invokeAttempted;
        var sw = Stopwatch.StartNew();
        string urlAfter = TryValue(cand.Doc);
        while (clicked && sw.ElapsedMilliseconds < 2500 && !IsCommandTimedOut()) {
            if (string.Equals(ExtractConvId(urlAfter), targetId, StringComparison.OrdinalIgnoreCase)
                    && (HasMainInputLight(cand.Doc) || FindInputEdit(cand.Doc) != null || HasEnabledStopButton(cand.Doc))) {
                break;
            }
            SleepGuardingCloak(150);
            urlAfter = TryValue(cand.Doc);
        }
        if (IsCommandTimedOut()) {
            res = CommandTimedOutResult("切换对话导航超时。", res);
        } else if (clicked && string.Equals(ExtractConvId(urlAfter), targetId, StringComparison.OrdinalIgnoreCase)) {
            res = InspectDoc(cand, false);
            if (sidebarExpanded) res["sidebar_expanded"] = true;
        } else {
            res["ok"] = false;
            res["url"] = urlAfter;
            res["conversation_id"] = ExtractConvId(urlAfter);
            res["error"] = clicked ? "open_conversation_not_navigated" : "open_conversation_invoke_failed";
            res["message"] = clicked ? "未能切换到对话 " + targetId + "。" : "无法打开对话 " + targetId;
        }
        if (!(bool)res["ok"]) res["clicked"] = clicked;
        return res;
    }

    static bool CheckStopConversation(AutomationElement doc, string expectedId, Dictionary<string, object> res) {
        string url = TryValue(doc);
        string id = ExtractConvId(url);
        res["url"] = url;
        res["conversation_id"] = id;
        if (!string.IsNullOrEmpty(expectedId) && string.Equals(id, expectedId, StringComparison.OrdinalIgnoreCase))
            return true;
        res["error"] = "conversation_switch_mismatch";
        return false;
    }

    static void ModalBlocked(Dictionary<string, object> res, List<string> buttons, bool cancelPending) {
        res["ok"] = false;
        res["modal_blocked"] = true;
        res["modal_buttons"] = buttons;
        res["error"] = cancelPending ? "cancel_confirm_pending" : "modal_blocked";
        res["message"] = cancelPending ? "无法确认生成已停止，请在 Gemini Desktop 中处理取消生成确认框。"
            : "Gemini Desktop 有阻塞对话框，请先手动处理。";
    }

    // A pending confirmation is invoked once. Only a subsequent clean scan can confirm the stop.
    static bool TryResolveStopConfirmModal(DocCandidate cand, string expectedId, Dictionary<string, object> res,
            ref List<string> pendingButtons, bool scanGenericContainers = true) {
        AutomationElement confirm;
        List<string> buttons;
        bool cancel = FindStopConfirmModal(cand.Doc, ModalWindowRoot(cand.Hwnd), out confirm, out buttons,
            allowHeuristic: scanGenericContainers, scanGenericContainers: scanGenericContainers);
        if (buttons == null) return false;
        if (!cancel) {
            ModalBlocked(res, buttons, false);
        } else if (pendingButtons == null) {
            pendingButtons = buttons;
            if (!CheckStopConversation(cand.Doc, expectedId, res)) return true;
            bool attempted = false;
            bool invoked = confirm != null && !IsCommandTimedOut() && InvokeElDetailed(confirm, out attempted);
            if (confirm == null || IsCommandTimedOut() || !(invoked || attempted))
                ModalBlocked(res, buttons, true);
        }
        return true;
    }

    static Dictionary<string, object> CmdStopGen(DocCandidate cand, string expectedId) {
        var res = new Dictionary<string, object> { { "ok", false }, { "stopped", false } };
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["error"] = "no_main_doc";
            return res;
        }
        if (!CheckStopConversation(cand.Doc, expectedId, res)) return res;
        var sw = Stopwatch.StartNew();
        List<string> pendingButtons = null;
        bool clicked = false, attempted = false, retried = false, clearSeen = false;
        while (!IsCommandTimedOut()) {
            string lookupError;
            var stopBtn = FindBestStopButton(cand.Doc, out lookupError);
            if (IsCommandTimedOut()) break;
            bool modal;
            bool confirming = pendingButtons != null;
            bool scanGeneric = clicked || confirming || stopBtn == null;
            try {
                modal = TryResolveStopConfirmModal(cand, expectedId, res, ref pendingButtons, scanGeneric);
            } catch (Exception ex) {
                if (pendingButtons != null) break;
                res["error"] = "stop_lookup_failed";
                res["message"] = ex.Message;
                return res;
            }
            if (res.ContainsKey("error")) return res;
            if (IsCommandTimedOut()) break;
            if (!CheckStopConversation(cand.Doc, expectedId, res)) return res;
            if (IsCommandTimedOut()) break;
            if (modal) {
                clearSeen = false;
                if (!confirming) sw.Restart();
            } else if (!string.IsNullOrEmpty(lookupError)) {
                clearSeen = false;
                if (!clicked && !confirming) {
                    res["error"] = "stop_lookup_failed";
                    res["message"] = lookupError;
                    return res;
                }
            } else if (stopBtn == null) {
                // Allow the dialog time to enter the UIA tree after the composer is hidden.
                if (clearSeen && clicked && !attempted && !confirming) break;
                if (clearSeen || (!clicked && !confirming)) {
                    res["ok"] = true;
                    res["stopped"] = clicked || confirming;
                    return res;
                }
                clearSeen = true;
            } else {
                clearSeen = false;
                if (!confirming && (!clicked || (!retried && sw.ElapsedMilliseconds >= 450))) {
                    retried = clicked;
                    bool dispatch;
                    InvokeElDetailed(stopBtn, out dispatch);
                    attempted |= dispatch;
                    if (!clicked) sw.Restart();
                    clicked = true;
                }
            }
            if (sw.ElapsedMilliseconds >= (pendingButtons == null ? 1500 : 2500)) break;
            SleepGuardingCloak(150);
        }
        if (pendingButtons != null) {
            ModalBlocked(res, pendingButtons, true);
        } else if (IsCommandTimedOut()) {
            return CommandTimedOutResult("等待停止生成确认超时。", res);
        } else {
            res["error"] = attempted ? "stop_not_confirmed" : "stop_invoke_failed";
            res["message"] = attempted ? "点击停止按钮后生成仍未停止。" : "无法点击停止按钮。";
        }
        return res;
    }

    static Dictionary<string, object> CmdSetMode(DocCandidate cand, string rawMode) {
        string target = NormalizeUiMode(rawMode);
        var res = new Dictionary<string, object> { { "ok", false }, { "clicked", false }, { "target_mode", target }, { "ui_mode", "" } };
        if (target == "") {
            res["error"] = "invalid_mode";
            return res;
        }
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["error"] = "no_main_doc";
            return res;
        }
        var pre = InspectDoc(cand, false);
        if (ComposerBlocked(pre, res)) return res;
        res["ui_mode"] = pre["ui_mode"];
        string btnName;
        bool btnEnabled;
        var btn = FindUiModeButton(cand.Doc, target, out btnName, out btnEnabled);
        if (btn == null) {
            if (IsCommandTimedOut()) return CommandTimedOutResult("查找模式切换按钮超时。", res);
            res["error"] = "mode_button_not_found";
            return res;
        }
        res["button_name"] = btnName;
        if (IsButtonToggledOn(btn)) {
            res["ok"] = true;
            res["already_selected"] = true;
            res["ui_mode"] = target;
            res["current_model"] = pre["current_model"];
            return res;
        }
        res["already_selected"] = false;
        if (IsCommandTimedOut()) return CommandTimedOutResult("切换模式前超时。", res);
        if (btnEnabled) {
            bool clicked = ActivateUiMode(btn);
            res["clicked"] = clicked;
            bool retriedToggle = false;
            var sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < 2500 && !IsCommandTimedOut()) {
                SleepGuardingCloak(120);
                // Angular may replace both segments when the selection changes.
                btn = FindUiModeButton(cand.Doc, target, out btnName, out btnEnabled);
                if (IsButtonToggledOn(btn)) {
                    res["ok"] = true;
                    res["ui_mode"] = target;
                    return res;
                }
                if (!retriedToggle && btn != null && btnEnabled && sw.ElapsedMilliseconds >= 900 && !IsCommandTimedOut()) {
                    retriedToggle = true;
                    clicked |= ActivateUiMode(btn);
                    res["clicked"] = clicked;
                }
            }
            if (IsCommandTimedOut()) return CommandTimedOutResult("切换模式超时。", res);
        }
        res["error"] = "mode_select_failed";
        return res;
    }

    // After the soft timeout only use the existing element, never rediscover the menu.
    static void CollapseExistingControl(AutomationElement control) {
        try {
            object pat;
            if (control == null || !control.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) return;
            var ecp = (ExpandCollapsePattern)pat;
            var state = ecp.Current.ExpandCollapseState;
            if (state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded)
                ecp.Collapse();
        } catch {}
    }

    static Dictionary<string, object> CmdSetModel(DocCandidate cand, string rawModel) {
        var res = new Dictionary<string, object> { { "clicked", false } };
        string target = NormalizeModel(rawModel);
        if (string.IsNullOrEmpty(target)) {
            res["ok"] = false;
            res["error"] = "invalid_model";
            res["message"] = "不支持的 Gemini 模型为 " + (rawModel ?? "");
            return res;
        }
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["ok"] = false;
            res["error"] = "no_main_doc";
            res["message"] = "Gemini 主窗口尚未就绪。";
            return res;
        }

        var pre = InspectDoc(cand, false);
        if (ComposerBlocked(pre, res)) return res;

        string pickerName;
        var picker = FindModePickerButton(cand.Doc, out pickerName);
        if (picker == null) {
            if (IsCommandTimedOut()) return CommandTimedOutResult("查找模型选择按钮超时。", res);
            res["ok"] = false;
            res["error"] = "mode_picker_not_found";
            res["current_model"] = "";
            res["target_model"] = target;
            res["message"] = "未找到模型选择按钮。";
            return res;
        }

        string curModel = ParseModelFromLabel(pickerName);
        if (curModel == target) {
            res["ok"] = true;
            res["already_selected"] = true;
            res["current_model"] = curModel;
            res["target_model"] = target;
            res["picker_name"] = pickerName;
            return res;
        }

        bool pickerEnabled = false;
        try { pickerEnabled = picker.Current.IsEnabled; } catch {}
        if (!pickerEnabled) {
            res["ok"] = false;
            res["error"] = "model_select_failed";
            res["current_model"] = curModel;
            res["target_model"] = target;
            res["picker_name"] = pickerName;
            res["message"] = "模型选择按钮已禁用。";
            return res;
        }

        AutomationElement winRoot = null;
        if (cand.Hwnd != IntPtr.Zero) {
            try { winRoot = AutomationElement.FromHandle(cand.Hwnd); } catch {}
        }

        AutomationElement searchScope = winRoot ?? cand.Doc;
        if (IsCommandTimedOut()) return CommandTimedOutResult("展开模型选择菜单前超时。", res);
        bool switched = false;
        bool expanded = false;
        try {
            try {
                object pat;
                if (picker.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                    var ecp = (ExpandCollapsePattern)pat;
                    if (ecp.Current.ExpandCollapseState != ExpandCollapseState.Expanded) {
                        ecp.Expand();
                    }
                    expanded = true;
                }
            } catch {}
            if (!expanded && !IsCommandTimedOut()) {
                expanded = HasVisibleModelOverlay(cand.Doc) || HasVisibleModelOverlay(searchScope) || InvokeEl(picker);
            }
            ReleaseCloakFocusNow();
            if (!expanded) {
                if (IsCommandTimedOut()) return CommandTimedOutResult("展开模型选择菜单超时。", res);
                res["ok"] = false;
                res["error"] = "model_select_failed";
                res["current_model"] = curModel;
                res["target_model"] = target;
                res["picker_name"] = pickerName;
                res["message"] = "无法展开模型选择菜单。";
                return res;
            }

            var seenOptions = new List<string>();
            AutomationElement option = null;
            string optName = "";
            bool optEnabled = false;
            var openSw = Stopwatch.StartNew();
            while (openSw.ElapsedMilliseconds < 1500 && option == null && !IsCommandTimedOut()) {
                option = FindModelOptionDocFirst(cand.Doc, winRoot, target, seenOptions, out optName, out optEnabled,
                    allowPlainListFallback: openSw.ElapsedMilliseconds >= 350);
                if (option == null) SleepGuardingCloak(90);
            }

            if (IsCommandTimedOut() && option == null) return CommandTimedOutResult("等待模型菜单展开超时。", res);
            if (option == null) {
                res["ok"] = false;
                res["error"] = "model_option_not_found";
                res["current_model"] = curModel;
                res["target_model"] = target;
                res["picker_name"] = pickerName;
                res["seen_options"] = seenOptions;
                res["message"] = "模型菜单中未找到 " + target + "。";
                return res;
            }

            if (!optEnabled) {
                res["ok"] = false;
                res["error"] = "model_select_failed";
                res["current_model"] = curModel;
                res["target_model"] = target;
                res["option_name"] = optName;
                res["picker_name"] = pickerName;
                res["message"] = "模型 " + target + " 已禁用。";
                return res;
            }

            string[] activationPatterns = new string[] {
                "SelectionItemPattern.Select",
                "InvokePattern.Invoke",
                "TogglePattern.Toggle"
            };
            string usedMethod = "";
            string afterName = pickerName;
            string afterModel = curModel;

            bool clicked = false;
            foreach (string patName in activationPatterns) {
                if (IsCommandTimedOut()) break;
                if (!TryActivateOptionPatternDetailed(option, patName, ref clicked)) continue;
                usedMethod = patName;
                var patSw = Stopwatch.StartNew();
                while (patSw.ElapsedMilliseconds < 1000 && !IsCommandTimedOut()) {
                    SleepGuardingCloak(120);
                    afterName = ReadModePickerName(cand.Doc);
                    afterModel = ParseModelFromLabel(afterName);
                    if (afterModel == target) {
                        switched = true;
                        break;
                    }
                }
                if (switched || IsCommandTimedOut()) break;
                if (!IsModePickerExpanded(cand.Doc, picker, searchScope)) break;
                // Re-locate option before attempting next pattern while menu is still open
                var refreshed = FindModelOptionDocFirst(cand.Doc, winRoot, target, seenOptions, out optName, out optEnabled);
                if (refreshed == null || !optEnabled) break;
                option = refreshed;
            }

            if (!switched && !IsCommandTimedOut()) {
                var confirmSw = Stopwatch.StartNew();
                while (confirmSw.ElapsedMilliseconds < 1800 && !IsCommandTimedOut()) {
                    afterName = ReadModePickerName(cand.Doc);
                    afterModel = ParseModelFromLabel(afterName);
                    if (afterModel == target) {
                        switched = true;
                        break;
                    }
                    SleepGuardingCloak(150);
                }
            }

            res["clicked"] = clicked;
            if (!switched && IsCommandTimedOut()) return CommandTimedOutResult("切换模型超时。", res);
            res["ok"] = switched;
            res["already_selected"] = false;
            res["current_model"] = afterModel;
            res["target_model"] = target;
            res["picker_name"] = afterName;
            res["option_name"] = optName;
            res["method"] = usedMethod;
            if (!switched) {
                res["error"] = "model_select_failed";
                res["seen_options"] = seenOptions;
                res["message"] = "模型未能切换到 " + target + "，当前为 " + afterModel + "。";
            }
            return res;
        } finally {
            if (expanded) {
                if (IsCommandTimedOut()) {
                    CollapseExistingControl(picker);
                } else if (!switched || IsModePickerExpanded(cand.Doc, picker, searchScope)) {
                    TryCollapseModePicker(cand.Doc, picker, searchScope);
                }
            }
            ReleaseCloakFocusNow();
        }
    }

    static Dictionary<string, object> CmdSetFolder(DocCandidate cand, string rawCwd) {
        var res = new Dictionary<string, object>();
        string targetNorm = NormPath(rawCwd);
        if (string.IsNullOrEmpty(targetNorm)) {
            res["ok"] = false;
            res["error"] = "invalid_cwd";
            res["message"] = "缺少有效的工作目录路径。";
            return res;
        }
        if (cand == null || cand.Doc == null || cand.Score < 40) {
            res["ok"] = false;
            res["error"] = "no_main_doc";
            res["message"] = "Gemini 主窗口尚未就绪。";
            return res;
        }

        var pre = InspectDoc(cand, false);
        if (ComposerBlocked(pre, res)) return res;

        string chipName, chipClass;
        var chip = FindFolderChipButton(cand.Doc, out chipName, out chipClass);
        if (chip == null) {
            if (IsCommandTimedOut()) return CommandTimedOutResult("查找文件夹选择按钮超时。");
            res["ok"] = true;
            res["bound"] = false;
            res["reason"] = "folder_chip_not_found";
            return res;
        }
        bool chipEnabled = false;
        try { chipEnabled = chip.Current.IsEnabled; } catch {}
        if (!chipEnabled) {
            res["ok"] = true;
            res["bound"] = false;
            res["reason"] = "folder_chip_disabled";
            return res;
        }

        AutomationElement winRoot = null;
        if (cand.Hwnd != IntPtr.Zero) {
            try { winRoot = AutomationElement.FromHandle(cand.Hwnd); } catch {}
        }

        AutomationElement searchScope = winRoot ?? cand.Doc;
        if (IsCommandTimedOut()) return CommandTimedOutResult("展开文件夹列表前超时。");
        bool expanded = false;
        bool bound = false;
        try {
            try {
                object pat;
                if (chip.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                    var ecp = (ExpandCollapsePattern)pat;
                    if (ecp.Current.ExpandCollapseState != ExpandCollapseState.Expanded) {
                        ecp.Expand();
                    }
                    expanded = true;
                }
            } catch {}
            if (!expanded && !IsCommandTimedOut()) {
                expanded = FolderListOpen(cand.Doc, searchScope) || (!IsCommandTimedOut() && InvokeEl(chip));
            }
            ReleaseCloakFocusNow();
            if (!expanded) {
                if (IsCommandTimedOut()) return CommandTimedOutResult("展开文件夹列表超时。");
                res["ok"] = true;
                res["bound"] = false;
                res["reason"] = "folder_menu_open_failed";
                return res;
            }

            AutomationElement optionScope = cand.Doc;
            bool listFound = false;
            string optName = "", optLabel = "", optNorm = "";
            bool optSelected = false, optOffscreen = false;
            AutomationElement option = null;
            var openSw = Stopwatch.StartNew();
            while (openSw.ElapsedMilliseconds < 1500 && option == null && !IsCommandTimedOut()) {
                optionScope = cand.Doc;
                option = FindFolderOptionInScope(optionScope, targetNorm, out listFound,
                    out optName, out optLabel, out optNorm, out optSelected, out optOffscreen);
                if (option == null && !listFound && searchScope != cand.Doc) {
                    optionScope = searchScope;
                    option = FindFolderOptionInScope(optionScope, targetNorm, out listFound,
                        out optName, out optLabel, out optNorm, out optSelected, out optOffscreen);
                }
                if (option != null || (listFound && openSw.ElapsedMilliseconds >= 350)) break;
                SleepGuardingCloak(90);
            }
            if (IsCommandTimedOut() && option == null) return CommandTimedOutResult("等待文件夹列表展开超时。");
            if (option == null) {
                res["ok"] = true;
                res["bound"] = false;
                res["reason"] = listFound ? "folder_not_mounted" : "folder_menu_not_found";
                return res;
            }

            if (optSelected && HasFolderChipSelection(chipClass)) {
                bound = true;
                res["ok"] = true;
                res["bound"] = true;
                res["already_selected"] = true;
                res["folder_path"] = optNorm;
                res["option_name"] = optName;
                res["chip_name"] = chipName;
                return res;
            }

            if (optOffscreen) {
                try {
                    object scrollPat;
                    if (option.TryGetCurrentPattern(ScrollItemPattern.Pattern, out scrollPat)) {
                        ((ScrollItemPattern)scrollPat).ScrollIntoView();
                        SleepGuardingCloak(80);
                    }
                } catch {}
            }

            string expectedLabel = !string.IsNullOrEmpty(optLabel) ? optLabel
                : System.IO.Path.GetFileName(optNorm.TrimEnd('\\'));
            string usedMethod = "";
            string afterName = chipName, afterClass = chipClass;
            foreach (string patName in new[] { "InvokePattern.Invoke", "SelectionItemPattern.Select" }) {
                if (IsCommandTimedOut()) break;
                if (patName == "SelectionItemPattern.Select") {
                    // Invoke may replace the list item, even when its provider reports a failure.
                    if (!IsFolderChipExpanded(cand.Doc, chip, searchScope)) break;
                    string refreshedNorm, refreshedName;
                    option = FindFolderOptionInScope(optionScope, targetNorm, out listFound,
                        out refreshedName, out optLabel, out refreshedNorm, out optSelected, out optOffscreen);
                    if (option == null || refreshedNorm != optNorm || IsCommandTimedOut()) break;
                    optName = refreshedName;
                }
                if (!TryActivateOptionPattern(option, patName)) continue;
                usedMethod = patName;
                var patSw = Stopwatch.StartNew();
                while (patSw.ElapsedMilliseconds < 1500 && !IsCommandTimedOut()) {
                    SleepGuardingCloak(100);
                    chip = FindFolderChipButton(cand.Doc, out afterName, out afterClass) ?? chip;
                    bool selectedNow = HasFolderChipSelection(afterClass);
                    bool labelMatches = string.IsNullOrEmpty(expectedLabel)
                        || string.Equals(afterName, expectedLabel, StringComparison.OrdinalIgnoreCase);
                    if (selectedNow && labelMatches && !IsFolderChipExpanded(cand.Doc, chip, searchScope)) {
                        expanded = false;
                        bound = true;
                        break;
                    }
                }
                if (bound || IsCommandTimedOut()) break;
            }

            if (!bound && IsCommandTimedOut()) return CommandTimedOutResult("绑定已挂载文件夹超时。");
            res["ok"] = true;
            res["bound"] = bound;
            res["already_selected"] = false;
            res["folder_path"] = optNorm;
            res["option_name"] = optName;
            res["chip_name"] = afterName;
            res["method"] = usedMethod;
            if (!bound) res["reason"] = "folder_select_unconfirmed";
            return res;
        } finally {
            if (expanded) {
                if (IsCommandTimedOut()) CollapseExistingControl(chip);
                else TryCollapseFolderChip(cand.Doc, chip, searchScope);
            }
            ReleaseCloakFocusNow();
        }
    }

    static int Main(string[] args) {
        var sw = Stopwatch.StartNew();
        _cmdSw = sw;
        _cmdBudgetMs = 0;
        try {
            var filtered = new List<string>(args.Length);
            int idx = 0;
            while (idx < args.Length) {
                long parsedBudget;
                if (TryParseTimeoutFlag(args[idx], out parsedBudget)) {
                    if (parsedBudget > 0) _cmdBudgetMs = parsedBudget;
                    idx++;
                    continue;
                }
                break;
            }
            for (; idx < args.Length; idx++) filtered.Add(args[idx]);
            string cmd = filtered.Count > 0 ? filtered[0] : "";
            bool watchdog = cmd == "primary_cloak" && filtered.Count > 1 && filtered[1] == "watchdog";
            if (!watchdog && filtered.Count > 1) {
                int minFlagIdx = (cmd == "send" || cmd == "open_conv" || cmd == "set_model"
                        || cmd == "set_mode" || cmd == "set_folder")
                    ? 2
                    : (cmd == "primary_cloak" ? (filtered[1] == "end" ? 4 : 2) : 1);
                var cleaned = new List<string>(filtered.Count);
                for (int i = 0; i < filtered.Count; i++) {
                    long parsedBudget;
                    if (i >= minFlagIdx && TryParseTimeoutFlag(filtered[i], out parsedBudget)) {
                        if (parsedBudget > 0) _cmdBudgetMs = parsedBudget;
                        continue;
                    }
                    cleaned.Add(filtered[i]);
                }
                filtered = cleaned;
            }
            string[] cmdArgs = filtered.ToArray();
            // A detached watchdog may have no console handles.
            try {
                Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true });
            } catch (IOException) { Console.SetOut(TextWriter.Null); }
            if (!watchdog) {
                try {
                    Console.SetIn(new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false)));
                } catch (IOException) { Console.SetIn(TextReader.Null); }
            }
            if (cmdArgs.Length < 1) {
                Console.WriteLine("{\"ok\":false,\"error\":\"missing_command\"}");
                return 1;
            }
            EnableDpiAwareness();
            var result = RunCommand(cmdArgs, cmd, watchdog);
            result["elapsed_ms"] = sw.ElapsedMilliseconds;
            var ser = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
            Console.WriteLine(ser.Serialize(result));
            return 0;
        } catch (Exception ex) {
            var error = new Dictionary<string, object> {
                { "ok", false }, { "error", "uia_unhandled_exception" },
                { "exception_type", ex.GetType().Name }, { "message", ex.Message },
                { "elapsed_ms", sw.ElapsedMilliseconds }
            };
            try { Console.WriteLine(new JavaScriptSerializer().Serialize(error)); }
            catch (IOException) {}
            return 1;
        }
    }

    static Dictionary<string, object> RunCommand(string[] args, string cmd, bool watchdog) {
        Dictionary<string, object> result;
        if (watchdog) {
            uint ownerPid;
            if (args.Length >= 5 && uint.TryParse(args[2], out ownerPid) && ownerPid > 0) {
                string cloakJsonPath = args[3];
                int maxLeaseSec;
                if (!int.TryParse(args[4], out maxLeaseSec)) maxLeaseSec = 90;
                string expectedToken = args.Length > 5 ? args[5] : "";
                result = CmdPrimaryCloakWatchdog(ownerPid, cloakJsonPath, maxLeaseSec, expectedToken);
            } else {
                result = new Dictionary<string, object> { { "ok", false }, { "error", "invalid_cloak_args" } };
            }
        } else if (cmd == "find_primary_pids") {
            result = FindPrimaryProcs();
        } else {
            string arg1 = "";
            int pidStart = 1;
            if (cmd == "send" || cmd == "open_conv" || cmd == "set_model"
                || cmd == "set_mode" || cmd == "set_folder" || cmd == "primary_cloak") {
                arg1 = args.Length >= 2 ? args[1] : "";
                pidStart = cmd == "primary_cloak" && arg1 == "end" ? 4 : 2;
            }
            string expectedId = "";
            const string convFlag = "--conversation=";
            if ((cmd == "send" || cmd == "stop_gen") && pidStart < args.Length
                    && args[pidStart].StartsWith(convFlag, StringComparison.Ordinal)) {
                expectedId = args[pidStart++].Substring(convFlag.Length);
            }
            bool wasIconic = false;
            bool wasVisible = true;
            bool wasTopmost = false, restoreMaximized = false;
            long targetHwndVal = 0, origPrevHwnd = 0;
            if (cmd == "primary_cloak" && arg1 == "end") {
                while (pidStart < args.Length) {
                    string flag = args[pidStart].ToLowerInvariant();
                    if (flag == "--was-iconic") {
                        wasIconic = true;
                    } else if (flag == "--was-hidden") {
                        wasVisible = false;
                    } else if (flag.StartsWith("--hwnd=")) {
                        long.TryParse(flag.Substring(flag.IndexOf('=') + 1), out targetHwndVal);
                    } else if (!ParsePlacementFlag(flag, ref wasTopmost, ref restoreMaximized, ref origPrevHwnd)) {
                        break;
                    }
                    pidStart++;
                }
            }
            var pids = new HashSet<uint>();
            for (int i = pidStart; i < args.Length; i++) {
                uint p;
                if (uint.TryParse(args[i], out p) && p > 0) pids.Add(p);
            }

            if (cmd == "primary_cloak") {
                long origEx, prev;
                if (arg1 == "begin") {
                    result = CmdPrimaryCloak(arg1, pids, 0, IntPtr.Zero);
                } else if (arg1 == "end" && args.Length >= 4 && long.TryParse(args[2], out origEx) && long.TryParse(args[3], out prev)) {
                    result = CmdPrimaryCloak(arg1, pids, origEx, new IntPtr(prev), wasIconic,
                        targetHwndVal > 0 ? new IntPtr(targetHwndVal) : IntPtr.Zero, wasVisible,
                        wasTopmost, restoreMaximized, origPrevHwnd > 0 ? new IntPtr(origPrevHwnd) : IntPtr.Zero);
                } else {
                    result = new Dictionary<string, object> { { "ok", false }, { "error", "invalid_cloak_args" } };
                }
            } else {
                string sendPayload = null;
                if (cmd == "send" && arg1 == "-") {
                    if (!TryReadBoundedStdin(MAX_SEND_STDIN_CHARS, out sendPayload)) {
                        return new Dictionary<string, object> {
                            { "ok", false },
                            { "error", "payload_too_large" },
                            { "message", "通过 stdin 发送的提示词超过最大长度限制。" }
                        };
                    }
                }
                if (IsCommandTimedOut()) return BeforeDispatchTimeout(cmd, "等待界面自动化助手响应超时。");
                IntPtr primaryHwnd;
                List<DocCandidate> docCandidates = null;
                var cand = cmd == "diagnose_uia"
                    ? FindMainDocWithCandidates(pids, out primaryHwnd, out docCandidates, stopOnBestVisible: false)
                    : FindMainDoc(pids, out primaryHwnd);
                if (IsCommandTimedOut()) return BeforeDispatchTimeout(cmd, "查找 Gemini 主窗口超时。");
                if (cmd == "diagnose_uia") {
                    // Strictly read-only: never alters focus, cloak, foreground lock, or UI state.
                    return CmdDiagnoseUia(cand, docCandidates, primaryHwnd);
                }
                IntPtr prevFg = GetForegroundWindow();
                uint prevFgPid = GetWindowPid(prevFg);
                bool wasCloaked = IsCloakedPrimaryWindow(primaryHwnd);
                bool isMutating = (cmd == "send" || cmd == "new_chat" || cmd == "open_conv" || cmd == "collapse_sidebar" || cmd == "stop_gen"
                    || cmd == "set_model" || cmd == "set_mode" || cmd == "set_folder");
                if (wasCloaked && isMutating) {
                    _cloakHwnd = primaryHwnd;
                    _cloakPrevFg = prevFg;
                    _cloakPids = pids;
                }
                bool fgLocked = false;
                if (wasCloaked && isMutating && prevFg != IntPtr.Zero && prevFgPid != 0 && !pids.Contains(prevFgPid)) {
                    fgLocked = LockSetForegroundWindow(LSFW_LOCK);
                    AllowSetForegroundWindow(prevFgPid);
                }
                _cloakFgLocked = fgLocked;
                try {
                    if (cmd == "inspect" || cmd == "poll") {
                        result = InspectDoc(cand, cmd == "poll", primaryHwnd);
                    } else if (cmd == "send") {
                        string payload = (arg1 == "-") ? sendPayload : DecodeB64(arg1);
                        result = CmdSend(cand, payload, expectedId);
                    } else if (cmd == "new_chat") {
                        result = CmdNewChat(cand);
                    } else if (cmd == "open_conv") {
                        result = CmdOpenConv(cand, DecodeB64(arg1));
                    } else if (cmd == "collapse_sidebar") {
                        result = CmdCollapseSidebar(cand);
                    } else if (cmd == "stop_gen") {
                        result = CmdStopGen(cand, expectedId);
                    } else if (cmd == "set_model") {
                        result = CmdSetModel(cand, arg1);
                    } else if (cmd == "set_mode") {
                        result = CmdSetMode(cand, arg1);
                    } else if (cmd == "set_folder") {
                        result = CmdSetFolder(cand, DecodeB64(arg1));
                    } else {
                        result = new Dictionary<string, object> { { "ok", false }, { "error", "unknown_command" } };
                    }
                } finally {
                    IntPtr effectivePrevFg = _cloakPrevFg != IntPtr.Zero ? _cloakPrevFg : prevFg;
                    _cloakFgLocked = false;
                    _cloakHwnd = IntPtr.Zero;
                    _cloakPrevFg = IntPtr.Zero;
                    _cloakPids = null;
                    if (fgLocked) LockSetForegroundWindow(LSFW_UNLOCK);
                    if (wasCloaked && isMutating) GuardCloakAfterAction(primaryHwnd, effectivePrevFg, pids);
                }
            }
        }
        return result;
    }
}
