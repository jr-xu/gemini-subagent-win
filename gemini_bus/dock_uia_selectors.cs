using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Automation;

partial class GeminiDockUiaHelper {
    static readonly string[] SEND_NAMES = new string[] {
        "发送", "提交", "发送消息", "发送提示",
        "Send", "Submit", "Send message", "Send prompt"
    };
    static readonly string[] STOP_EXACT_OR_SUB = new string[] {
        "停止回答", "停止生成", "Stop response", "Stop generating"
    };
    static readonly string[] DIALOG_MARKERS = {
        "mat-mdc-dialog", "mat-dialog", "cdk-overlay-pane", "modal-dialog", "dialog-container",
        "confirm-dialog", "alertdialog", "stop-dialog", "cancel-dialog", "stop-confirm", "cancel-confirm"
    };
    static readonly string[] STOP_CONFIRM_NAMES = {
        "停止", "停止生成", "停止回答", "停止任务", "取消任务", "取消生成", "确认停止", "确认取消", "结束任务",
        "Stop", "Stop generating", "Stop response", "Stop task", "Cancel task", "Cancel generation",
        "Confirm stop", "Yes, stop", "End task"
    };
    static readonly string[] STOP_CONFIRM_MARKERS = { "confirm-stop", "stop-confirm", "cancel-confirm", "dialog-confirm" };
    static readonly string[] STOP_CONTEXT_MARKERS = { "confirm-stop", "stop-confirm", "cancel-confirm" };
    static readonly string[] CONFIRM_NAMES = { "确认", "确定", "Confirm" };
    static readonly string[] KEEP_RUNNING_NAMES = {
        "继续", "继续生成", "继续运行", "返回", "保留", "取消", "关闭", "Continue", "Keep going",
        "Keep running", "Resume", "Cancel", "Close", "Dismiss", "No"
    };
    static readonly string[] PERMISSION_MARKERS = {
        "approval", "permission", "consent", "tool-call", "tool-confirm", "command-confirm", "action-card",
        "grant-folder", "folder-grant", "folder-access", "grant-access", "tool-approve", "approve-tool"
    };
    static readonly string[] CHROME_BUTTONS = {
        "Minimize", "Maximize", "Restore", "最小化", "最大化", "还原"
    };
    static readonly string[] NEW_CHAT_NAMES = new string[] {
        "发起新对话", "新对话", "New chat", "Start a new chat"
    };
    static readonly string[] EXPAND_SIDEBAR_NAMES = new string[] {
        "展开边栏", "打开边栏", "显示边栏", "展开侧边栏", "Open sidebar", "Expand menu", "Expand sidebar", "Show sidebar"
    };
    static readonly string[] TOGGLE_SIDEBAR_NAMES = new string[] {
        "主菜单", "Main menu"
    };
    static readonly string[] COLLAPSE_SIDEBAR_NAMES = new string[] {
        "关闭边栏", "收起边栏", "隐藏边栏", "收起侧边栏",
        "Close sidebar", "Collapse menu", "Collapse sidebar", "Hide sidebar"
    };
    static readonly string[] LOGIN_NAMES = new string[] {
        "登录", "使用 Google 账号登录", "Sign in", "Log in", "Sign in with Google"
    };
    static readonly string[] LOGIN_MARKERS = new string[] {
        "sign-in-button", "signin-button", "login-button", "google-sign-in", "google-signin", "gb_signin"
    };
    static readonly string[] APPROVAL_NAMES = new string[] {
        "允许", "始终允许", "允许一次", "仅允许一次", "允许访问", "授予权限", "授予访问权限",
        "批准", "始终批准", "批准一次", "同意", "同意并继续", "确认运行", "确认执行", "运行命令",
        "Allow", "Allow once", "Allow this time", "Allow for this session", "Always allow", "Allow always",
        "Allow access", "Grant access", "Grant permission", "Approve", "Approve once", "Always approve",
        "Confirm and run", "Run command", "Run tool"
    };
    static readonly string[] HIGH_CONF_APPROVAL_NAMES = new string[] {
        "始终允许", "允许一次", "仅允许一次", "允许访问", "授予权限", "授予访问权限",
        "始终批准", "批准一次", "同意并继续", "确认运行", "确认执行", "运行命令",
        "Allow once", "Allow this time", "Allow for this session", "Always allow", "Allow always",
        "Allow access", "Grant access", "Grant permission", "Approve once", "Always approve",
        "Confirm and run", "Run command", "Run tool"
    };
    static readonly string[] DENY_NAMES = new string[] {
        "拒绝", "不允许", "拒绝并继续", "取消", "跳过", "Deny", "Reject", "Decline", "Don't allow", "Cancel", "Skip"
    };
    static readonly string[] STRONG_DENY_NAMES = new string[] {
        "拒绝", "不允许", "拒绝并继续", "跳过", "Deny", "Reject", "Decline", "Don't allow", "Skip"
    };
    static readonly string[] APPROVAL_CONTAINER_MARKERS = new string[] {
        "permission", "approval", "confirm", "tool-call", "tool-confirmation",
        "command-confirmation", "action-card", "consent"
    };
    static readonly string[] APPROVAL_BUTTON_MARKERS = new string[] {
        "approve-button", "allow-button", "permission-allow", "confirm-tool", "tool-approve"
    };
    static readonly string[] DENY_BUTTON_MARKERS = new string[] {
        "deny-button", "reject-button", "decline-button", "permission-deny", "tool-deny", "tool-reject"
    };
    static readonly string[] STOP_CONTROL_MARKERS = new string[] {
        "stop-button", "stop-icon", "stop-generating", "stop-response"
    };
    static readonly string[] PROSE_MARKERS = new string[] {
        "markdown-main-panel", "markdown", "user-query", "query-content", "query-text"
    };
    static readonly string[] USER_QUERY_MARKERS = new string[] {
        "user-query", "query-content", "query-text"
    };
    static readonly string[] SIDEBAR_TOGGLE_MARKERS = new string[] {
        "sidenav-menu-button", "side-nav-menu-button", "main-menu-button", "sidenav-toggle"
    };
    static readonly string[] NEW_CHAT_MARKERS = new string[] {
        "new-chat-button", "new-chat"
    };
    static readonly string[] ACCOUNT_MARKERS = new string[] {
        "gb_account", "account-button", "google-account"
    };
    static readonly string[] RESPONSE_ACTION_MARKERS = new string[] {
        "thumb-up", "thumb-down", "good-response", "bad-response", "regenerate-button", "redo-button"
    };
    static readonly string[] TASK_MODE_NAMES = { "任务", "Task", "Tasks" };
    static readonly string[] CHAT_MODE_NAMES = { "对话", "Chat" };
    static readonly string[] RESPONSE_ACTION_NAMES = new string[] {
        "答得好", "答得不好", "重做",
        "Good response", "Bad response", "Redo"
    };
    static readonly string[] MODE_PICKER_NAMES = new string[] {
        "模式选择器", "mode picker"
    };
    static readonly string[] MODE_PICKER_MARKERS = new string[] {
        "input-area-switch", "mode-picker", "model-picker", "model-selector"
    };
    static readonly string[] SIDEBAR_MARKERS = {
        "sidenav", "side-nav", "conversations-list", "conversation-items", "bard-sidenav",
        "side-navigation", "mat-drawer", "nav-item"
    };
    static readonly string[] SIDEBAR_SHELL_EXCLUSIONS = {
        "theme-host", "chat-app", "main-content",
        "mat-drawer-container", "mat-drawer-content",
        "mat-sidenav-container", "mat-sidenav-content",
        "bard-sidenav-container", "bard-sidenav-content"
    };
    static readonly string[] MESSAGE_MARKERS = {
        "markdown-main-panel", "markdown", "message-content", "model-response", "user-query",
        "query-content", "query-text", "response-container", "response-content"
    };
    static readonly string[] CHAT_MARKERS = { "chat-window", "conversation-container" };
    static readonly string[] INPUT_MARKERS = { "input-area", "composer" };
    static readonly string[] MODEL_OVERLAY_MARKERS = { "gds-mode-switch-menu" };
    static readonly string[] MODEL_MENU_MARKERS = {
        "cdk-overlay", "mat-mdc-menu", "mat-menu", "menu-panel", "gds-mode-switch-menu",
        "overlay", "menu", "dropdown", "popover", "listbox"
    };

    static readonly Regex RE_MODEL_NEON = new Regex(@"(?<![A-Za-z0-9_-])neon(?![A-Za-z0-9_-])", RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_MODEL_CARBON = new Regex(@"(?<![A-Za-z0-9_-])carbon(?![A-Za-z0-9_-])", RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_MODEL_HELIUM = new Regex(@"(?<![A-Za-z0-9_-])helium(?![A-Za-z0-9_-])", RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_MODEL_AUTO = new Regex(@"(?<![A-Za-z0-9_-])auto(?![A-Za-z0-9_-])", RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_MODEL_AUTO_ZH = new Regex(
        @"(?<![A-Za-z0-9_\-\u4E00-\u9FFF])(?:自动(?:模式|选择|模型|路由|切换|匹配)?|自動(?:模式|選擇|模型|路由|切換|匹配)?)(?![A-Za-z0-9_\-\u4E00-\u9FFF])",
        RegexOptions.Compiled);
    static readonly Regex RE_STOP_MODAL_CONTEXT = new Regex(
        "停止|取消生成|取消任务|结束任务|\\bstop\\b|cancel (generation|task)|end task",
        RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_MINI_TITLE = new Regex(
        @"^(?:Google\s+)?Gemini\s+Mini(?:bar|window)?\b|^Mini\b",
        RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_ACCOUNTS_LOGIN_PATH = new Regex(
        @"^/(?:v3/signin|servicelogin|interactivelogin|accountchooser|signin|login|o/oauth2/(?:v2/)?auth)(?:/|$)",
        RegexOptions.IgnoreCase | RegexOptions.Compiled);
    static readonly Regex RE_URI_SCHEME_PREFIX = new Regex(@"^([A-Za-z][A-Za-z0-9+.-]*):", RegexOptions.Compiled);
    static readonly Regex RE_FOLDER_OPTION_PATH = new Regex(
        @"(?:^|\s)(?=([A-Za-z]:[\\/][^\r\n]*|\\\\[^\\\s\r\n]+\\[^\r\n]*))",
        RegexOptions.Compiled);

    static readonly HashSet<string> RESERVED_CONV_SEGMENTS = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "about", "account", "accounts", "advanced", "auth", "billing", "download", "downloads",
        "explore", "extensions", "faq", "feedback", "gems", "help", "login", "logout", "mini",
        "mystuff", "new", "plan", "plans", "privacy", "saved-info", "search", "settings",
        "share", "shared", "signin", "subscriptions", "support", "terms", "updates", "upgrade"
    };

    static string CleanText(string raw) {
        if (string.IsNullOrEmpty(raw)) return "";
        string s = raw.Replace("\uFFFC", "").Replace("\r\n", "\n").Replace("\r", "\n");
        return s.Trim();
    }

    static string CleanInputText(string raw) {
        if (string.IsNullOrEmpty(raw)) return "";
        return CleanText(raw).Replace("\u200B", "").Replace("\uFEFF", "").Trim();
    }

    static string RedactNamePreview(string raw, bool redactContent) {
        if (redactContent) return "[redacted]";
        string cleaned = CleanInputText(raw);
        if (cleaned.Length == 0) return "";
        cleaned = Regex.Replace(cleaned, @"\s+", " ").Trim();
        if (cleaned.Length <= 40) return cleaned;
        return cleaned.Substring(0, 37) + "...";
    }

    static string TruncateMeta(string raw, int maxLen) {
        if (string.IsNullOrEmpty(raw)) return "";
        string s = raw.Trim();
        if (s.Length <= maxLen) return s;
        return s.Substring(0, Math.Max(0, maxLen - 3)) + "...";
    }

    static bool IsReservedConvSegment(string segment) {
        return RESERVED_CONV_SEGMENTS.Contains(segment);
    }

    static bool TryGeminiUri(string url, out Uri uri) {
        return Uri.TryCreate((url ?? "").Trim(), UriKind.Absolute, out uri)
            && string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)
            && string.Equals(uri.Host, "gemini.google.com", StringComparison.OrdinalIgnoreCase)
            && uri.IsDefaultPort && string.IsNullOrEmpty(uri.UserInfo);
    }

    static bool IsGeminiAppUrl(string url) {
        Uri uri;
        return TryGeminiUri(url, out uri)
            && Regex.IsMatch(uri.AbsolutePath, @"^(?:/u/\d+)?/app(?:/|$)", RegexOptions.IgnoreCase);
    }

    static bool IsBareAppUrl(string url) {
        Uri uri;
        return TryGeminiUri(url, out uri)
            && Regex.IsMatch(uri.AbsolutePath, @"^(?:/u/\d+)?/app/?$", RegexOptions.IgnoreCase);
    }

    static string ExtractConvId(string url) {
        Uri uri;
        if (!TryGeminiUri(url, out uri)) return "";
        var m = Regex.Match(uri.AbsolutePath, @"^(?:/u/\d+)?/app/([A-Za-z0-9_-]+)/?$", RegexOptions.IgnoreCase);
        return m.Success && !IsReservedConvSegment(m.Groups[1].Value) ? m.Groups[1].Value : "";
    }

    static bool IsMiniUrl(string url) {
        Uri uri;
        if (!Uri.TryCreate((url ?? "").Trim(), UriKind.Absolute, out uri)) return false;
        if (string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)
                && string.Equals(uri.Host, "gemini.google.com", StringComparison.OrdinalIgnoreCase)
                && uri.IsDefaultPort && string.IsNullOrEmpty(uri.UserInfo)) {
            return Regex.IsMatch(uri.AbsolutePath, @"^(?:/u/\d+)?(?:/app)?/mini(?:/|$)", RegexOptions.IgnoreCase);
        }
        if (string.Equals(uri.Scheme, "app", StringComparison.OrdinalIgnoreCase)) {
            return Regex.IsMatch(uri.AbsolutePath, @"(?:^|/)mini(?:\.html)?(?:/|$)", RegexOptions.IgnoreCase);
        }
        return false;
    }

    static bool IsAccountsLoginUrl(string url) {
        Uri uri;
        if (!Uri.TryCreate((url ?? "").Trim(), UriKind.Absolute, out uri)) return false;
        if (!string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)
                || !string.Equals(uri.Host, "accounts.google.com", StringComparison.OrdinalIgnoreCase)
                || !uri.IsDefaultPort || !string.IsNullOrEmpty(uri.UserInfo)) return false;
        return RE_ACCOUNTS_LOGIN_PATH.IsMatch(uri.AbsolutePath);
    }

    static bool IsSignOutOptionsUrl(string url) {
        Uri uri;
        if (!Uri.TryCreate((url ?? "").Trim(), UriKind.Absolute, out uri)) return false;
        return string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)
            && string.Equals(uri.Host, "accounts.google.com", StringComparison.OrdinalIgnoreCase)
            && uri.IsDefaultPort && string.IsNullOrEmpty(uri.UserInfo)
            && Regex.IsMatch(uri.AbsolutePath, @"^/signoutoptions(?:/|$)", RegexOptions.IgnoreCase);
    }

    static bool IsLoginUrl(string url) {
        if (IsAccountsLoginUrl(url)) return true;
        Uri uri;
        return TryGeminiUri(url, out uri)
            && Regex.IsMatch(uri.AbsolutePath, @"^(?:/u/\d+)?/(?:signin|login)(?:/|$)", RegexOptions.IgnoreCase);
    }

    static bool HasControlChars(string s) {
        for (int i = 0; i < s.Length; i++) {
            char ch = s[i];
            if (ch < 0x20 || ch == 0x7F) return true;
        }
        return false;
    }

    static string RedactUrl(string url) {
        string trimmed = (url ?? "").Trim();
        if (trimmed.Length == 0) return "";
        Uri uri;
        if (Uri.TryCreate(trimmed, UriKind.Absolute, out uri)) {
            string scheme = uri.Scheme.ToLowerInvariant();
            if (HasControlChars(trimmed)) return scheme + "://<redacted>";
            if (scheme == "https" || scheme == "http") {
                if (string.IsNullOrEmpty(uri.Host) || !uri.AbsolutePath.StartsWith("/", StringComparison.Ordinal))
                    return scheme + "://<redacted>";
                string authority = uri.IsDefaultPort ? uri.Host : (uri.Host + ":" + uri.Port);
                return scheme + "://" + authority + uri.AbsolutePath;
            }
            if (scheme == "app") {
                if (string.IsNullOrEmpty(uri.Host) || !uri.AbsolutePath.StartsWith("/", StringComparison.Ordinal))
                    return "app://<redacted>";
                return "app://" + uri.Host + uri.AbsolutePath;
            }
            return scheme + "://<redacted>";
        }
        Match schemeMatch = RE_URI_SCHEME_PREFIX.Match(trimmed);
        if (schemeMatch.Success) {
            return schemeMatch.Groups[1].Value.ToLowerInvariant() + "://<redacted>";
        }
        return "<invalid-url>";
    }

    static string ClassifyDocUrl(string url) {
        string trimmed = (url ?? "").Trim();
        if (trimmed.Length == 0) return "empty";
        if (IsMiniUrl(trimmed)) return "mini";
        if (IsBareAppUrl(trimmed)) return "gemini_app_bare";
        if (IsGeminiAppUrl(trimmed)) return "gemini_app";
        Uri uri;
        if (TryGeminiUri(trimmed, out uri)) return "gemini_other";
        if (IsAccountsLoginUrl(trimmed)) return "accounts_login";
        if (IsSignOutOptionsUrl(trimmed)) return "accounts_signout";
        if (Uri.TryCreate(trimmed, UriKind.Absolute, out uri)) {
            if (string.Equals(uri.Scheme, "https", StringComparison.OrdinalIgnoreCase)) {
                if (string.Equals(uri.Host, "accounts.google.com", StringComparison.OrdinalIgnoreCase)) return "accounts_other";
                return "https_other";
            }
            if (string.Equals(uri.Scheme, "app", StringComparison.OrdinalIgnoreCase)
                    && trimmed.StartsWith("app://bundle/", StringComparison.OrdinalIgnoreCase)) return "app_bundle";
        }
        return "other";
    }

    static bool HasValidBounds(System.Windows.Rect rect) {
        return !rect.IsEmpty && !double.IsNaN(rect.Width) && !double.IsNaN(rect.Height)
            && !double.IsInfinity(rect.Width) && !double.IsInfinity(rect.Height)
            && rect.Width > 0 && rect.Height > 0;
    }

    static bool HasNonEmptyBounds(AutomationElement el) {
        if (el == null) return false;
        try { return HasValidBounds(el.Current.BoundingRectangle); }
        catch { return false; }
    }

    static bool TryReadValue(AutomationElement el, out string value) {
        value = "";
        if (el == null) return false;
        try {
            object pat;
            if (!el.TryGetCurrentPattern(ValuePattern.Pattern, out pat)) return false;
            value = ((ValuePattern)pat).Current.Value ?? "";
            return true;
        } catch { return false; }
    }

    static string TryValue(AutomationElement el) {
        string value;
        TryReadValue(el, out value);
        return value;
    }

    static bool CachedEnabled(AutomationElement el) {
        try { return el.Cached.IsEnabled; } catch { return false; }
    }

    static bool CachedOffscreen(AutomationElement el) {
        try { return el.Cached.IsOffscreen; } catch { return true; }
    }

    static string CachedValue(AutomationElement el) {
        if (el == null) return "";
        try {
            object pat;
            if (!el.TryGetCachedPattern(ValuePattern.Pattern, out pat)) return "";
            return ((ValuePattern)pat).Cached.Value ?? "";
        } catch (ElementNotAvailableException) { return ""; }
        catch (InvalidOperationException) { return ""; }
        catch (COMException) { return ""; }
    }

    static bool TryReadText(AutomationElement el, int maxChars, out string text, out string uiaError) {
        text = "";
        uiaError = "";
        if (el == null) return true;
        try {
            object pat;
            if (!el.TryGetCurrentPattern(TextPattern.Pattern, out pat)) return true;
            text = ((TextPattern)pat).DocumentRange.GetText(maxChars + 1) ?? "";
            return true;
        } catch (ElementNotAvailableException ex) {
            uiaError = ex.Message;
            return false;
        } catch (InvalidOperationException ex) {
            uiaError = ex.Message;
            return false;
        } catch (COMException ex) {
            uiaError = ex.Message;
            return false;
        }
    }

    static string SafeProp(AutomationElement el, AutomationProperty prop) {
        if (el == null) return "";
        try {
            object v = el.GetCurrentPropertyValue(prop, true);
            if (v == null || v == AutomationElement.NotSupported) return "";
            return v.ToString();
        } catch { return ""; }
    }

    static bool InvokeElDetailed(AutomationElement el, out bool attempted) {
        attempted = false;
        if (el == null) return false;
        object pat;
        try {
            if (!el.TryGetCurrentPattern(InvokePattern.Pattern, out pat)) return false;
        } catch {
            return false;
        }
        attempted = true;
        try {
            ((InvokePattern)pat).Invoke();
            ReleaseCloakFocusNow();
            return true;
        } catch {
            ReleaseCloakFocusNow();
            return false;
        }
    }

    static bool InvokeEl(AutomationElement el) {
        bool attempted;
        return InvokeElDetailed(el, out attempted);
    }

    static CacheRequest MakeCtrlCache() {
        var cr = new CacheRequest();
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.AutomationIdProperty);
        cr.Add(AutomationElement.ClassNameProperty);
        cr.Add(AutomationElement.IsEnabledProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.Add(ValuePattern.Pattern);
        cr.Add(ValuePattern.ValueProperty);
        cr.TreeScope = TreeScope.Element;
        return cr;
    }

    static CacheRequest MakeButtonCache(bool lightweight = false) {
        var cr = new CacheRequest();
        if (lightweight) cr.AutomationElementMode = AutomationElementMode.None;
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.AutomationIdProperty);
        cr.Add(AutomationElement.ClassNameProperty);
        cr.Add(AutomationElement.IsEnabledProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.TreeScope = TreeScope.Element;
        return cr;
    }

    static bool MatchesAnyExact(string s, string[] arr) {
        if (string.IsNullOrEmpty(s)) return false;
        string t = s.Trim();
        foreach (var a in arr) {
            if (string.Equals(t, a, StringComparison.OrdinalIgnoreCase)) return true;
        }
        return false;
    }

    static bool MatchesAnySub(string s, string[] arr) {
        if (string.IsNullOrEmpty(s)) return false;
        foreach (var a in arr) {
            if (s.IndexOf(a, StringComparison.OrdinalIgnoreCase) >= 0) return true;
        }
        return false;
    }

    static IEnumerable<AutomationElement> Ancestors(AutomationElement el, AutomationElement doc) {
        if (el == null) yield break;
        var cr = new CacheRequest();
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.AutomationIdProperty);
        cr.Add(AutomationElement.ClassNameProperty);
        for (int i = 0; i < 30; i++) {
            AutomationElement parent = null;
            try {
                parent = TreeWalker.RawViewWalker.GetParent(el, cr);
                if (parent == null || (doc != null && Automation.Compare(parent, doc))
                        || parent.Cached.ControlType == ControlType.Document) parent = null;
            } catch (ElementNotAvailableException) {
                parent = null;
            } catch (InvalidOperationException) {
                parent = null;
            } catch (COMException) {
                parent = null;
            }
            if (parent == null) yield break;
            el = parent;
            yield return el;
        }
    }

    static bool HasMarker(AutomationElement el, string[] markers) {
        if (el == null) return false;
        try {
            return MatchesAnySub(el.Cached.ClassName, markers) || MatchesAnySub(el.Cached.AutomationId, markers);
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
    }

    static bool IsMessageContent(AutomationElement el) {
        if (el == null) return false;
        try {
            string id = el.Cached.AutomationId ?? "";
            return id.StartsWith("model-response-message-content", StringComparison.OrdinalIgnoreCase)
                || id.StartsWith("user-query", StringComparison.OrdinalIgnoreCase)
                || id.StartsWith("message-content", StringComparison.OrdinalIgnoreCase)
                || MatchesAnySub(el.Cached.ClassName, MESSAGE_MARKERS);
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
    }

    static bool IsUserQueryClassOrId(string cls, string aid) {
        string id = aid ?? "";
        return id.StartsWith("user-query", StringComparison.OrdinalIgnoreCase)
            || MatchesAnySub(cls, USER_QUERY_MARKERS);
    }

    static bool IsProseClassOrId(string cls, string aid) {
        string id = aid ?? "";
        return id.StartsWith("model-response-message-content", StringComparison.OrdinalIgnoreCase)
            || id.StartsWith("user-query", StringComparison.OrdinalIgnoreCase)
            || id.StartsWith("message-content", StringComparison.OrdinalIgnoreCase)
            || MatchesAnySub(cls, PROSE_MARKERS);
    }

    static bool CheckApprovalAncestorExcluded(string cls, string aid, ref bool inApprovalContainer) {
        if (IsSidebarClassOrId(cls, aid) || IsUserQueryClassOrId(cls, aid)) return true;
        if (MatchesAnySub(cls, APPROVAL_CONTAINER_MARKERS) || MatchesAnySub(aid, APPROVAL_CONTAINER_MARKERS)) {
            inApprovalContainer = true;
            return false;
        }
        return !inApprovalContainer && IsProseClassOrId(cls, aid);
    }

    static bool IsExcludedApprovalAncestorChain(string[] classes, string[] ids) {
        bool inApprovalContainer = false;
        int len = Math.Min(classes != null ? classes.Length : 0, ids != null ? ids.Length : 0);
        for (int i = 0; i < len; i++) {
            if (CheckApprovalAncestorExcluded(classes[i], ids[i], ref inApprovalContainer)) return true;
        }
        return false;
    }

    static bool TryCheckApprovalElementExcluded(AutomationElement el, ref bool inApprovalContainer) {
        if (el == null) return false;
        try {
            return CheckApprovalAncestorExcluded(el.Cached.ClassName, el.Cached.AutomationId, ref inApprovalContainer);
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
    }

    static bool IsInsideMessageContent(AutomationElement el, AutomationElement doc) {
        foreach (var parent in Ancestors(el, doc)) {
            if (IsMessageContent(parent)) return true;
        }
        return false;
    }

    static bool HasAnyExactToken(string cls, string[] tokens) {
        if (string.IsNullOrEmpty(cls)) return false;
        foreach (var raw in cls.Split((char[])null, StringSplitOptions.RemoveEmptyEntries)) {
            foreach (var tok in tokens) {
                if (string.Equals(raw, tok, StringComparison.OrdinalIgnoreCase)) return true;
            }
        }
        return false;
    }

    static bool IsQuillBlankClass(string cls) {
        return HasAnyExactToken(cls, new string[] { "ql-editor" })
            && HasAnyExactToken(cls, new string[] { "ql-blank" });
    }

    static bool IsQuillBlankEditor(AutomationElement el) {
        if (el == null) return false;
        try {
            return IsQuillBlankClass(el.Current.ClassName);
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
    }

    static bool IsSidebarToken(string token) {
        if (string.IsNullOrEmpty(token)) return false;
        if (token.EndsWith("-enabled", StringComparison.OrdinalIgnoreCase)
                || token.EndsWith("-disabled", StringComparison.OrdinalIgnoreCase)
                || token.IndexOf("-migration", StringComparison.OrdinalIgnoreCase) >= 0
                || token.StartsWith("chat-app-", StringComparison.OrdinalIgnoreCase)
                || token.EndsWith("drawer-container", StringComparison.OrdinalIgnoreCase)
                || token.EndsWith("drawer-content", StringComparison.OrdinalIgnoreCase)
                || token.EndsWith("sidenav-container", StringComparison.OrdinalIgnoreCase)
                || token.EndsWith("sidenav-content", StringComparison.OrdinalIgnoreCase)) {
            return false;
        }
        foreach (var marker in SIDEBAR_MARKERS) {
            if (token.IndexOf(marker, StringComparison.OrdinalIgnoreCase) >= 0) return true;
        }
        return false;
    }

    static bool IsSidebarClassOrId(string cls, string aid) {
        if (string.Equals((aid ?? "").Trim(), "app-root", StringComparison.OrdinalIgnoreCase)) return false;
        if (HasAnyExactToken(cls, SIDEBAR_SHELL_EXCLUSIONS)) return false;
        if (!string.IsNullOrEmpty(aid) && IsSidebarToken(aid.Trim())) return true;
        if (string.IsNullOrEmpty(cls)) return false;
        foreach (var token in cls.Split((char[])null, StringSplitOptions.RemoveEmptyEntries)) {
            if (IsSidebarToken(token)) return true;
        }
        return false;
    }

    static bool IsSidebarElement(AutomationElement el) {
        if (el == null) return false;
        try {
            return IsSidebarClassOrId(el.Cached.ClassName, el.Cached.AutomationId);
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
    }

    static bool IsInsideMessageOrSidebar(AutomationElement el, AutomationElement doc) {
        if (IsMessageContent(el) || IsSidebarElement(el)) return true;
        foreach (var parent in Ancestors(el, doc)) {
            if (IsMessageContent(parent) || IsSidebarElement(parent)) return true;
        }
        return false;
    }

    static bool IsInsideProseOrSidebar(AutomationElement el, AutomationElement doc) {
        if (el == null) return false;
        bool inApprovalContainer = false;
        if (TryCheckApprovalElementExcluded(el, ref inApprovalContainer)) return true;
        foreach (var parent in Ancestors(el, doc)) {
            if (TryCheckApprovalElementExcluded(parent, ref inApprovalContainer)) return true;
        }
        return false;
    }

    static bool IsInputAreaStop(AutomationElement el, AutomationElement doc) {
        string cls = "", aid = "";
        try {
            cls = el.Cached.ClassName ?? "";
            aid = el.Cached.AutomationId ?? "";
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
        if (MatchesAnySub(cls, STOP_CONTROL_MARKERS) || MatchesAnySub(aid, STOP_CONTROL_MARKERS)
                || cls.IndexOf("send-button", StringComparison.OrdinalIgnoreCase) >= 0
                || HasMarker(el, INPUT_MARKERS)) return true;
        foreach (var parent in Ancestors(el, doc)) {
            if (HasMarker(parent, INPUT_MARKERS)) return true;
        }
        return false;
    }

    static int ScoreSendButton(AutomationElement b, AutomationElement doc) {
        if (b == null || !CachedEnabled(b) || CachedOffscreen(b)) return -1;
        string n, c, aid;
        try {
            n = b.Cached.Name ?? "";
            c = b.Cached.ClassName ?? "";
            aid = b.Cached.AutomationId ?? "";
        } catch (ElementNotAvailableException) { return -1; }
        catch (InvalidOperationException) { return -1; }
        catch (COMException) { return -1; }
        if (IsStopControl(n, c, aid) || !IsSendButton(n, c)) return -1;
        bool inInput = HasMarker(b, INPUT_MARKERS);
        foreach (var parent in Ancestors(b, doc)) {
            if (IsMessageContent(parent) || IsSidebarElement(parent)) return -1;
            if (HasMarker(parent, INPUT_MARKERS)) inInput = true;
        }
        bool hasSendClass = c.IndexOf("send-button", StringComparison.OrdinalIgnoreCase) >= 0;
        if (!inInput && !hasSendClass) return -1;
        return (inInput ? 4 : 0)
            + (hasSendClass ? 2 : 0)
            + (MatchesAnyExact(n, SEND_NAMES) ? 1 : 0);
    }

    static int ScoreSendButtonDiagnostic(AutomationElement b, AutomationElement doc) {
        if (b == null) return -1;
        string n, c, aid;
        try {
            n = b.Cached.Name ?? "";
            c = b.Cached.ClassName ?? "";
            aid = b.Cached.AutomationId ?? "";
        } catch (ElementNotAvailableException) { return -1; }
        catch (InvalidOperationException) { return -1; }
        catch (COMException) { return -1; }
        if (IsStopControl(n, c, aid) || !IsSendButton(n, c)) return -1;
        bool inInput = HasMarker(b, INPUT_MARKERS);
        foreach (var parent in Ancestors(b, doc)) {
            if (IsMessageContent(parent) || IsSidebarElement(parent)) return -1;
            if (HasMarker(parent, INPUT_MARKERS)) inInput = true;
        }
        bool hasSendClass = c.IndexOf("send-button", StringComparison.OrdinalIgnoreCase) >= 0;
        if (!inInput && !hasSendClass) return -1;
        int baseScore = (inInput ? 4 : 0)
            + (hasSendClass ? 2 : 0)
            + (MatchesAnyExact(n, SEND_NAMES) ? 1 : 0);
        return baseScore + (CachedEnabled(b) && !CachedOffscreen(b) ? 8 : 0);
    }

    static int ScoreInputEdit(AutomationElement e, AutomationElement doc, out bool isQuill) {
        isQuill = false;
        if (e == null) return -1;
        string cls, name;
        try {
            cls = e.Cached.ClassName ?? "";
            name = e.Cached.Name ?? "";
        } catch (ElementNotAvailableException) { return -1; }
        catch (InvalidOperationException) { return -1; }
        catch (COMException) { return -1; }
        bool quill = cls.IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0;
        bool inInput = HasMarker(e, INPUT_MARKERS);
        foreach (var parent in Ancestors(e, doc)) {
            if (IsMessageContent(parent) || IsSidebarElement(parent)) return -1;
            if (HasMarker(parent, INPUT_MARKERS)) inInput = true;
        }
        if (!quill && !inInput && !IsMainInput(name, cls)) return -1;
        isQuill = quill;
        return (quill ? 16 : 0) + (inInput ? 4 : 0)
            + (!CachedOffscreen(e) ? 2 : 0) + (CachedEnabled(e) ? 1 : 0);
    }

    static bool IsLoginControl(string name, string cls, string aid, string url) {
        if (IsLoginUrl(url)) return true;
        if (MatchesAnyExact(name, LOGIN_NAMES)) return true;
        return MatchesAnySub(cls, LOGIN_MARKERS) || MatchesAnySub(aid, LOGIN_MARKERS);
    }

    static bool IsAccountControl(string name, string cls, string aid, string url) {
        if (IsSignOutOptionsUrl(url)) return true;
        if (!string.IsNullOrEmpty(name)
                && (name.IndexOf("Google 账号", StringComparison.OrdinalIgnoreCase) >= 0
                    || name.IndexOf("Google Account", StringComparison.OrdinalIgnoreCase) >= 0)) return true;
        return MatchesAnySub(cls, ACCOUNT_MARKERS) || MatchesAnySub(aid, ACCOUNT_MARKERS);
    }

    static bool IsNewChatControl(string name, string cls, string aid, string url, bool isLink) {
        if (MatchesAnyExact(name, NEW_CHAT_NAMES)) return true;
        if (isLink && IsBareAppUrl(url)) return true;
        return MatchesAnySub(cls, NEW_CHAT_MARKERS) || MatchesAnySub(aid, NEW_CHAT_MARKERS);
    }

    static bool IsResponseActionButton(string name, string cls, string aid) {
        if (MatchesAnyExact(name, RESPONSE_ACTION_NAMES)) return true;
        if (MatchesAnySub(cls, RESPONSE_ACTION_MARKERS) || MatchesAnySub(aid, RESPONSE_ACTION_MARKERS)) {
            return (cls ?? "").IndexOf("copy", StringComparison.OrdinalIgnoreCase) < 0
                && (aid ?? "").IndexOf("copy", StringComparison.OrdinalIgnoreCase) < 0;
        }
        return false;
    }

    static bool IsSidebarToggleControl(string name, string cls, string aid, out bool isCollapseOnly) {
        isCollapseOnly = false;
        if (MatchesAnyExact(name, COLLAPSE_SIDEBAR_NAMES)) {
            isCollapseOnly = true;
            return true;
        }
        if (MatchesAnyExact(name, EXPAND_SIDEBAR_NAMES) || MatchesAnyExact(name, TOGGLE_SIDEBAR_NAMES)) return true;
        return MatchesAnySub(cls, SIDEBAR_TOGGLE_MARKERS) || MatchesAnySub(aid, SIDEBAR_TOGGLE_MARKERS);
    }

    static bool HasCssClass(string cls, string token) {
        if (string.IsNullOrEmpty(cls) || string.IsNullOrEmpty(token)) return false;
        int len = cls.Length;
        int i = 0;
        while (i < len) {
            while (i < len && char.IsWhiteSpace(cls[i])) i++;
            int start = i;
            while (i < len && !char.IsWhiteSpace(cls[i])) i++;
            int segLen = i - start;
            if (segLen == token.Length && string.Compare(cls, start, token, 0, segLen, StringComparison.OrdinalIgnoreCase) == 0)
                return true;
        }
        return false;
    }

    static bool IsSendButton(string name, string cls) {
        if (IsStopButton(name, cls)) return false;
        if (MatchesAnyExact(name, SEND_NAMES)) return true;
        if (!string.IsNullOrEmpty(cls) && cls.IndexOf("send-button", StringComparison.OrdinalIgnoreCase) >= 0) return true;
        return false;
    }

    static bool HasStructuralStopMarker(string cls, string aid) {
        if (MatchesAnySub(cls, STOP_CONTROL_MARKERS) || MatchesAnySub(aid, STOP_CONTROL_MARKERS)) return true;
        return !string.IsNullOrEmpty(cls)
            && cls.IndexOf("send-button", StringComparison.OrdinalIgnoreCase) >= 0
            && HasCssClass(cls, "stop");
    }

    static bool IsExactStopName(string name) {
        string t = (name ?? "").Trim();
        if (MatchesAnyExact(t, STOP_EXACT_OR_SUB)) return true;
        return string.Equals(t, "停止", StringComparison.OrdinalIgnoreCase)
            || string.Equals(t, "Stop", StringComparison.OrdinalIgnoreCase);
    }

    static bool IsStopButton(string name, string cls) {
        string t = (name ?? "").Trim();
        if (MatchesAnySub(t, STOP_EXACT_OR_SUB)) return true;
        if (string.Equals(t, "停止", StringComparison.OrdinalIgnoreCase) || string.Equals(t, "Stop", StringComparison.OrdinalIgnoreCase)) return true;
        if (HasStructuralStopMarker(cls, "")) return true;
        return false;
    }

    static bool IsStopControl(string name, string cls, string aid) {
        if (IsStopButton(name, cls)) return true;
        return MatchesAnySub(aid, STOP_CONTROL_MARKERS);
    }

    static bool IsDocumentStopButton(AutomationElement el, AutomationElement doc, string name, string cls, string aid) {
        bool highConf;
        if (!IsStopControl(name, cls, aid) || IsApprovalButton(name, cls, aid, out highConf)
                || !IsSafeStopElement(el, doc) || HasMarker(el, STOP_CONFIRM_MARKERS)) return false;
        foreach (var parent in Ancestors(el, doc)) {
            if (parent.Cached.ControlType == ControlType.Window || HasMarker(parent, DIALOG_MARKERS)) return false;
        }
        if (HasStructuralStopMarker(cls, aid) || IsExactStopName(name)) return true;
        return IsInputAreaStop(el, doc);
    }

    static bool IsSafeStopElement(AutomationElement el, AutomationElement doc) {
        if (HasMarker(el, PERMISSION_MARKERS) || IsInsideProseOrSidebar(el, doc)
                || IsMessageContent(el) || HasMarker(el, PROSE_MARKERS)) return false;
        foreach (var parent in Ancestors(el, doc)) {
            if (parent.Cached.ControlType == ControlType.TitleBar || HasMarker(parent, PERMISSION_MARKERS)
                    || IsMessageContent(parent) || HasMarker(parent, PROSE_MARKERS)) return false;
        }
        return true;
    }

    static AutomationElement ModalWindowRoot(IntPtr hwnd) {
        return hwnd == IntPtr.Zero || !IsWindow(hwnd) ? null : AutomationElement.FromHandle(hwnd);
    }

    static AutomationElement FindDialogContainerInScope(AutomationElement root, AutomationElement doc,
            Condition condition, bool requireDialogMarker) {
        if (root == null || IsCommandTimedOut()) return null;
        var cache = MakeButtonCache();
        cache.Add(AutomationElement.LocalizedControlTypeProperty);
        using (cache.Activate()) {
            foreach (AutomationElement el in root.FindAll(TreeScope.Descendants, condition)) {
                if (IsCommandTimedOut()) break;
                try {
                    string type = el.Cached.LocalizedControlType ?? "";
                    bool isWindow = el.Cached.ControlType == ControlType.Window;
                    bool isDialogType = type.Equals("dialog", StringComparison.OrdinalIgnoreCase) || type == "对话框";
                    if (requireDialogMarker && !isWindow && !isDialogType && !HasMarker(el, DIALOG_MARKERS)) continue;
                    if (CachedOffscreen(el) && !HasNonEmptyBounds(el)) continue;
                    if (!IsSafeStopElement(el, root)) continue;
                    // A sibling WebView can contain an unrelated conversation's dialog.
                    if (root != doc) {
                        var parent = TreeWalker.RawViewWalker.GetParent(el);
                        int hops = 0;
                        while (parent != null && hops < 30 && !IsCommandTimedOut() && !Automation.Compare(parent, root)) {
                            if (parent.Current.ControlType == ControlType.Document || Automation.Compare(parent, doc)) break;
                            parent = TreeWalker.RawViewWalker.GetParent(parent);
                            hops++;
                        }
                        if (parent == null || IsCommandTimedOut() || !Automation.Compare(parent, root)) continue;
                    }
                    return el;
                } catch (ElementNotAvailableException) { continue; }
                catch (InvalidOperationException) { continue; }
                catch (COMException) { continue; }
            }
        }
        return null;
    }

    static AutomationElement FindDialogContainer(AutomationElement root, AutomationElement doc,
            bool scanGenericContainers = true) {
        if (root == null || IsCommandTimedOut()) return null;
        if (root != doc) {
            return FindDialogContainerInScope(root, doc,
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Window), false);
        }
        var explicitContainers = new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Window),
            new PropertyCondition(AutomationElement.LocalizedControlTypeProperty, "dialog"),
            new PropertyCondition(AutomationElement.LocalizedControlTypeProperty, "对话框"));
        var found = FindDialogContainerInScope(root, doc, explicitContainers, false);
        if (found != null || !scanGenericContainers || IsCommandTimedOut()) return found;
        var genericContainers = new OrCondition(
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Group),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Pane),
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Custom));
        return FindDialogContainerInScope(root, doc, genericContainers, true);
    }

    static bool DialogHasStopContextText(AutomationElement dialog) {
        if (dialog == null || IsCommandTimedOut()) return false;
        var cr = new CacheRequest();
        cr.AutomationElementMode = AutomationElementMode.None;
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.TreeScope = TreeScope.Element;
        try {
            using (cr.Activate()) {
                var texts = dialog.FindAll(TreeScope.Descendants,
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Text));
                int checkedCount = 0;
                foreach (AutomationElement t in texts) {
                    if (IsCommandTimedOut() || checkedCount >= 64) break;
                    checkedCount++;
                    try {
                        if (CachedOffscreen(t)) continue;
                        string txt = CleanInputText(t.Cached.Name);
                        if (txt != "" && RE_STOP_MODAL_CONTEXT.IsMatch(txt)) return true;
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch (ElementNotAvailableException) {}
        catch (InvalidOperationException) {}
        catch (COMException) {}
        return false;
    }

    // A non-null list also signals a blocking dialog when it has no usable buttons.
    static bool FindStopConfirmModal(AutomationElement doc, AutomationElement winRoot,
            out AutomationElement confirmBtn, out List<string> modalButtons,
            bool allowHeuristic = true, bool scanGenericContainers = true) {
        confirmBtn = null;
        modalButtons = null;
        if (doc == null) return false;
        var dialog = FindDialogContainer(doc, doc, scanGenericContainers);
        if (dialog == null && winRoot != null && !IsCommandTimedOut()) {
            bool sameRoot = false;
            try { sameRoot = Automation.Compare(winRoot, doc); }
            catch (ElementNotAvailableException) { sameRoot = true; }
            catch (InvalidOperationException) { sameRoot = true; }
            catch (COMException) { sameRoot = true; }
            if (!sameRoot) dialog = FindDialogContainer(winRoot, doc, false);
        }
        if (dialog == null) {
            if (!allowHeuristic) return false;
            string lookupError;
            if (FindInputEditWithError(doc, out lookupError) != null) return false;
            if (lookupError != "") throw new InvalidOperationException(lookupError);
        }
        string title = "";
        bool nativeDialog = false;
        if (dialog != null) {
            try {
                title = CleanInputText(dialog.Cached.Name);
                nativeDialog = dialog.Cached.ControlType == ControlType.Window;
            } catch (ElementNotAvailableException) {}
            catch (InvalidOperationException) {}
            catch (COMException) {}
        }
        // Generic "Confirm" buttons require positive stop context so unrelated dialogs are never auto-clicked.
        bool stopContext = dialog != null && (HasMarker(dialog, STOP_CONTEXT_MARKERS)
            || RE_STOP_MODAL_CONTEXT.IsMatch(title)
            || DialogHasStopContextText(dialog));
        bool approval = false;
        var dismiss = new List<AutomationElement>();
        AutomationElement explicitCandidate = null, explicitEnabledBtn = null;
        AutomationElement genericCandidate = null, genericEnabledBtn = null;
        int explicitCount = 0, genericCount = 0;
        var names = new List<string>();
        using (MakeButtonCache().Activate()) {
            var buttons = (dialog ?? doc).FindAll(TreeScope.Descendants,
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
            foreach (AutomationElement b in buttons) {
                if (IsCommandTimedOut()) break;
                try {
                    string name = CleanInputText(b.Cached.Name);
                    string cls = b.Cached.ClassName ?? "";
                    string aid = b.Cached.AutomationId ?? "";
                    bool highConf;
                    bool grant = IsApprovalButton(name, cls, aid, out highConf) || HasMarker(b, PERMISSION_MARKERS);
                    bool keep = MatchesAnyExact(name, KEEP_RUNNING_NAMES);
                    bool explicitConfirm = !keep && MatchesAnyExact(name, STOP_CONFIRM_NAMES);
                    bool genericConfirm = !keep && !explicitConfirm && dialog != null
                        && (MatchesAnyExact(name, CONFIRM_NAMES) || HasMarker(b, STOP_CONFIRM_MARKERS));
                    if (dialog == null && !grant && !keep && !explicitConfirm) continue;
                    if (CachedOffscreen(b) || MatchesAnyExact(aid, CHROME_BUTTONS) || MatchesAnyExact(name, CHROME_BUTTONS)
                            || aid.Equals("Close", StringComparison.OrdinalIgnoreCase)
                            || (nativeDialog && (name.Equals("Close", StringComparison.OrdinalIgnoreCase) || name == "关闭"))) continue;
                    if (grant) { approval = true; continue; }
                    if (!IsSafeStopElement(b, doc)) continue;
                    if (names.Count < 8 && name != "")
                        names.Add(RedactNamePreview(name, !keep && !explicitConfirm && !MatchesAnyExact(name, CONFIRM_NAMES)));
                    if (keep) dismiss.Add(b);
                    if (dialog != null && (name == "继续生成" || name == "继续运行"
                            || name.Equals("Keep running", StringComparison.OrdinalIgnoreCase))) stopContext = true;
                    if (explicitConfirm) {
                        explicitCount++;
                        explicitCandidate = b;
                        if (CachedEnabled(b)) explicitEnabledBtn = b;
                    } else if (genericConfirm) {
                        genericCount++;
                        genericCandidate = b;
                        if (CachedEnabled(b)) genericEnabledBtn = b;
                    }
                } catch (ElementNotAvailableException) { continue; }
                catch (InvalidOperationException) { continue; }
                catch (COMException) { continue; }
            }
        }
        int candidates = explicitCount + (stopContext ? genericCount : 0);
        AutomationElement candidate = explicitCount > 0 ? explicitCandidate : (stopContext ? genericCandidate : null);
        confirmBtn = explicitCount > 0 ? explicitEnabledBtn : (stopContext ? genericEnabledBtn : null);
        bool paired = false;
        if (dialog == null && candidate != null) {
            AutomationElement candParent = null;
            try { candParent = TreeWalker.RawViewWalker.GetParent(candidate); }
            catch (ElementNotAvailableException) {}
            catch (InvalidOperationException) {}
            catch (COMException) {}
            paired = dismiss.Exists(b => {
                if (SharePermissionContainer(candidate, b, 4, false, doc)) return true;
                if (candParent == null) return false;
                try {
                    var bParent = TreeWalker.RawViewWalker.GetParent(b);
                    return bParent != null && Automation.Compare(candParent, bParent);
                } catch (ElementNotAvailableException) { return false; }
                catch (InvalidOperationException) { return false; }
                catch (COMException) { return false; }
            });
        }
        if (approval || (dialog == null && !paired)) {
            confirmBtn = null;
            if (dialog != null) modalButtons = names;
            return false;
        }
        modalButtons = names;
        if (candidates != 1) confirmBtn = null;
        return stopContext || candidates > 0;
    }

    static bool DetectBlockingModal(AutomationElement doc, IntPtr hwnd, out List<string> modalButtons,
            bool allowHeuristic = true, bool scanGenericContainers = true) {
        AutomationElement unused;
        FindStopConfirmModal(doc, ModalWindowRoot(hwnd), out unused, out modalButtons,
            allowHeuristic: allowHeuristic, scanGenericContainers: scanGenericContainers);
        if (modalButtons != null) return true;
        modalButtons = new List<string>();
        return false;
    }

    static bool IsApprovalButton(string name, string cls, string aid, out bool highConf) {
        bool hasMarker = MatchesAnySub(cls, APPROVAL_BUTTON_MARKERS) || MatchesAnySub(aid, APPROVAL_BUTTON_MARKERS);
        highConf = hasMarker || MatchesAnyExact(name, HIGH_CONF_APPROVAL_NAMES);
        return hasMarker || MatchesAnyExact(name, APPROVAL_NAMES);
    }

    static bool IsDenyButton(string name, string cls, string aid, out bool isStrong) {
        bool hasMarker = MatchesAnySub(cls, DENY_BUTTON_MARKERS) || MatchesAnySub(aid, DENY_BUTTON_MARKERS);
        isStrong = hasMarker || MatchesAnyExact(name, STRONG_DENY_NAMES);
        return hasMarker || MatchesAnyExact(name, DENY_NAMES);
    }

    static bool IsMainInput(string name, string cls) {
        if (!string.IsNullOrEmpty(cls) && cls.IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0) return true;
        string n = name ?? "";
        return n.IndexOf("Gemini", StringComparison.OrdinalIgnoreCase) >= 0
            || n.IndexOf("提示", StringComparison.OrdinalIgnoreCase) >= 0
            || n.IndexOf("prompt", StringComparison.OrdinalIgnoreCase) >= 0;
    }

    static string NormalizeModel(string raw) {
        string t = (raw ?? "").Trim().ToLowerInvariant();
        if (t == "neon") return "neon";
        if (t == "carbon") return "carbon";
        if (t == "helium") return "helium";
        if (t == "auto" || t == "自动" || t == "自動") return "auto";
        return "";
    }

    static string ParseModelByEarliestIndex(string text) {
        Match auto = RE_MODEL_AUTO_ZH.Match(text);
        int first = auto.Success ? auto.Index : -1;
        string model = first >= 0 ? "auto" : "";
        foreach (Regex regex in new[] { RE_MODEL_NEON, RE_MODEL_CARBON, RE_MODEL_HELIUM, RE_MODEL_AUTO }) {
            Match match = regex.Match(text);
            if (match.Success && (first < 0 || match.Index < first)) {
                first = match.Index;
                model = match.Value.ToLowerInvariant();
            }
        }
        return model;
    }

    static string ParseModelFromLabel(string label) {
        if (string.IsNullOrEmpty(label)) return "";
        foreach (string firstLine in label.Split('\r', '\n')) {
            if (string.IsNullOrWhiteSpace(firstLine)) continue;
            string model = ParseModelByEarliestIndex(firstLine);
            if (model != "") return model;
            break;
        }
        return ParseModelByEarliestIndex(label);
    }

    static bool IsModePickerButton(string name, string cls) {
        if (IsSendButton(name, cls) || IsStopButton(name, cls)) return false;
        if (MatchesAnySub(cls, MODE_PICKER_MARKERS)) return true;
        if (MatchesAnySub(name, MODE_PICKER_NAMES)) return true;
        return false;
    }

    static bool IsModePickerControl(string name, string cls, string aid) {
        if (IsStopControl(name, cls, aid) || IsSendButton(name, cls)) return false;
        if (IsModePickerButton(name, cls)) return true;
        return MatchesAnySub(aid, MODE_PICKER_MARKERS);
    }

    static string NormalizeUiMode(string raw) {
        if (MatchesAnyExact(raw, TASK_MODE_NAMES)) return "task";
        if (MatchesAnyExact(raw, CHAT_MODE_NAMES)) return "chat";
        return "";
    }

    static bool IsUiModeSegment(string cls) {
        return !string.IsNullOrEmpty(cls) && cls.IndexOf("gem-segmented-button-action", StringComparison.OrdinalIgnoreCase) >= 0;
    }

    static string ParseUiModeFromButton(string name, string cls) {
        string exact = NormalizeUiMode(name);
        if (exact != "" || !IsUiModeSegment(cls)) return exact;
        if (MatchesAnySub(name, TASK_MODE_NAMES)) return "task";
        if (MatchesAnySub(name, CHAT_MODE_NAMES)) return "chat";
        return "";
    }

    static string ParseUiModeFromControl(string name, string cls, string aid) {
        string parsed = ParseUiModeFromButton(name, cls);
        if (parsed != "" || !IsUiModeSegment(cls)) return parsed;
        string combined = (aid ?? "") + " " + (cls ?? "");
        if (combined.IndexOf("task-mode", StringComparison.OrdinalIgnoreCase) >= 0
                || combined.IndexOf("mode-task", StringComparison.OrdinalIgnoreCase) >= 0) return "task";
        if (combined.IndexOf("chat-mode", StringComparison.OrdinalIgnoreCase) >= 0
                || combined.IndexOf("mode-chat", StringComparison.OrdinalIgnoreCase) >= 0) return "chat";
        return "";
    }

    static bool HasUiModeSelectionPattern(AutomationElement el) {
        object pat;
        try {
            return el.TryGetCurrentPattern(TogglePattern.Pattern, out pat)
                || el.TryGetCurrentPattern(SelectionItemPattern.Pattern, out pat);
        } catch { return false; }
    }

    static bool IsApprovalContextAncestor(AutomationElement el) {
        if (el == null) return false;
        if (HasMarker(el, APPROVAL_CONTAINER_MARKERS)) return true;
        try {
            string cls = el.Cached.ClassName ?? "";
            string aid = el.Cached.AutomationId ?? "";
            return cls.IndexOf("model-response", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("response-container", StringComparison.OrdinalIgnoreCase) >= 0
                || aid.IndexOf("model-response", StringComparison.OrdinalIgnoreCase) >= 0;
        } catch { return false; }
    }

    static bool SharePermissionContainer(AutomationElement a, AutomationElement b, int maxHops = 5,
            bool requireApprovalContext = false, AutomationElement doc = null) {
        try {
            var cr = new CacheRequest();
            cr.Add(AutomationElement.ControlTypeProperty);
            cr.Add(AutomationElement.AutomationIdProperty);
            cr.Add(AutomationElement.ClassNameProperty);
            var walker = TreeWalker.RawViewWalker;
            var parents = new List<AutomationElement>();
            AutomationElement curA = a;
            for (int i = 0; i < maxHops; i++) {
                curA = walker.GetParent(curA, cr);
                if (curA == null || (doc != null && Automation.Compare(curA, doc))
                        || curA.Cached.ControlType == ControlType.Document
                        || curA.Cached.ControlType == ControlType.Window
                        || HasMarker(curA, CHAT_MARKERS)) break;
                parents.Add(curA);
            }
            if (parents.Count == 0) return false;
            AutomationElement curB = b;
            for (int i = 0; i < maxHops; i++) {
                var pb = walker.GetParent(curB, cr);
                if (pb == null || (doc != null && Automation.Compare(pb, doc))
                        || pb.Cached.ControlType == ControlType.Document
                        || pb.Cached.ControlType == ControlType.Window
                        || HasMarker(pb, CHAT_MARKERS)) break;
                foreach (var pa in parents) {
                    if (!Automation.Compare(pa, pb)) continue;
                    if (!requireApprovalContext) return true;
                    if (IsApprovalContextAncestor(pa)) return true;
                    foreach (var anc in Ancestors(pa, doc)) {
                        if (IsApprovalContextAncestor(anc)) return true;
                    }
                    return false;
                }
                curB = pb;
            }
        } catch {}
        return false;
    }

    static bool IsButtonToggledOn(AutomationElement el) {
        if (el == null) return false;
        object pat;
        try {
            if (el.TryGetCurrentPattern(TogglePattern.Pattern, out pat))
                return ((TogglePattern)pat).Current.ToggleState == ToggleState.On;
        } catch {}
        try {
            if (el.TryGetCurrentPattern(SelectionItemPattern.Pattern, out pat))
                return ((SelectionItemPattern)pat).Current.IsSelected;
        } catch {}
        return false;
    }

    static AutomationElement FindUiModeButton(AutomationElement doc, string targetMode, out string btnName, out bool btnEnabled) {
        btnName = "";
        btnEnabled = false;
        if (doc == null || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        int bestScore = -1;
        try {
            using (MakeButtonCache().Activate()) {
                var buttons = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement el in buttons) {
                    if (IsCommandTimedOut()) return null;
                    try {
                        string name = (el.Cached.Name ?? "").Trim();
                        string cls = el.Cached.ClassName ?? "";
                        string aid = el.Cached.AutomationId ?? "";
                        if (ParseUiModeFromControl(name, cls, aid) != targetMode) continue;
                        if (!(IsUiModeSegment(cls) || HasUiModeSelectionPattern(el))) continue;
                        if (IsInsideMessageOrSidebar(el, doc)) continue;
                        int score = IsUiModeSegment(cls) ? 10 : 0;
                        object pat;
                        if (el.TryGetCurrentPattern(TogglePattern.Pattern, out pat)) score += 5;
                        if (CachedEnabled(el)) score += 2;
                        if (!CachedOffscreen(el)) score++;
                        if (score <= bestScore) continue;
                        best = el;
                        bestScore = score;
                        btnName = name;
                        btnEnabled = CachedEnabled(el);
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        return best;
    }

    static bool IsResponseGroup(AutomationElement group, out bool primary) {
        primary = false;
        if (group == null) return false;
        string aid, cls;
        try {
            aid = group.Cached.AutomationId ?? "";
            cls = group.Cached.ClassName ?? "";
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
        primary = aid.StartsWith("model-response-message-content", StringComparison.OrdinalIgnoreCase);
        if (primary) return true;
        if (aid.StartsWith("user-query", StringComparison.OrdinalIgnoreCase)
                || cls.IndexOf("user-query", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("query-content", StringComparison.OrdinalIgnoreCase) >= 0
                || cls.IndexOf("query-text", StringComparison.OrdinalIgnoreCase) >= 0) return false;
        return cls.IndexOf("markdown-main-panel", StringComparison.OrdinalIgnoreCase) >= 0;
    }

    static bool TryGetSidebarToggleExpanded(AutomationElement b, out bool isExpanded) {
        isExpanded = false;
        if (b == null) return false;
        object pat;
        try {
            if (b.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                var state = ((ExpandCollapsePattern)pat).Current.ExpandCollapseState;
                if (state == ExpandCollapseState.Collapsed) return true;
                if (state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded) {
                    isExpanded = true;
                    return true;
                }
            }
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
        try {
            if (b.TryGetCurrentPattern(TogglePattern.Pattern, out pat)) {
                var state = ((TogglePattern)pat).Current.ToggleState;
                if (state == ToggleState.Off || state == ToggleState.On) {
                    isExpanded = state == ToggleState.On;
                    return true;
                }
            }
        } catch (ElementNotAvailableException) { return false; }
        catch (InvalidOperationException) { return false; }
        catch (COMException) { return false; }
        return false;
    }

    static bool HasVisibleSidebarLink(AutomationElement doc) {
        AutomationElement sample;
        TryFindConvLink(doc, null, false, out sample);
        return sample != null;
    }

    static bool IsSidebarAlreadyExpanded(AutomationElement doc) {
        if (doc == null || IsCommandTimedOut()) return true;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) return true;
                    try {
                        if (!CachedEnabled(b) || CachedOffscreen(b)) continue;
                        string n = b.Cached.Name ?? "";
                        string c = b.Cached.ClassName ?? "";
                        string aid = b.Cached.AutomationId ?? "";
                        bool isCollapseOnly;
                        if (!IsSidebarToggleControl(n, c, aid, out isCollapseOnly)) continue;
                        if (IsInsideMessageContent(b, doc)) continue;
                        if (isCollapseOnly) return true;
                        bool expanded;
                        if (TryGetSidebarToggleExpanded(b, out expanded) && expanded) return true;
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
            if (IsCommandTimedOut()) return true;
            return HasVisibleSidebarLink(doc);
        } catch { return true; } // An unreadable sidebar is unsafe to toggle.
    }

    static bool HasEnabledStopButton(AutomationElement doc) {
        if (doc == null || IsCommandTimedOut()) return false;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) return false;
                    try {
                        if (!CachedEnabled(b) || CachedOffscreen(b)) continue;
                        string n = b.Cached.Name ?? "";
                        string c = b.Cached.ClassName ?? "";
                        string aid = b.Cached.AutomationId ?? "";
                        if (IsDocumentStopButton(b, doc, n, c, aid)) return true;
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        return false;
    }

    static bool TryExpandSidebar(AutomationElement doc) {
        return TrySetSidebarExpanded(doc, true);
    }

    static bool TryCollapseSidebar(AutomationElement doc) {
        return TrySetSidebarExpanded(doc, false);
    }

    static bool TrySetSidebarExpanded(AutomationElement doc, bool expand) {
        if (doc == null || IsCommandTimedOut() || IsSidebarAlreadyExpanded(doc) == expand || IsCommandTimedOut()) return false;
        string[] wanted = expand ? EXPAND_SIDEBAR_NAMES : COLLAPSE_SIDEBAR_NAMES;
        string[] opposite = expand ? COLLAPSE_SIDEBAR_NAMES : EXPAND_SIDEBAR_NAMES;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                for (int pass = 0; pass < 3 && !IsCommandTimedOut(); pass++) {
                    foreach (AutomationElement b in btns) {
                        if (IsCommandTimedOut()) return false;
                        try {
                            if (!CachedEnabled(b) || CachedOffscreen(b)) continue;
                            string n = b.Cached.Name ?? "";
                            string c = b.Cached.ClassName ?? "";
                            string aid = b.Cached.AutomationId ?? "";
                            bool matched = pass == 0 ? MatchesAnyExact(n, wanted)
                                : pass == 1 ? MatchesAnyExact(n, TOGGLE_SIDEBAR_NAMES)
                                : (!MatchesAnyExact(n, opposite)
                                    && (MatchesAnySub(c, SIDEBAR_TOGGLE_MARKERS) || MatchesAnySub(aid, SIDEBAR_TOGGLE_MARKERS)));
                            bool highConf;
                            if (!matched || IsApprovalButton(n, c, aid, out highConf) || IsInsideMessageContent(b, doc)) continue;
                            bool expanded;
                            bool known = TryGetSidebarToggleExpanded(b, out expanded);
                            if (known && expanded == expand) return false;
                            object pat;
                            if (b.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                                var ecp = (ExpandCollapsePattern)pat;
                                if (!known || IsCommandTimedOut()) return false;
                                if (expand) ecp.Expand();
                                else ecp.Collapse();
                            } else {
                                if (!known && pass >= 1 && HasVisibleSidebarLink(doc) == expand) return false;
                                if (IsCommandTimedOut()) return false;
                                if (known && b.TryGetCurrentPattern(TogglePattern.Pattern, out pat))
                                    ((TogglePattern)pat).Toggle();
                                else if (!InvokeEl(b)) continue;
                            }
                            if (expand) SleepGuardingCloak(600);
                            return true;
                        } catch (ElementNotAvailableException) { continue; }
                        catch (InvalidOperationException) { continue; }
                        catch (COMException) { continue; }
                    }
                }
            }
        } catch {}
        return false;
    }

    static AutomationElement FindInputEditWithError(AutomationElement doc, out string lookupError) {
        lookupError = "";
        if (doc == null) return null;
        if (IsCommandTimedOut()) {
            lookupError = "uia_timeout";
            return null;
        }
        AutomationElement best = null;
        int bestScore = -1;
        try {
            using (MakeCtrlCache().Activate()) {
                var edits = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
                foreach (AutomationElement e in edits) {
                    if (IsCommandTimedOut()) {
                        lookupError = "uia_timeout";
                        return null;
                    }
                    try {
                        bool quill;
                        int score = ScoreInputEdit(e, doc, out quill);
                        if (score > bestScore) {
                            bestScore = score;
                            best = e;
                            if (quill && score >= 23) return best;
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch (Exception ex) {
            lookupError = ex.Message;
            return null;
        }
        return best;
    }

    static AutomationElement FindInputEdit(AutomationElement doc) {
        string unused;
        return FindInputEditWithError(doc, out unused);
    }

    static AutomationElement FindEnabledSendButton(AutomationElement doc) {
        if (doc == null || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        int bestScore = -1;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) return null;
                    try {
                        int score = ScoreSendButton(b, doc);
                        if (score > bestScore) {
                            bestScore = score;
                            best = b;
                            if (score == 7) return best;
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        return best;
    }

    static bool IsSidebarLinkCandidate(AutomationElement el, AutomationElement doc, out bool marked, out AutomationElement sidebarContainer) {
        marked = false;
        sidebarContainer = null;
        foreach (var parent in Ancestors(el, doc)) {
            if (IsSidebarElement(parent)) {
                marked = true;
                sidebarContainer = parent;
                return true;
            }
            if (IsMessageContent(parent) || HasMarker(parent, CHAT_MARKERS)) return false;
        }
        return true;
    }

    static AutomationElement TryFindConvLinkInScope(AutomationElement searchScope, AutomationElement doc, string targetId,
            bool allowOffscreen, out AutomationElement sampleSidebarLink, out AutomationElement sidebarContainer) {
        sampleSidebarLink = null;
        sidebarContainer = null;
        if (searchScope == null || IsCommandTimedOut()) return null;
        AutomationElement target = null;
        int sampleScore = -1, targetScore = -1;
        try {
            using (MakeCtrlCache().Activate()) {
                var links = searchScope.FindAll(TreeScope.Subtree,
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink));
                foreach (AutomationElement el in links) {
                    if (IsCommandTimedOut()) return null;
                    try {
                        bool offscreen = el.Cached.IsOffscreen;
                        if (offscreen && !allowOffscreen) continue;
                        string id = ExtractConvId(CachedValue(el));
                        if (id.Length == 0) continue;
                        bool match = string.Equals(id, targetId, StringComparison.OrdinalIgnoreCase) && CachedEnabled(el);
                        if (!match && sampleScore == 3) continue;
                        bool marked;
                        AutomationElement container;
                        if (!IsSidebarLinkCandidate(el, doc, out marked, out container)) continue;
                        int score = (offscreen ? 0 : 2) + (marked ? 1 : 0);
                        // Only treat links inside SIDEBAR_MARKERS as proof that the sidebar is expanded.
                        if (marked && score > sampleScore) {
                            sampleSidebarLink = el;
                            sidebarContainer = container;
                            sampleScore = score;
                            if (targetId == null) break;
                        }
                        if (match && score > targetScore) {
                            target = el;
                            targetScore = score;
                            if (score == 3) break;
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch (Exception) { /* Keep any match found before enumeration failed. */ }
        return target;
    }

    static AutomationElement TryFindConvLink(AutomationElement doc, string targetId, bool allowOffscreen,
            out AutomationElement sampleSidebarLink) {
        AutomationElement unusedContainer;
        return TryFindConvLinkInScope(doc, doc, targetId, allowOffscreen, out sampleSidebarLink, out unusedContainer);
    }

    static ScrollPattern SidebarScrollPattern(AutomationElement doc, AutomationElement link, out AutomationElement scrollHost) {
        scrollHost = null;
        try {
            var walker = TreeWalker.RawViewWalker;
            while (link != null) {
                link = walker.GetParent(link);
                if (link == null || Automation.Compare(link, doc)) break;
                object pat;
                if (link.TryGetCurrentPattern(ScrollPattern.Pattern, out pat)
                        && ((ScrollPattern)pat).Current.VerticallyScrollable) {
                    scrollHost = link;
                    return (ScrollPattern)pat;
                }
            }
        } catch {}
        return null;
    }

    static bool HasMainInputLight(AutomationElement doc) {
        if (doc == null || IsCommandTimedOut()) return false;
        try {
            using (MakeButtonCache(lightweight: true).Activate()) {
                var edits = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit));
                foreach (AutomationElement e in edits) {
                    if (IsCommandTimedOut()) return false;
                    try {
                        string cls = e.Cached.ClassName ?? "";
                        if (cls.IndexOf("ql-editor", StringComparison.OrdinalIgnoreCase) >= 0) return true;
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        return false;
    }

    static AutomationElement FindBestStopButton(AutomationElement doc, out string lookupError) {
        lookupError = "";
        if (IsCommandTimedOut()) {
            lookupError = "uia_timeout";
            return null;
        }
        AutomationElement stopBtn = null;
        int bestScore = -1;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) {
                        lookupError = "uia_timeout";
                        return null;
                    }
                    try {
                        if (!CachedEnabled(b) || CachedOffscreen(b)) continue;
                        string n = b.Cached.Name ?? "";
                        string c = b.Cached.ClassName ?? "";
                        string aid = b.Cached.AutomationId ?? "";
                        if (!IsDocumentStopButton(b, doc, n, c, aid)) continue;
                        int score = (IsInputAreaStop(b, doc) ? 2 : 0) + (MatchesAnySub(n, STOP_EXACT_OR_SUB) ? 1 : 0);
                        if (score > bestScore) {
                            bestScore = score;
                            stopBtn = b;
                            if (score == 3) break;
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch (Exception ex) {
            lookupError = ex.Message;
            return null;
        }
        return stopBtn;
    }

    static int ScoreModePickerButton(string name, string cls, bool enabled, bool offscreen) {
        int score = 0;
        if (!string.IsNullOrEmpty(ParseModelFromLabel(name))) score += 4;
        if (!string.IsNullOrEmpty(cls) && cls.IndexOf("input-area-switch", StringComparison.OrdinalIgnoreCase) >= 0) score += 2;
        if (enabled) score += 2;
        if (!offscreen) score += 1;
        return score;
    }

    static AutomationElement FindModePickerButton(AutomationElement doc, out string pickerName) {
        pickerName = "";
        if (doc == null || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        string bestName = "";
        int bestScore = -1;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) return null;
                    try {
                        string n = (b.Cached.Name ?? "").Trim();
                        string c = b.Cached.ClassName ?? "";
                        string aid = b.Cached.AutomationId ?? "";
                        if (!IsModePickerControl(n, c, aid) || IsInsideMessageOrSidebar(b, doc)) continue;
                        int score = ScoreModePickerButton(n, c, CachedEnabled(b), CachedOffscreen(b));
                        if (score > bestScore) {
                            bestScore = score;
                            best = b;
                            bestName = n;
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        pickerName = bestName;
        return best;
    }

    static string ReadModePickerName(AutomationElement doc) {
        string pickerName;
        FindModePickerButton(doc, out pickerName);
        return pickerName;
    }

    static int ModelMenuTier(AutomationElement menu, AutomationElement scope) {
        if (IsMessageContent(menu) || HasMarker(menu, CHAT_MARKERS) || IsSidebarElement(menu)) return 0;
        bool isOverlay = menu.Cached.ControlType == ControlType.Menu || HasMarker(menu, MODEL_MENU_MARKERS);
        foreach (var parent in Ancestors(menu, scope)) {
            if (IsMessageContent(parent) || HasMarker(parent, CHAT_MARKERS) || IsSidebarElement(parent)) return 0;
            if (parent.Cached.ControlType == ControlType.Menu || HasMarker(parent, MODEL_MENU_MARKERS)) isOverlay = true;
        }
        return isOverlay ? 1 : 2;
    }

    static bool HasVisibleModelOverlay(AutomationElement searchScope) {
        string name;
        bool enabled;
        return FindModelOptionInScope(searchScope, null, null, out name, out enabled, false) != null;
    }

    static bool IsModePickerExpanded(AutomationElement doc, AutomationElement fallbackPicker, AutomationElement searchScope) {
        try {
            string pName;
            var picker = FindModePickerButton(doc, out pName) ?? fallbackPicker;
            if (picker != null) {
                object pat;
                if (picker.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                    var state = ((ExpandCollapsePattern)pat).Current.ExpandCollapseState;
                    return state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded;
                }
            }
        } catch {}
        return HasVisibleModelOverlay(searchScope);
    }

    static bool TryCollapseModePicker(AutomationElement doc, AutomationElement fallbackPicker, AutomationElement searchScope) {
        try {
            string pName;
            var picker = FindModePickerButton(doc, out pName) ?? fallbackPicker;
            if (picker != null) {
                object pat;
                if (picker.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)) {
                    var ecp = (ExpandCollapsePattern)pat;
                    var state = ecp.Current.ExpandCollapseState;
                    if (state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded) {
                        ecp.Collapse();
                        return true;
                    }
                    return false;
                }
                if (HasVisibleModelOverlay(searchScope)) return InvokeEl(picker);
            }
        } catch {}
        return false;
    }

    static bool IsModelOverlayMenu(AutomationElement menu, AutomationElement scope) {
        if (HasMarker(menu, MODEL_OVERLAY_MARKERS)) return true;
        foreach (var parent in Ancestors(menu, scope)) {
            if (HasMarker(parent, MODEL_OVERLAY_MARKERS)) return true;
        }
        return false;
    }

    static AutomationElement FindModelOptionInScope(AutomationElement scope, string target, List<string> seenOptions,
            out string matchedName, out bool matchedEnabled, bool allowPlainListFallback = true) {
        matchedName = "";
        matchedEnabled = false;
        if (scope == null || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        int bestScore = 0;
        using (MakeButtonCache().Activate()) {
            AutomationElementCollection menus;
            try {
                menus = scope.FindAll(TreeScope.Subtree, new OrCondition(
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Menu),
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.List)
                ));
            } catch { return null; }
            var overlays = new List<AutomationElement>();
            var plainLists = new List<AutomationElement>();
            foreach (AutomationElement menu in menus) {
                if (IsCommandTimedOut()) return null;
                try {
                    if (CachedOffscreen(menu)) continue;
                    int tier = ModelMenuTier(menu, scope);
                    if (tier == 1) {
                        overlays.Add(menu);
                        // An identified model menu can be open while its options are loading.
                        if (target == null && IsModelOverlayMenu(menu, scope)) return menu;
                    } else if (tier == 2) plainLists.Add(menu);
                } catch { continue; }
            }
            var optCond = new OrCondition(
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.RadioButton),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem),
                new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ListItem)
            );
            bool hasOverlayOptions = false;
            foreach (var tier in new[] { overlays, plainLists }) {
                bool overlay = tier == overlays;
                // Stop before plainLists when probing, when plain-list fallback is disallowed, or once overlays yielded results.
                if (!overlay && (target == null || !allowPlainListFallback || best != null || hasOverlayOptions)) break;
                foreach (var menu in tier) {
                    if (IsCommandTimedOut()) return null;
                    bool isKnownModelOverlay = overlay && IsModelOverlayMenu(menu, scope);
                    AutomationElementCollection items;
                    try { items = menu.FindAll(TreeScope.Subtree, optCond); }
                    catch { continue; }
                    foreach (AutomationElement item in items) {
                        if (IsCommandTimedOut()) return null;
                        try {
                            if (CachedOffscreen(item)) continue;
                            var ct = item.Cached.ControlType;
                            string name = (item.Cached.Name ?? "").Trim();
                            if (name.Length == 0) continue;
                            string model = ParseModelFromLabel(name);
                            if (overlay && !hasOverlayOptions && (model != "" || isKnownModelOverlay)) {
                                hasOverlayOptions = true;
                                if (seenOptions != null) seenOptions.Clear();
                            }
                            if (seenOptions != null && ((overlay && (isKnownModelOverlay || model != ""))
                                    || (!overlay && !hasOverlayOptions && allowPlainListFallback && model != ""))
                                    && seenOptions.Count < 16 && !seenOptions.Contains(name)) seenOptions.Add(name);
                            if (model == "") continue;
                            if (target == null) return item;
                            if (model != target) continue;
                            bool enabled = CachedEnabled(item);
                            int score = (overlay ? 10 : 0)
                                + (ct == ControlType.RadioButton ? 4 : ct == ControlType.MenuItem ? 3 : 2)
                                + (enabled ? 1 : 0);
                            if (score <= bestScore) continue;
                            matchedEnabled = enabled;
                            matchedName = name;
                            bestScore = score;
                            best = item;
                            if (score == 15) return best;
                        } catch { continue; }
                    }
                }
            }
        }
        return best;
    }

    static AutomationElement FindModelOptionDocFirst(AutomationElement doc, AutomationElement winRoot, string target,
            List<string> seenOptions, out string matchedName, out bool matchedEnabled, bool allowPlainListFallback = true) {
        matchedName = "";
        matchedEnabled = false;
        if (IsCommandTimedOut()) return null;
        AutomationElement opt = FindModelOptionInScope(doc, target, seenOptions, out matchedName, out matchedEnabled, allowPlainListFallback);
        if (opt != null || winRoot == null || IsCommandTimedOut()) return opt;
        bool sameScope = false;
        try { sameScope = doc != null && Automation.Compare(doc, winRoot); } catch {}
        if (sameScope) return null;
        return FindModelOptionInScope(winRoot, target, seenOptions, out matchedName, out matchedEnabled, allowPlainListFallback);
    }

    static bool TryActivateOptionPattern(AutomationElement opt, string patternName) {
        bool attempted = false;
        return TryActivateOptionPatternDetailed(opt, patternName, ref attempted);
    }

    static bool TryActivateOptionPatternDetailed(AutomationElement opt, string patternName, ref bool attempted) {
        if (opt == null) return false;
        object pat = null;
        try {
            if (patternName == "SelectionItemPattern.Select") {
                if (!opt.TryGetCurrentPattern(SelectionItemPattern.Pattern, out pat)) return false;
                ((SelectionItemPattern)pat).Select();
            } else if (patternName == "InvokePattern.Invoke") {
                if (!opt.TryGetCurrentPattern(InvokePattern.Pattern, out pat)) return false;
                ((InvokePattern)pat).Invoke();
            } else if (patternName == "TogglePattern.Toggle") {
                if (!opt.TryGetCurrentPattern(TogglePattern.Pattern, out pat)) return false;
                ((TogglePattern)pat).Toggle();
            } else return false;
            return true;
        } catch { return false; }
        finally {
            if (pat != null) {
                // A provider can throw after dispatching the action.
                attempted = true;
                ReleaseCloakFocusNow();
            }
        }
    }

    static bool ActivateUiMode(AutomationElement btn) {
        bool attempted = false;
        if (TryActivateOptionPatternDetailed(btn, "TogglePattern.Toggle", ref attempted)) return true;
        if (TryActivateOptionPatternDetailed(btn, "SelectionItemPattern.Select", ref attempted)) return true;
        TryActivateOptionPatternDetailed(btn, "InvokePattern.Invoke", ref attempted);
        return attempted;
    }

    static bool TryParseFolderOption(string raw, out string label, out string normPath) {
        label = "";
        normPath = "";
        if (string.IsNullOrWhiteSpace(raw)) return false;
        // A root or UNC share can itself be the label. The lookahead leaves later paths visible.
        Match m = null;
        foreach (Match candidate in RE_FOLDER_OPTION_PATH.Matches(raw)) m = candidate;
        if (m == null) return false;
        normPath = NormPath(m.Groups[1].Value);
        if (string.IsNullOrEmpty(normPath)) return false;
        label = raw.Substring(0, m.Index).Trim();
        return true;
    }

    static bool IsMountedPathMatch(string targetNorm, string optionNorm) {
        if (string.IsNullOrEmpty(targetNorm) || string.IsNullOrEmpty(optionNorm)) return false;
        if (string.Equals(targetNorm, optionNorm, StringComparison.OrdinalIgnoreCase)) return true;
        string prefix = optionNorm.EndsWith("\\", StringComparison.Ordinal) ? optionNorm : optionNorm + "\\";
        return targetNorm.StartsWith(prefix, StringComparison.OrdinalIgnoreCase);
    }

    static bool IsFolderChipClass(string cls) {
        return HasAnyExactToken(cls, new string[] { "folder-chip" });
    }

    static bool HasFolderChipSelection(string cls) {
        return IsFolderChipClass(cls) && HasAnyExactToken(cls, new string[] { "has-selection" });
    }

    static int ScoreFolderChipButton(AutomationElement b, AutomationElement doc) {
        if (!IsFolderChipClass(b.Cached.ClassName) || IsInsideMessageOrSidebar(b, doc)) return -1;
        bool inInput = HasMarker(b, INPUT_MARKERS);
        if (!inInput) {
            foreach (var parent in Ancestors(b, doc)) {
                if (HasMarker(parent, INPUT_MARKERS)) { inInput = true; break; }
            }
        }
        return (inInput ? 4 : 0) + (CachedEnabled(b) ? 2 : 0) + (!CachedOffscreen(b) ? 1 : 0);
    }

    static AutomationElement FindFolderChipButton(AutomationElement doc, out string chipName, out string chipClass) {
        chipName = "";
        chipClass = "";
        if (doc == null || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        int bestScore = -1;
        try {
            using (MakeButtonCache().Activate()) {
                var btns = doc.FindAll(TreeScope.Subtree,
                    new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
                foreach (AutomationElement b in btns) {
                    if (IsCommandTimedOut()) return null;
                    try {
                        int score = ScoreFolderChipButton(b, doc);
                        if (score > bestScore) {
                            bestScore = score;
                            best = b;
                            chipName = (b.Cached.Name ?? "").Trim();
                            chipClass = b.Cached.ClassName ?? "";
                        }
                    } catch (ElementNotAvailableException) { continue; }
                    catch (InvalidOperationException) { continue; }
                    catch (COMException) { continue; }
                }
            }
        } catch {}
        return best;
    }

    static bool IsFolderMenuList(AutomationElement list, AutomationElement scope) {
        if (list == null) return false;
        try {
            if (CachedOffscreen(list)) return false;
            string cls = list.Cached.ClassName ?? "";
            string aid = list.Cached.AutomationId ?? "";
            bool matched = cls.IndexOf("connect-folder-list", StringComparison.OrdinalIgnoreCase) >= 0
                || (aid.IndexOf("connect-folder", StringComparison.OrdinalIgnoreCase) >= 0
                    && aid.IndexOf("listbox", StringComparison.OrdinalIgnoreCase) >= 0);
            if (!matched) return false;
            return !IsInsideMessageOrSidebar(list, scope);
        } catch { return false; }
    }

    static AutomationElementCollection FolderLists(AutomationElement scope) {
        return scope.FindAll(TreeScope.Subtree,
            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.List));
    }

    static bool HasVisibleFolderList(AutomationElement searchScope) {
        if (searchScope == null || IsCommandTimedOut()) return false;
        try {
            using (MakeButtonCache().Activate()) {
                foreach (AutomationElement list in FolderLists(searchScope)) {
                    if (IsCommandTimedOut()) return false;
                    if (IsFolderMenuList(list, searchScope)) return true;
                }
            }
        } catch {}
        return false;
    }

    static bool FolderListOpen(AutomationElement doc, AutomationElement searchScope) {
        return HasVisibleFolderList(doc) || (searchScope != doc && HasVisibleFolderList(searchScope));
    }

    static AutomationElement FindFolderOptionInScope(AutomationElement scope, string targetNorm,
            out bool listFound, out string matchedName, out string matchedLabel, out string matchedNorm,
            out bool matchedSelected, out bool matchedOffscreen) {
        listFound = false;
        matchedName = "";
        matchedLabel = "";
        matchedNorm = "";
        matchedSelected = false;
        matchedOffscreen = false;
        if (scope == null || string.IsNullOrEmpty(targetNorm) || IsCommandTimedOut()) return null;
        AutomationElement best = null;
        int bestLen = -1;
        bool bestVisible = false;
        try {
            using (MakeButtonCache().Activate()) {
                foreach (AutomationElement list in FolderLists(scope)) {
                    if (IsCommandTimedOut()) return null;
                    if (!IsFolderMenuList(list, scope)) continue;
                    listFound = true;
                    AutomationElementCollection items;
                    try {
                        items = list.FindAll(TreeScope.Subtree,
                            new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ListItem));
                    } catch { continue; }
                    foreach (AutomationElement item in items) {
                        if (IsCommandTimedOut()) return null;
                        try {
                            if (!CachedEnabled(item)) continue;
                            string itemCls = item.Cached.ClassName ?? "";
                            if (itemCls.IndexOf("add-folder", StringComparison.OrdinalIgnoreCase) >= 0) continue;
                            string name = (item.Cached.Name ?? "").Trim();
                            string label, optNorm;
                            if (!TryParseFolderOption(name, out label, out optNorm)) continue;
                            if (!IsMountedPathMatch(targetNorm, optNorm)) continue;
                            bool visible = !CachedOffscreen(item);
                            if (optNorm.Length < bestLen || (optNorm.Length == bestLen && (!visible || bestVisible))) continue;
                            bool isSelected = false;
                            object selPat;
                            if (item.TryGetCurrentPattern(SelectionItemPattern.Pattern, out selPat)) {
                                try { isSelected = ((SelectionItemPattern)selPat).Current.IsSelected; } catch {}
                            }
                            best = item;
                            bestLen = optNorm.Length;
                            bestVisible = visible;
                            matchedName = name;
                            matchedLabel = label;
                            matchedNorm = optNorm;
                            matchedSelected = isSelected;
                            matchedOffscreen = !visible;
                        } catch { continue; }
                    }
                }
            }
        } catch {}
        return best;
    }

    static ExpandCollapsePattern FolderChipPattern(AutomationElement doc, ref AutomationElement chip) {
        // The confirmation loop already refreshed the button. Only search again if it went stale.
        object pat;
        if (chip != null) {
            try {
                return chip.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat) ? (ExpandCollapsePattern)pat : null;
            } catch (ElementNotAvailableException) {}
            catch (InvalidOperationException) {}
            catch (COMException) {}
        }
        string name, cls;
        chip = FindFolderChipButton(doc, out name, out cls);
        return chip != null && chip.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out pat)
            ? (ExpandCollapsePattern)pat : null;
    }

    static bool IsFolderChipExpanded(AutomationElement doc, AutomationElement fallbackChip, AutomationElement searchScope) {
        try {
            var ecp = FolderChipPattern(doc, ref fallbackChip);
            if (ecp != null) {
                var state = ecp.Current.ExpandCollapseState;
                return state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded;
            }
        } catch {}
        return FolderListOpen(doc, searchScope);
    }

    static bool TryCollapseFolderChip(AutomationElement doc, AutomationElement fallbackChip, AutomationElement searchScope) {
        try {
            var ecp = FolderChipPattern(doc, ref fallbackChip);
            if (ecp == null) {
                return fallbackChip != null && FolderListOpen(doc, searchScope) && InvokeEl(fallbackChip);
            }
            var state = ecp.Current.ExpandCollapseState;
            if (state == ExpandCollapseState.Expanded || state == ExpandCollapseState.PartiallyExpanded) {
                ecp.Collapse();
                return true;
            }
        } catch {}
        return false;
    }
}
