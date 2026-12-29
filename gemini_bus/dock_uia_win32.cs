using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

partial class GeminiDockUiaHelper {
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint dwDesiredAccess, bool bInheritHandle, uint dwProcessId);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);
    [DllImport("kernel32.dll")]
    static extern void SetLastError(uint dwErrCode);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);
    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern bool QueryFullProcessImageNameW(IntPtr process, uint flags, StringBuilder path, ref int size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetProcessTimes(IntPtr hProcess,
        out System.Runtime.InteropServices.ComTypes.FILETIME lpCreationTime,
        out System.Runtime.InteropServices.ComTypes.FILETIME lpExitTime,
        out System.Runtime.InteropServices.ComTypes.FILETIME lpKernelTime,
        out System.Runtime.InteropServices.ComTypes.FILETIME lpUserTime);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool LockFileEx(Microsoft.Win32.SafeHandles.SafeFileHandle hFile, uint dwFlags, uint dwReserved,
        uint nNumberOfBytesToLockLow, uint nNumberOfBytesToLockHigh, ref OVERLAPPED lpOverlapped);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UnlockFileEx(Microsoft.Win32.SafeHandles.SafeFileHandle hFile, uint dwReserved,
        uint nNumberOfBytesToLockLow, uint nNumberOfBytesToLockHigh, ref OVERLAPPED lpOverlapped);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(Microsoft.Win32.SafeHandles.SafeFileHandle hFile,
        out BY_HANDLE_FILE_INFORMATION lpFileInformation);
    const uint SYNCHRONIZE = 0x00100000;
    const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
    const uint STILL_ACTIVE = 259;
    const uint WAIT_OBJECT_0 = 0x00000000;
    const uint WAIT_TIMEOUT = 258;
    const int ERROR_ACCESS_DENIED = 5;
    const int ERROR_LOCK_VIOLATION = 33;
    const int ERROR_INVALID_PARAMETER = 87;
    const int ERROR_INVALID_WINDOW_HANDLE = 1400;
    const uint LOCKFILE_FAIL_IMMEDIATELY = 0x00000001;
    const uint LOCKFILE_EXCLUSIVE_LOCK = 0x00000002;

    [DllImport("user32.dll")]
    static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")]
    static extern bool EnumChildWindows(IntPtr hWndParent, EnumWindowsProc lpEnumFunc, IntPtr lParam);
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
    [DllImport("user32.dll")]
    static extern bool GetWindowPlacement(IntPtr hWnd, ref WINDOWPLACEMENT placement);
    [DllImport("user32.dll")]
    static extern bool SetWindowPlacement(IntPtr hWnd, [In] ref WINDOWPLACEMENT lpwndpl);
    [DllImport("user32.dll")]
    static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
    [DllImport("user32.dll")]
    static extern uint MapVirtualKey(uint uCode, uint uMapType);
    [DllImport("user32.dll")]
    static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam, uint fuFlags, uint uTimeout, out IntPtr lpdwResult);
    [DllImport("user32.dll")]
    static extern bool PostMessage(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")]
    static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")]
    static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")]
    static extern bool RedrawWindow(IntPtr hWnd, IntPtr updateRect, IntPtr updateRegion, uint flags);
    [DllImport("user32.dll")]
    static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LASTINPUTINFO info);
    [DllImport("user32.dll")]
    static extern bool GetGUIThreadInfo(uint threadId, ref GUITHREADINFO info);
    [DllImport("imm32.dll")]
    static extern IntPtr ImmGetDefaultIMEWnd(IntPtr hwnd);
    [DllImport("user32.dll")]
    static extern bool LockSetForegroundWindow(uint uLockCode);
    [DllImport("user32.dll")]
    static extern bool AllowSetForegroundWindow(uint dwProcessId);
    [DllImport("user32.dll")]
    static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("kernel32.dll")]
    static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")]
    static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool IsWindow(IntPtr hWnd);
    [DllImport("user32.dll", EntryPoint = "GetWindowLong", SetLastError = true)]
    static extern int GetWindowLong32(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtr", SetLastError = true)]
    static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll", EntryPoint = "SetWindowLong", SetLastError = true)]
    static extern int SetWindowLong32(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll", EntryPoint = "SetWindowLongPtr", SetLastError = true)]
    static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetLayeredWindowAttributes(IntPtr hWnd, uint crKey, byte bAlpha, uint dwFlags);
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool GetLayeredWindowAttributes(IntPtr hWnd, out uint pcrKey, out byte pbAlpha, out uint pdwFlags);
    [DllImport("dwmapi.dll")]
    static extern int DwmGetWindowAttribute(IntPtr hwnd, uint attribute, out int value, int size);
    [DllImport("user32.dll")]
    static extern bool SetProcessDpiAwarenessContext(IntPtr dpiContext);
    [DllImport("shcore.dll")]
    static extern int SetProcessDpiAwareness(int value);
    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")]
    static extern short GetAsyncKeyState(int vKey);

    [StructLayout(LayoutKind.Sequential)]
    struct OVERLAPPED {
        public IntPtr Internal;
        public IntPtr InternalHigh;
        public uint Offset;
        public uint OffsetHigh;
        public IntPtr hEvent;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct BY_HANDLE_FILE_INFORMATION {
        public uint FileAttributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME CreationTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastAccessTime;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWriteTime;
        public uint VolumeSerialNumber;
        public uint FileSizeHigh;
        public uint FileSizeLow;
        public uint NumberOfLinks;
        public uint FileIndexHigh;
        public uint FileIndexLow;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO { public uint cbSize, dwTime; }
    [StructLayout(LayoutKind.Sequential)]
    struct GUITHREADINFO {
        public uint cbSize, flags;
        public IntPtr hwndActive, hwndFocus, hwndCapture, hwndMenuOwner, hwndMoveSize, hwndCaret;
        public RECT rcCaret;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct POINT { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)]
    struct WINDOWPLACEMENT {
        public int length, flags, showCmd;
        public POINT ptMinPosition, ptMaxPosition;
        public RECT rcNormalPosition;
    }

    static readonly IntPtr HWND_BOTTOM = new IntPtr(1);
    static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
    static readonly IntPtr HWND_NOTOPMOST = new IntPtr(-2);
    const int GWL_EXSTYLE = -20;
    const long WS_EX_TOPMOST = 0x00000008L;
    const long WS_EX_TRANSPARENT = 0x00000020L;
    const long WS_EX_TOOLWINDOW = 0x00000080L;
    const long WS_EX_LAYERED = 0x00080000L;
    const long WS_EX_NOACTIVATE = 0x08000000L;
    const long PRIMARY_CLOAK_EX_MASK = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE;
    const uint LWA_ALPHA = 0x00000002;
    static readonly IntPtr DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = new IntPtr(-4);
    const int PROCESS_PER_MONITOR_DPI_AWARE = 2;
    const uint SWP_NOSIZE = 0x0001;
    const uint SWP_NOMOVE = 0x0002;
    const uint SWP_NOACTIVATE = 0x0010;
    const uint SWP_FRAMECHANGED = 0x0020;
    const uint SWP_SHOWWINDOW = 0x0040;
    const uint SWP_NOOWNERZORDER = 0x0200;
    const uint RDW_INVALIDATE = 0x0001, RDW_ALLCHILDREN = 0x0080, RDW_FRAME = 0x0400;
    const uint WM_GETOBJECT = 0x003D;
    const uint WM_KEYDOWN = 0x0100;
    const uint WM_KEYUP = 0x0101;
    const uint WM_CHAR = 0x0102;
    const uint WM_IME_CONTROL = 0x0283;
    const uint GUI_INMOVESIZE = 0x0002;
    const uint GUI_INMENUMODE = 0x0004;
    const uint GUI_SYSTEMMENUMODE = 0x0008;
    const uint GUI_POPUPMENUMODE = 0x0010;
    const uint GW_HWNDPREV = 3;
    const int WPF_RESTORETOMAXIMIZED = 0x0002;
    const int SW_SHOWMAXIMIZED = 3;
    const int SW_HIDE = 0;
    const int SW_SHOWNOACTIVATE = 4;
    const int SW_SHOWMINNOACTIVE = 7;
    const int SW_SHOWNA = 8;
    const uint LSFW_LOCK = 1;
    const uint LSFW_UNLOCK = 2;
    const int VK_SHIFT = 0x10;
    const int VK_CONTROL = 0x11;
    const int VK_MENU = 0x12;
    const int VK_LWIN = 0x5B;
    const int VK_RWIN = 0x5C;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct WIN32_FIND_DATAW {
        public uint dwFileAttributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME ftCreationTime, ftLastAccessTime, ftLastWriteTime;
        public uint nFileSizeHigh, nFileSizeLow, dwReserved0, dwReserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string cFileName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string cAlternateFileName;
    }

    const uint FILE_ATTRIBUTE_DIRECTORY = 0x10;
    const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x400;
    static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    static extern IntPtr FindFirstFileW(string path, out WIN32_FIND_DATAW data);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FindClose(IntPtr handle);

    static string NormPath(string p) {
        if (string.IsNullOrEmpty(p)) return "";
        string path = p.Trim().Trim('"').Replace('/', '\\');
        if (path.StartsWith(@"\\?\unc\", StringComparison.OrdinalIgnoreCase)) path = @"\\" + path.Substring(8);
        else if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) path = path.Substring(4);
        try {
            if (Path.IsPathRooted(path)) path = Path.GetFullPath(path);
        } catch {}
        path = path.ToLowerInvariant();
        string trimmed = path.TrimEnd('\\');
        return trimmed.Length == 2 && trimmed[1] == ':' && path.Length > 2 ? trimmed + "\\" : trimmed;
    }

    static List<string> SplitCmdLine(string cmdLine) {
        // Keep quoted path fragments together, including a trailing slash before the closing quote.
        var args = new List<string>();
        foreach (Match m in Regex.Matches(cmdLine ?? "", @"(?:[^\s""]|""[^""]*"")+")) {
            args.Add(m.Value.Replace("\"", ""));
        }
        return args;
    }

    static bool TryExtractUserDataDir(string cmdLine, out string normDir) {
        const string flag = "--user-data-dir";
        var args = SplitCmdLine(cmdLine);
        normDir = "";
        for (int i = args.Count - 1; i >= 0; i--) {
            if (args[i].StartsWith(flag + "=", StringComparison.OrdinalIgnoreCase)) {
                normDir = NormPath(args[i].Substring(flag.Length + 1));
            } else if (string.Equals(args[i], flag, StringComparison.OrdinalIgnoreCase)) {
                if (i + 1 < args.Count && !args[i + 1].StartsWith("--", StringComparison.Ordinal))
                    normDir = NormPath(args[i + 1]);
            } else continue;
            return normDir.Length != 0;
        }
        return false;
    }

    static bool HasAnyUserDataDir(string cmdLine) {
        return SplitCmdLine(cmdLine).Exists(arg => string.Equals(arg, "--user-data-dir", StringComparison.OrdinalIgnoreCase)
            || arg.StartsWith("--user-data-dir=", StringComparison.OrdinalIgnoreCase));
    }

    static bool HasProcessTypeFlag(string cmdLine) {
        return SplitCmdLine(cmdLine).Exists(arg => string.Equals(arg, "--type", StringComparison.OrdinalIgnoreCase)
            || arg.StartsWith("--type=", StringComparison.OrdinalIgnoreCase));
    }

    static bool TryQueryGeminiProcesses(out List<Tuple<int, int, string>> all, out string wmiError) {
        all = new List<Tuple<int, int, string>>();
        wmiError = "";
        try {
            using (var searcher = new ManagementObjectSearcher(
                "SELECT ProcessId, ParentProcessId, CommandLine FROM Win32_Process WHERE Name = 'Gemini.exe'")) {
                int wmiTimeoutMs = 5000;
                if (_cmdBudgetMs > 0) {
                    int rem = RemainingCommandMs();
                    if (rem <= 0) {
                        wmiError = "wmi_timeout";
                        return false;
                    }
                    wmiTimeoutMs = Math.Min(5000, Math.Max(200, rem));
                }
                searcher.Options.Timeout = TimeSpan.FromMilliseconds(wmiTimeoutMs);
                searcher.Options.ReturnImmediately = true;
                using (var results = searcher.Get()) {
                    foreach (ManagementBaseObject mbo in results) {
                        using (mbo) {
                            int pid = Convert.ToInt32(mbo["ProcessId"]);
                            int ppid = Convert.ToInt32(mbo["ParentProcessId"]);
                            string cl = mbo["CommandLine"] as string ?? "";
                            all.Add(Tuple.Create(pid, ppid, cl));
                        }
                        if (IsCommandTimedOut()) {
                            wmiError = "wmi_timeout";
                            return false;
                        }
                    }
                }
            }
        } catch (Exception ex) {
            wmiError = ex.Message;
            return false;
        }
        return true;
    }

    static Dictionary<string, object> FindPrimaryProcs() {
        if (IsCommandTimedOut()) return CommandTimedOutResult("查询 Gemini 进程超时。");
        string appDataGemini = NormPath(System.IO.Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "Gemini"));
        List<Tuple<int, int, string>> all;
        string wmiError;
        if (!TryQueryGeminiProcesses(out all, out wmiError)) {
            if (IsCommandTimedOut()) return CommandTimedOutResult("查询 Gemini 进程超时。");
            return new Dictionary<string, object> { { "ok", false }, { "error", "wmi_query_failed" }, { "message", wmiError } };
        }
        return CheckProcessAccess(SelectPrimaryProcs(all, appDataGemini), all, appDataGemini);
    }

    static Dictionary<string, object> CheckProcessAccess(Dictionary<string, object> res,
            List<Tuple<int, int, string>> all, string appDataGemini) {
        if (((List<int>)res["pids"]).Count != 0) return res;
        if (all.Count == 0) {
            Process[] processes = Process.GetProcessesByName("Gemini");
            try {
                if (processes.Length == 0) return res;
            } finally {
                foreach (Process p in processes) p.Dispose();
            }
        } else {
            if (!all.Exists(t => string.IsNullOrWhiteSpace(t.Item3))) return res;
            HashSet<int> explicitMatches;
            var excluded = OtherProfilePids(all, appDataGemini, out explicitMatches);
            if (!all.Exists(t => string.IsNullOrWhiteSpace(t.Item3) && !excluded.Contains(t.Item1))) return res;
        }
        return new Dictionary<string, object> {
            { "ok", false }, { "error", "process_access_denied" },
            { "message", "无法读取 Gemini.exe 的启动参数，请检查 Gemini Desktop 是否以管理员身份运行。" }
        };
    }

    static HashSet<int> OtherProfilePids(List<Tuple<int, int, string>> all, string appDataGemini,
            out HashSet<int> explicitMatches) {
        // Renderers may omit --user-data-dir. Exclude descendants of known other profiles.
        var excluded = new HashSet<int>();
        appDataGemini = NormPath(appDataGemini);
        explicitMatches = new HashSet<int>();
        foreach (var t in all) {
            string dir;
            if (TryExtractUserDataDir(t.Item3, out dir)) {
                if (dir == appDataGemini) explicitMatches.Add(t.Item1);
                else excluded.Add(t.Item1);
            }
        }
        bool changed;
        do {
            changed = false;
            foreach (var t in all) {
                if (excluded.Contains(t.Item2) && !explicitMatches.Contains(t.Item1))
                    changed |= excluded.Add(t.Item1);
            }
        } while (changed);
        return excluded;
    }

    // gemini_bus/cli.py:_primary_gemini_running mirrors these process-tree rules. Keep both in sync.
    static Dictionary<string, object> SelectPrimaryProcs(List<Tuple<int, int, string>> all, string appDataGemini) {
        HashSet<int> explicitPrimary;
        var excluded = OtherProfilePids(all, appDataGemini, out explicitPrimary);
        bool changed;
        var matched = new HashSet<int>();
        foreach (var t in all) {
            string cl = (t.Item3 ?? "").Trim();
            if (excluded.Contains(t.Item1) || cl.Length == 0) continue;
            if (explicitPrimary.Contains(t.Item1) || (!HasProcessTypeFlag(cl) && !HasAnyUserDataDir(cl)))
                matched.Add(t.Item1);
        }
        do {
            changed = false;
            foreach (var t in all) {
                if (matched.Contains(t.Item2) && !excluded.Contains(t.Item1))
                    changed |= matched.Add(t.Item1);
            }
        } while (changed);

        return SelectedProcesses(all, matched);
    }

    static Dictionary<string, object> SelectedProcesses(List<Tuple<int, int, string>> all, HashSet<int> matched) {
        var pidList = new List<int>(matched);
        pidList.Sort();
        int rootPid = 0;
        foreach (var t in all) {
            if (!matched.Contains(t.Item1) || string.IsNullOrWhiteSpace(t.Item3) || HasProcessTypeFlag(t.Item3)) continue;
            if (rootPid == 0) rootPid = t.Item1;
            if (!matched.Contains(t.Item2)) {
                rootPid = t.Item1;
                break;
            }
        }
        if (rootPid == 0 && pidList.Count > 0) rootPid = pidList[0];
        return new Dictionary<string, object> { { "ok", true }, { "root_pid", rootPid }, { "pids", pidList } };
    }

    static void PokeAccessibility(IntPtr hWnd) {
        if (IsCommandTimedOut()) return;
        int remMain = RemainingCommandMs();
        if (remMain <= 0) return;
        uint mainTimeout = (uint)Math.Min(250, remMain);
        IntPtr res;
        SendMessageTimeout(hWnd, WM_GETOBJECT, IntPtr.Zero, new IntPtr(-25), 2, mainTimeout, out res);
        if (IsCommandTimedOut()) return;
        EnumChildWindows(hWnd, (ch, lp) => {
            if (IsCommandTimedOut()) return false;
            var cls = new StringBuilder(128);
            GetClassName(ch, cls, cls.Capacity);
            if (cls.ToString() == "Chrome_RenderWidgetHostHWND") {
                int remChild = RemainingCommandMs();
                if (remChild <= 0) return false;
                uint childTimeout = (uint)Math.Min(200, remChild);
                IntPtr cr;
                SendMessageTimeout(ch, WM_GETOBJECT, IntPtr.Zero, new IntPtr(-25), 2, childTimeout, out cr);
            }
            return !IsCommandTimedOut();
        }, IntPtr.Zero);
    }

    static bool GetNormalWindowRect(IntPtr hWnd, out RECT rect) {
        if (IsIconic(hWnd)) {
            var wp = new WINDOWPLACEMENT { length = Marshal.SizeOf(typeof(WINDOWPLACEMENT)) };
            if (GetWindowPlacement(hWnd, ref wp)) {
                rect = wp.rcNormalPosition;
                return true;
            }
        }
        return GetWindowRect(hWnd, out rect);
    }

    static bool IsPrimaryMainWindowMeta(string clsName, string title, int w, int h, long exStyle) {
        if (clsName != "Chrome_WidgetWin_1" || w < 400 || h < 300) return false;
        if (!string.IsNullOrEmpty(title) && RE_MINI_TITLE.IsMatch(title.Trim())) return false;
        if ((exStyle & WS_EX_TOOLWINDOW) != 0) return false;
        return true;
    }

    static IntPtr MakeKeyLParam(uint vk, bool keyUp) {
        uint scan = MapVirtualKey(vk, 0) & 0xFF;
        uint lp = 1u | (scan << 16);
        if ((vk >= 0x21 && vk <= 0x28) || vk == 0x2D || vk == 0x2E) lp |= 0x01000000u;
        if (keyUp) lp |= 0xC0000000u;
        return IntPtr.Size == 8 ? new IntPtr((long)lp) : new IntPtr(unchecked((int)lp));
    }

    static bool HasSingleInsertedSpace(string before, string after) {
        if (before == null || after == null || after.Length != before.Length + 1) return false;
        int i = 0;
        while (i < before.Length && before[i] == after[i]) i++;
        return after[i] == ' ' && after.Remove(i, 1) == before;
    }

    static bool AnyModifierKeyDown() {
        return (GetAsyncKeyState(VK_CONTROL) & 0x8000) != 0
            || (GetAsyncKeyState(VK_SHIFT) & 0x8000) != 0
            || (GetAsyncKeyState(VK_MENU) & 0x8000) != 0
            || (GetAsyncKeyState(VK_LWIN) & 0x8000) != 0
            || (GetAsyncKeyState(VK_RWIN) & 0x8000) != 0;
    }

    static bool CanNudgeRenderer(IntPtr mainHwnd, IntPtr renderer) {
        long exStyle;
        int exErr;
        if (!TryGetExStyle(mainHwnd, out exStyle, out exErr)) return false;
        int alpha = GetWindowAlpha(mainHwnd);
        if (alpha < 0 || GetForegroundWindow() != mainHwnd || IsPrimaryWindowCurrentlyCloaked(exStyle, alpha))
            return false;
        if (AnyModifierKeyDown()) return false;
        uint pid;
        uint tid = GetWindowThreadProcessId(renderer, out pid);
        var gui = new GUITHREADINFO { cbSize = (uint)Marshal.SizeOf(typeof(GUITHREADINFO)) };
        if (tid == 0 || !GetGUIThreadInfo(tid, ref gui)
                || (gui.flags & (GUI_INMENUMODE | GUI_POPUPMENUMODE | GUI_SYSTEMMENUMODE | GUI_INMOVESIZE)) != 0
                || (gui.hwndFocus != renderer && gui.hwndFocus != mainHwnd)) return false;
        IntPtr imeWnd = ImmGetDefaultIMEWnd(renderer), imeRes;
        if (imeWnd != IntPtr.Zero && (SendMessageTimeout(imeWnd, WM_IME_CONTROL, new IntPtr(0x0005 /* IMC_GETOPENSTATUS */),
                IntPtr.Zero, 2, 100, out imeRes) == IntPtr.Zero || imeRes != IntPtr.Zero)) return false;
        var last = new LASTINPUTINFO { cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO)) };
        return GetLastInputInfo(ref last) && unchecked((uint)Environment.TickCount - last.dwTime) >= 1500u
            && !AnyModifierKeyDown() && GetForegroundWindow() == mainHwnd;
    }

    static uint GetWindowPid(IntPtr hWnd) {
        if (hWnd == IntPtr.Zero) return 0;
        uint pid;
        GetWindowThreadProcessId(hWnd, out pid);
        return pid;
    }

    static bool TryGetExStyle(IntPtr hWnd, out long exStyle, out int winError) {
        exStyle = 0;
        winError = 0;
        if (hWnd == IntPtr.Zero || !IsWindow(hWnd)) {
            winError = ERROR_INVALID_WINDOW_HANDLE;
            return false;
        }
        SetLastError(0);
        long val = IntPtr.Size == 8
            ? GetWindowLongPtr64(hWnd, GWL_EXSTYLE).ToInt64()
            : (long)(uint)GetWindowLong32(hWnd, GWL_EXSTYLE);
        int err = Marshal.GetLastWin32Error();
        if (val == 0 && err != 0) {
            winError = err;
            return false;
        }
        exStyle = val;
        return true;
    }

    static bool TrySetExStyle(IntPtr hWnd, long exStyle, out int winError) {
        winError = 0;
        if (hWnd == IntPtr.Zero || !IsWindow(hWnd)) {
            winError = ERROR_INVALID_WINDOW_HANDLE;
            return false;
        }
        SetLastError(0);
        IntPtr prev = IntPtr.Size == 8
            ? SetWindowLongPtr64(hWnd, GWL_EXSTYLE, new IntPtr(exStyle))
            : new IntPtr(SetWindowLong32(hWnd, GWL_EXSTYLE, unchecked((int)exStyle)));
        int err = Marshal.GetLastWin32Error();
        if (prev == IntPtr.Zero && err != 0) {
            winError = err;
            return false;
        }
        return true;
    }

    static long GetExStyle(IntPtr hWnd) {
        long exStyle;
        int err;
        return TryGetExStyle(hWnd, out exStyle, out err) ? exStyle : 0L;
    }

    static bool TryGetWindowAlpha(IntPtr hWnd, out int alpha, out int winError) {
        alpha = -1;
        long exStyle;
        if (!TryGetExStyle(hWnd, out exStyle, out winError)) return false;
        if ((exStyle & WS_EX_LAYERED) == 0) {
            alpha = 255;
            return true;
        }
        uint crKey, dwFlags;
        byte bAlpha;
        SetLastError(0);
        if (!GetLayeredWindowAttributes(hWnd, out crKey, out bAlpha, out dwFlags)) {
            int err = Marshal.GetLastWin32Error();
            if ((err == ERROR_INVALID_PARAMETER || err == 0)
                    && (exStyle & PRIMARY_CLOAK_EX_MASK) != PRIMARY_CLOAK_EX_MASK
                    && IsWindow(hWnd)) {
                winError = 0;
                alpha = 255;
                return true;
            }
            winError = err;
            return false;
        }
        alpha = (dwFlags & LWA_ALPHA) != 0 ? (int)bAlpha : 255;
        return true;
    }

    static int GetWindowAlpha(IntPtr hWnd) {
        int alpha, err;
        TryGetWindowAlpha(hWnd, out alpha, out err);
        return alpha;
    }

    static long ComputePrimaryCloakExStyle(long currentExStyle) {
        return currentExStyle | PRIMARY_CLOAK_EX_MASK;
    }

    static bool IsPrimaryCloakedExStyle(long exStyle, int alpha) {
        return (exStyle & WS_EX_LAYERED) != 0 && alpha == 0 && (exStyle & WS_EX_TOOLWINDOW) == 0;
    }

    static bool IsPrimaryWindowCurrentlyCloaked(long exStyle, int alpha) {
        return IsPrimaryCloakedExStyle(exStyle, alpha)
            || ((exStyle & PRIMARY_CLOAK_EX_MASK) == PRIMARY_CLOAK_EX_MASK && (exStyle & WS_EX_TOOLWINDOW) == 0);
    }

    static long SanitizePrimaryOrigExStyle(long exStyle, int alpha) {
        return IsPrimaryWindowCurrentlyCloaked(exStyle, alpha)
            ? exStyle & ~(PRIMARY_CLOAK_EX_MASK | WS_EX_TOPMOST) : exStyle;
    }

    static long ComputePrimaryRestoreExStyle(long origExStyle, long currentExStyle) {
        if (origExStyle < 0 || (origExStyle & (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)) != 0) {
            return (origExStyle < 0 ? currentExStyle : origExStyle) & ~(PRIMARY_CLOAK_EX_MASK | WS_EX_TOPMOST);
        }
        return origExStyle & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST);
    }

    static bool IsCloakedPrimaryWindow(IntPtr hWnd) {
        if (hWnd == IntPtr.Zero || !IsWindow(hWnd) || !IsWindowVisible(hWnd) || IsIconic(hWnd)) return false;
        long exStyle;
        int err;
        if (!TryGetExStyle(hWnd, out exStyle, out err)) return false;
        return IsPrimaryWindowCurrentlyCloaked(exStyle, GetWindowAlpha(hWnd));
    }

    static IntPtr FindPrimaryMainHwnd(HashSet<uint> pids) {
        var eligible = new HashSet<IntPtr>();
        bool visibleOnly = false;
        IntPtr best = IntPtr.Zero;
        int bestScore = -1;
        long bestArea = 0;
        EnumWindows((hWnd, lp) => {
            if (!pids.Contains(GetWindowPid(hWnd))) return true;
            bool visible = IsWindowVisible(hWnd);
            if (visibleOnly && !visible) return true;
            RECT r;
            if (!GetNormalWindowRect(hWnd, out r)) return true;
            int w = r.Right - r.Left, h = r.Bottom - r.Top;
            var buf = new StringBuilder(256);
            GetClassName(hWnd, buf, buf.Capacity);
            string clsName = buf.ToString();
            GetWindowText(hWnd, buf, buf.Capacity);
            string title = buf.ToString().Trim();
            long exStyle = GetExStyle(hWnd);
            if (!IsPrimaryMainWindowMeta(clsName, title, w, h, exStyle)) return true;
            if (visible && !visibleOnly) {
                visibleOnly = true;
                eligible.Clear();
                best = IntPtr.Zero;
                bestScore = -1;
                bestArea = 0;
            }
            eligible.Add(hWnd);
            int score = (w >= 800 && h >= 600) ? 8 : 0;
            if (string.Equals(title, "Gemini", StringComparison.OrdinalIgnoreCase)) score += 4;
            else if (title.IndexOf("Gemini", StringComparison.OrdinalIgnoreCase) >= 0) score += 2;
            if ((exStyle & WS_EX_TOPMOST) == 0) score++;
            long area = (long)w * h;
            if (score > bestScore || (score == bestScore && area > bestArea)) {
                best = hWnd;
                bestScore = score;
                bestArea = area;
            }
            return true;
        }, IntPtr.Zero);
        if (eligible.Count <= 1) return best;
        if (IsCommandTimedOut()) return IntPtr.Zero;
        IntPtr primaryWinHwnd;
        var cand = FindMainDoc(pids, out primaryWinHwnd);
        if (IsCommandTimedOut()) return IntPtr.Zero;
        if (cand != null && cand.Score >= 40 && eligible.Contains(cand.Hwnd)) return cand.Hwnd;
        return best;
    }

    static bool IsPrimaryWindowClassAndTitle(IntPtr hWnd) {
        var cls = new StringBuilder(128);
        GetClassName(hWnd, cls, cls.Capacity);
        if (cls.ToString() != "Chrome_WidgetWin_1") return false;
        var title = new StringBuilder(256);
        GetWindowText(hWnd, title, title.Capacity);
        return !RE_MINI_TITLE.IsMatch(title.ToString().Trim());
    }

    static IntPtr FindCloakedPrimaryHwnd(HashSet<uint> pids) {
        IntPtr found = IntPtr.Zero;
        EnumWindows((hWnd, lp) => {
            if (!pids.Contains(GetWindowPid(hWnd)) || !IsPrimaryWindowClassAndTitle(hWnd)) return true;
            if (!IsPrimaryWindowCurrentlyCloaked(GetExStyle(hWnd), GetWindowAlpha(hWnd))) return true;
            RECT r;
            if (GetNormalWindowRect(hWnd, out r) && (r.Right - r.Left) >= 400 && (r.Bottom - r.Top) >= 300) {
                found = hWnd;
                return !IsWindowVisible(hWnd);
            }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    static bool CanAnchor(IntPtr candidate, bool wasTopmost) {
        if (!IsWindow(candidate) || !IsWindowVisible(candidate)) return false;
        long style;
        int err;
        if (!TryGetExStyle(candidate, out style, out err)) return false;
        int alpha = GetWindowAlpha(candidate);
        if (alpha < 0 || (((style & WS_EX_TOPMOST) != 0) != wasTopmost) || (style & WS_EX_TOOLWINDOW) != 0
                || IsPrimaryWindowCurrentlyCloaked(style, alpha)) return false;
        RECT rect;
        if (!GetWindowRect(candidate, out rect) || rect.Right <= rect.Left || rect.Bottom <= rect.Top) return false;
        int cloaked;
        return DwmGetWindowAttribute(candidate, 14 /* DWMWA_CLOAKED */, out cloaked, sizeof(int)) != 0 || cloaked == 0;
    }

    static IntPtr PreviousAnchor(IntPtr hwnd, bool wasTopmost) {
        var seen = new HashSet<IntPtr> { hwnd };
        for (IntPtr prev = GetWindow(hwnd, GW_HWNDPREV); prev != IntPtr.Zero && seen.Add(prev);
                prev = GetWindow(prev, GW_HWNDPREV)) {
            if (CanAnchor(prev, wasTopmost)) return prev;
        }
        return IntPtr.Zero;
    }

    static void RestoreZOrder(IntPtr hwnd, IntPtr prev, bool wasTopmost, uint flags) {
        // Both normal completion and watchdog recovery can race a change of topmost band.
        if (wasTopmost && (GetExStyle(hwnd) & WS_EX_TOPMOST) == 0)
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags);
        IntPtr anchor = wasTopmost ? HWND_TOPMOST : HWND_BOTTOM;
        if (prev != IntPtr.Zero && prev != hwnd && CanAnchor(prev, wasTopmost)
                && ((GetExStyle(prev) & WS_EX_TOPMOST) != 0) == wasTopmost) anchor = prev;
        SetWindowPos(hwnd, anchor, 0, 0, 0, 0, flags);
        if (wasTopmost && (GetExStyle(hwnd) & WS_EX_TOPMOST) == 0)
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags);
        else if (!wasTopmost && (GetExStyle(hwnd) & WS_EX_TOPMOST) != 0)
            SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags);
    }

    static IntPtr _cloakHwnd = IntPtr.Zero;
    static IntPtr _cloakPrevFg = IntPtr.Zero;
    static HashSet<uint> _cloakPids = null;
    static bool _cloakFgLocked = false;

    static bool IsDwmCloaked(IntPtr hWnd) {
        int cloaked;
        return DwmGetWindowAttribute(hWnd, 14 /* DWMWA_CLOAKED */, out cloaked, sizeof(int)) == 0 && cloaked != 0;
    }

    static bool IsValidNonGeminiForeground(IntPtr hWnd, HashSet<uint> pids) {
        if (hWnd == IntPtr.Zero || !IsWindow(hWnd) || !IsWindowVisible(hWnd) || IsIconic(hWnd)) return false;
        uint pid = GetWindowPid(hWnd);
        if (pid == 0 || (pids != null && pids.Contains(pid))) return false;
        long exStyle;
        int err;
        if (!TryGetExStyle(hWnd, out exStyle, out err)) return false;
        if ((exStyle & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT)) != 0) return false;
        if ((exStyle & WS_EX_LAYERED) != 0 && GetWindowAlpha(hWnd) <= 0) return false;
        if (IsDwmCloaked(hWnd)) return false;
        return true;
    }

    static void ReleaseCloakFocusNow() {
        if (_cloakHwnd != IntPtr.Zero && _cloakPids != null) {
            IntPtr curFg = GetForegroundWindow();
            if (curFg != _cloakPrevFg && IsValidNonGeminiForeground(curFg, _cloakPids)) {
                _cloakPrevFg = curFg;
            }
            GuardCloakAfterAction(_cloakHwnd, _cloakPrevFg, _cloakPids);
        }
    }

    static void SleepGuardingCloak(int totalMs) {
        if (totalMs <= 0) return;
        if (_cmdBudgetMs > 0) {
            int remBudget = RemainingCommandMs();
            if (remBudget <= 0) {
                ReleaseCloakFocusNow();
                return;
            }
            totalMs = Math.Min(totalMs, remBudget);
        }
        if (_cloakHwnd == IntPtr.Zero || _cloakPids == null) {
            Thread.Sleep(totalMs);
            return;
        }
        var sw = Stopwatch.StartNew();
        while (sw.ElapsedMilliseconds < totalMs && !IsCommandTimedOut()) {
            ReleaseCloakFocusNow();
            int rem = totalMs - (int)sw.ElapsedMilliseconds;
            if (rem <= 0) break;
            Thread.Sleep(Math.Min(10, rem));
        }
        ReleaseCloakFocusNow();
    }

    static void RestoreForegroundWithAttach(IntPtr hwnd, IntPtr prevFg, HashSet<uint> pids, bool toBottom = false) {
        IntPtr curFg = GetForegroundWindow();
        if (curFg == IntPtr.Zero || !pids.Contains(GetWindowPid(curFg))) {
            if (toBottom) {
                SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER);
            }
            return;
        }
        if (_cloakFgLocked) LockSetForegroundWindow(LSFW_UNLOCK);
        uint myTid = GetCurrentThreadId();
        uint dummyPid;
        uint curFgTid = GetWindowThreadProcessId(curFg, out dummyPid);
        uint prevPid = (prevFg != IntPtr.Zero && IsWindow(prevFg)) ? GetWindowPid(prevFg) : 0;
        long prevEx;
        int prevExErr;
        bool hasPrev = prevPid != 0 && IsWindowVisible(prevFg) && !IsIconic(prevFg)
            && !pids.Contains(prevPid) && !IsDwmCloaked(prevFg)
            && TryGetExStyle(prevFg, out prevEx, out prevExErr)
            && (prevEx & (WS_EX_NOACTIVATE | WS_EX_TRANSPARENT)) == 0
            && ((prevEx & WS_EX_LAYERED) == 0 || GetWindowAlpha(prevFg) > 0);
        uint prevFgTid = hasPrev ? GetWindowThreadProcessId(prevFg, out dummyPid) : 0;
        bool attachedCur = false;
        bool attachedPrev = false;
        try {
            if (curFgTid != 0 && curFgTid != myTid) {
                attachedCur = AttachThreadInput(myTid, curFgTid, true);
            }
            if (prevFgTid != 0 && prevFgTid != myTid && prevFgTid != curFgTid) {
                attachedPrev = AttachThreadInput(myTid, prevFgTid, true);
            }
            const uint flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER;
            if (hasPrev) {
                AllowSetForegroundWindow(prevPid);
                bool restoredFg = SetForegroundWindow(prevFg);
                if (toBottom) SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, flags);
                if (!restoredFg) {
                    AllowSetForegroundWindow(prevPid);
                    restoredFg = SetForegroundWindow(prevFg);
                }
                if (restoredFg) return;
            } else if (toBottom) {
                SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, flags);
            }

            // EnumWindows follows z-order. Skip the dock, DWM-cloaked, transparent, and non-focusable windows.
            IntPtr fallback = IntPtr.Zero;
            EnumWindows((hWnd, lp) => {
                if (!IsWindowVisible(hWnd) || IsIconic(hWnd) || pids.Contains(GetWindowPid(hWnd))) return true;
                long exStyle;
                int exErr;
                if (!TryGetExStyle(hWnd, out exStyle, out exErr)) return true;
                if ((exStyle & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT)) != 0) return true;
                if ((exStyle & WS_EX_LAYERED) != 0 && GetWindowAlpha(hWnd) <= 0) return true;
                if (IsDwmCloaked(hWnd)) return true;
                RECT r;
                if (!GetWindowRect(hWnd, out r) || r.Right - r.Left < 50 || r.Bottom - r.Top < 50) return true;
                fallback = hWnd;
                return false;
            }, IntPtr.Zero);
            if (fallback != IntPtr.Zero) {
                uint fbPid = GetWindowPid(fallback);
                if (fbPid != 0) AllowSetForegroundWindow(fbPid);
                SetForegroundWindow(fallback);
            }
        } finally {
            if (attachedPrev) AttachThreadInput(myTid, prevFgTid, false);
            if (attachedCur) AttachThreadInput(myTid, curFgTid, false);
            if (_cloakFgLocked) {
                LockSetForegroundWindow(LSFW_LOCK);
                uint fgPid = GetWindowPid(GetForegroundWindow());
                if (fgPid != 0 && !pids.Contains(fgPid)) AllowSetForegroundWindow(fgPid);
            }
        }
    }

    static void GuardCloakAfterAction(IntPtr hwnd, IntPtr prevFg, HashSet<uint> pids,
            bool restoringPrimary = false, bool wasTopmost = false) {
        if (hwnd == IntPtr.Zero || !IsWindow(hwnd)) return;
        // Keep Chromium visible and renderable until the cloak is restored.
        long exStyle;
        int exErr;
        bool cloaked = TryGetExStyle(hwnd, out exStyle, out exErr)
            && IsPrimaryWindowCurrentlyCloaked(exStyle, GetWindowAlpha(hwnd));
        if (restoringPrimary || cloaked)
            RestoreForegroundWithAttach(hwnd, prevFg, pids, toBottom: restoringPrimary && !wasTopmost);
    }

    static Dictionary<string, object> CmdPrimaryCloak(string action, HashSet<uint> pids, long origExStyle, IntPtr prevFg, bool wasIconic = false, IntPtr targetHwnd = default(IntPtr), bool wasVisible = true,
        bool wasTopmost = false, bool restoreMaximized = false, IntPtr origPrevHwnd = default(IntPtr)) {
        var res = new Dictionary<string, object> { { "ok", false }, { "cloaked", false } };
        IntPtr hwnd = IntPtr.Zero;
        if (action == "end") {
            if (pids == null || pids.Count == 0) {
                res["error"] = "pid_mismatch";
                return res;
            }
            res["was_visible"] = wasVisible;
            if (targetHwnd != IntPtr.Zero) {
                if (!IsWindow(targetHwnd)) {
                    res["error"] = "no_window";
                    return res;
                }
                if (!pids.Contains(GetWindowPid(targetHwnd))) {
                    res["error"] = "pid_mismatch";
                    return res;
                }
                if (!IsPrimaryWindowClassAndTitle(targetHwnd)) {
                    res["error"] = "window_mismatch";
                    return res;
                }
                hwnd = targetHwnd;
            } else {
                hwnd = FindCloakedPrimaryHwnd(pids);
            }
        } else {
            hwnd = FindPrimaryMainHwnd(pids);
        }
        if (action == "begin" && IsCommandTimedOut()) {
            return CommandTimedOutResult("隐身前查找主窗口超时。");
        }
        if (hwnd == IntPtr.Zero) {
            res["error"] = "no_window";
            return res;
        }
        res["hwnd"] = hwnd.ToInt64();
        const uint flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_NOOWNERZORDER;
        if (action == "begin") {
            prevFg = GetForegroundWindow();
            long rawEx;
            int rawExErr;
            if (!TryGetExStyle(hwnd, out rawEx, out rawExErr)) {
                res["error"] = (rawExErr == ERROR_INVALID_WINDOW_HANDLE || !IsWindow(hwnd)) ? "no_window" : "cloak_failed";
                res["winerror"] = rawExErr;
                return res;
            }
            int rawAlpha = GetWindowAlpha(hwnd);
            bool alreadyCloaked = IsPrimaryWindowCurrentlyCloaked(rawEx, rawAlpha);
            long origEx = SanitizePrimaryOrigExStyle(rawEx, rawAlpha);
            bool wasIconicNow = IsIconic(hwnd);
            wasVisible = IsWindowVisible(hwnd);
            var wp = new WINDOWPLACEMENT { length = Marshal.SizeOf(typeof(WINDOWPLACEMENT)) };
            bool hasWp = GetWindowPlacement(hwnd, ref wp);
            bool restoreMaxNow = hasWp && (wp.showCmd == SW_SHOWMAXIMIZED
                || (wasIconicNow && (wp.flags & WPF_RESTORETOMAXIMIZED) != 0));
            bool wasTopmostNow = !alreadyCloaked && (rawEx & WS_EX_TOPMOST) != 0;
            IntPtr prevHwndNow = (!wasIconicNow && wasVisible) ? PreviousAnchor(hwnd, wasTopmostNow) : IntPtr.Zero;
            bool foreground = !alreadyCloaked && prevFg != IntPtr.Zero && prevFg == hwnd;
            res["orig_ex_style"] = origEx;
            res["prev_fg"] = prevFg.ToInt64();
            res["was_iconic"] = wasIconicNow;
            res["iconic"] = wasIconicNow;
            res["was_visible"] = wasVisible;
            res["was_topmost"] = wasTopmostNow;
            res["restore_maximized"] = restoreMaxNow;
            res["orig_prev_hwnd"] = prevHwndNow.ToInt64();
            res["show_cmd"] = hasWp ? wp.showCmd : 0;
            res["placement_flags"] = hasWp ? wp.flags : 0;
            res["already_foreground"] = foreground;
            if (foreground) {
                res["ok"] = true;
                res["ex_style"] = rawEx;
                res["alpha"] = rawAlpha;
                return res;
            }
            if (IsCommandTimedOut()) {
                return CommandTimedOutResult("执行窗口隐身前超时，未修改窗口状态。");
            }
            long cloakEx = ComputePrimaryCloakExStyle(origEx);
            int setErr, checkErr;
            long checkEx;
            if (!TrySetExStyle(hwnd, cloakEx, out setErr)
                    || !TryGetExStyle(hwnd, out checkEx, out checkErr)
                    || (checkEx & PRIMARY_CLOAK_EX_MASK) != PRIMARY_CLOAK_EX_MASK
                    || !SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)) {
                int dummyErr;
                if (!alreadyCloaked) TrySetExStyle(hwnd, origEx, out dummyErr);
                res["cloaked"] = alreadyCloaked;
                res["error"] = "cloak_failed";
                return res;
            }
            bool wake = wasIconicNow || !wasVisible;
            if (wake) ShowWindow(hwnd, wasIconicNow ? SW_SHOWNOACTIVATE : SW_SHOWNA);
            // Keep 100% invisible click-through primary window un-occluded so Chromium BeginMainFrame / Angular Router stays live.
            uint wakeFlags = wake && (IsIconic(hwnd) || !IsWindowVisible(hwnd)) ? SWP_SHOWWINDOW : 0;
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags | wakeFlags);
            if (wake) {
                // Chromium can stay suspended even when the window no longer reports as iconic.
                RedrawWindow(hwnd, IntPtr.Zero, IntPtr.Zero, RDW_INVALIDATE | RDW_FRAME | RDW_ALLCHILDREN);
                IntPtr fgAfterWake = GetForegroundWindow();
                if (fgAfterWake != IntPtr.Zero && pids.Contains(GetWindowPid(fgAfterWake))) {
                    GuardCloakAfterAction(hwnd, prevFg, pids);
                }
                res["iconic"] = IsIconic(hwnd);
            }
            res["ok"] = true;
            res["cloaked"] = true;
            long finalEx;
            int finalErr;
            res["ex_style"] = TryGetExStyle(hwnd, out finalEx, out finalErr) ? finalEx : checkEx;
            res["alpha"] = GetWindowAlpha(hwnd);
            return res;
        } else {
            long curEx;
            int curExErr;
            if (!TryGetExStyle(hwnd, out curEx, out curExErr)) {
                res["ok"] = false;
                res["restored"] = false;
                res["error"] = (curExErr == ERROR_INVALID_WINDOW_HANDLE || !IsWindow(hwnd)) ? "no_window" : "restore_failed";
                res["winerror"] = curExErr;
                return res;
            }
            int curAlpha, alphaErr;
            bool gotAlpha = TryGetWindowAlpha(hwnd, out curAlpha, out alphaErr);
            if (!IsPrimaryWindowCurrentlyCloaked(curEx, curAlpha)) {
                if (!gotAlpha) {
                    res["ok"] = false;
                    res["restored"] = false;
                    res["error"] = (alphaErr == ERROR_INVALID_WINDOW_HANDLE || !IsWindow(hwnd)) ? "no_window" : "unknown_alpha";
                    if (alphaErr != 0) res["winerror"] = alphaErr;
                    return res;
                }
                if (!IsWindow(hwnd)) {
                    res["ok"] = false;
                    res["restored"] = false;
                    res["error"] = "no_window";
                    return res;
                }
                res["ok"] = true;
                res["restored"] = false;
                res["already_uncloaked"] = true;
                res["ex_style"] = curEx;
                res["alpha"] = curAlpha;
                return res;
            }
            origExStyle = ComputePrimaryRestoreExStyle(origExStyle, curEx);
            if (wasTopmost) origExStyle |= WS_EX_TOPMOST;
            // Restore the stacking order and placement while the window is still transparent.
            if ((origExStyle & WS_EX_TOPMOST) == 0) {
                SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags);
            }
            if (wasIconic || !wasVisible) origPrevHwnd = IntPtr.Zero;
            RestoreZOrder(hwnd, origPrevHwnd, wasTopmost, flags);
            GuardCloakAfterAction(hwnd, prevFg, pids, true, wasTopmost);
            if (wasIconic) {
                ShowWindow(hwnd, SW_SHOWMINNOACTIVE);
                if (restoreMaximized) {
                    var wp = new WINDOWPLACEMENT { length = Marshal.SizeOf(typeof(WINDOWPLACEMENT)) };
                    if (GetWindowPlacement(hwnd, ref wp)) {
                        wp.flags |= WPF_RESTORETOMAXIMIZED;
                        wp.showCmd = SW_SHOWMINNOACTIVE;
                        SetWindowPlacement(hwnd, ref wp);
                    }
                }
            } else if (!wasVisible && restoreMaximized) {
                var wp = new WINDOWPLACEMENT { length = Marshal.SizeOf(typeof(WINDOWPLACEMENT)) };
                if (GetWindowPlacement(hwnd, ref wp) && wp.showCmd != SW_SHOWMAXIMIZED) {
                    ShowWindow(hwnd, SW_SHOWMAXIMIZED);
                    GuardCloakAfterAction(hwnd, prevFg, pids, true, wasTopmost);
                }
            }
            if (!wasVisible) ShowWindow(hwnd, SW_HIDE);
            bool lwaOk = SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
            int lwaErr = lwaOk ? 0 : Marshal.GetLastWin32Error();
            int setExErr;
            bool setExOk = TrySetExStyle(hwnd, origExStyle, out setExErr);
            RestoreZOrder(hwnd, origPrevHwnd, wasTopmost, flags);
            long afterEx;
            int afterExErr;
            bool gotAfterEx = TryGetExStyle(hwnd, out afterEx, out afterExErr);
            int afterAlpha = -1;
            if (gotAfterEx) TryGetWindowAlpha(hwnd, out afterAlpha, out afterExErr);
            bool stillWindow = IsWindow(hwnd);
            bool restored = stillWindow && lwaOk && setExOk && gotAfterEx && afterAlpha == 255
                && (afterEx & PRIMARY_CLOAK_EX_MASK) == (origExStyle & PRIMARY_CLOAK_EX_MASK)
                && (afterEx & WS_EX_TOOLWINDOW) == (origExStyle & WS_EX_TOOLWINDOW)
                && (afterEx & WS_EX_TOPMOST) == (origExStyle & WS_EX_TOPMOST);
            res["ok"] = restored;
            res["restored"] = restored;
            res["was_iconic"] = wasIconic;
            res["iconic"] = stillWindow && IsIconic(hwnd);
            if (!restored) {
                int errCode = !lwaOk ? lwaErr : (!setExOk ? setExErr : afterExErr);
                res["error"] = (!stillWindow || errCode == ERROR_INVALID_WINDOW_HANDLE) ? "no_window" : "restore_failed";
                if (errCode != 0) res["winerror"] = errCode;
            }
            res["ex_style"] = gotAfterEx ? afterEx : 0L;
            res["alpha"] = afterAlpha;
            return res;
        }
    }

    static bool IsNameSurrogateReparse(string path) {
        WIN32_FIND_DATAW data;
        IntPtr handle = FindFirstFileW(path, out data);
        if (handle == INVALID_HANDLE_VALUE) return true; // Cannot verify the target.
        try {
            if ((data.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0) return false;
            uint tag = data.dwReserved0;
            return tag == 0 || (tag & 0x20000000u) != 0 || tag == 0xA000000Cu || tag == 0xA0000003u;
        } finally {
            FindClose(handle);
        }
    }

    static bool HasReparseAncestor(string path) {
        if (string.IsNullOrWhiteSpace(path)) return true;
        string full;
        try { full = Path.GetFullPath(path); }
        catch { return true; }
        string root = "";
        try { root = (Path.GetPathRoot(full) ?? "").TrimEnd('\\', '/'); }
        catch { return true; }
        string cur;
        try { cur = Path.GetDirectoryName(full); }
        catch { return true; }
        while (!string.IsNullOrEmpty(cur)) {
            string trimmed = cur.TrimEnd('\\', '/');
            if (trimmed.Length <= 2 || string.Equals(trimmed, root, StringComparison.OrdinalIgnoreCase)) break;
            // Reading directory attributes does not require listing its parent.
            try {
                var attrs = File.GetAttributes(trimmed);
                if ((attrs & FileAttributes.Directory) == 0
                        || ((attrs & FileAttributes.ReparsePoint) != 0 && IsNameSurrogateReparse(trimmed))) return true;
            } catch { return true; }
            string parent;
            try { parent = Path.GetDirectoryName(trimmed); }
            catch { return true; }
            if (string.IsNullOrEmpty(parent) || string.Equals(parent.TrimEnd('\\', '/'), trimmed, StringComparison.OrdinalIgnoreCase)) break;
            cur = parent;
        }
        return false;
    }

    enum CloakReadStatus { NotFound, TransientError, Invalid, Ok }

    enum PathCheckStatus { Safe, Missing, Unsafe, TransientError }

    static CloakReadStatus TryReadCloakStateStatus(string path, out Dictionary<string, object> data) {
        data = null;
        try {
            // File.Exists also returns false on access errors, which must be retried.
            FileAttributes attrs = File.GetAttributes(path);
            if ((attrs & FileAttributes.Directory) != 0) return CloakReadStatus.Invalid;
            if ((attrs & FileAttributes.ReparsePoint) != 0 && IsNameSurrogateReparse(path))
                return CloakReadStatus.Invalid;
            if (HasReparseAncestor(path)) return CloakReadStatus.Invalid;
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete)) {
                BY_HANDLE_FILE_INFORMATION openInfo, pathInfo;
                if (!GetFileInformationByHandle(stream.SafeFileHandle, out openInfo))
                    return CloakReadStatus.TransientError;
                if ((openInfo.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0)
                    return CloakReadStatus.Invalid;
                PathCheckStatus idStatus = TryGetFileIdStatus(path, out pathInfo);
                if (idStatus == PathCheckStatus.Missing) return CloakReadStatus.NotFound;
                if (idStatus == PathCheckStatus.Unsafe) return CloakReadStatus.Invalid;
                if (idStatus == PathCheckStatus.TransientError || !SameFileId(openInfo, pathInfo))
                    return CloakReadStatus.TransientError;
                if (stream.Length == 0 || stream.Length > 65536) return CloakReadStatus.Invalid;
                using (var reader = new StreamReader(stream, new UTF8Encoding(false, true))) {
                    data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                    return data == null ? CloakReadStatus.Invalid : CloakReadStatus.Ok;
                }
            }
        } catch (FileNotFoundException) { return CloakReadStatus.NotFound; }
        catch (DirectoryNotFoundException) { return CloakReadStatus.NotFound; }
        catch (IOException) { return CloakReadStatus.TransientError; }
        catch (UnauthorizedAccessException) { return CloakReadStatus.TransientError; }
        catch (Exception) { return CloakReadStatus.Invalid; }
    }

    static bool TryReadCloakState(string path, out Dictionary<string, object> data) {
        return TryReadCloakStateStatus(path, out data) == CloakReadStatus.Ok;
    }

    static long GetLong(Dictionary<string, object> d, string key, long fallback) {
        object value;
        long parsed;
        return d.TryGetValue(key, out value) && long.TryParse(Convert.ToString(value), out parsed) ? parsed : fallback;
    }

    static bool GetBool(Dictionary<string, object> d, string key, bool fallback) {
        object value;
        bool parsed;
        return d.TryGetValue(key, out value) && bool.TryParse(Convert.ToString(value), out parsed) ? parsed : fallback;
    }

    static bool CloakStateMatches(Dictionary<string, object> data, uint ownerPid, string expectedToken) {
        object token;
        return GetLong(data, "owner_pid", -1) == ownerPid
            && (string.IsNullOrEmpty(expectedToken) || (data.TryGetValue("token", out token)
                && string.Equals(token as string, expectedToken, StringComparison.Ordinal)));
    }

    static PathCheckStatus CheckReparseOrDirectory(string path) {
        try {
            FileAttributes attrs = File.GetAttributes(path);
            if ((attrs & FileAttributes.Directory) != 0) return PathCheckStatus.Unsafe;
            if ((attrs & FileAttributes.ReparsePoint) != 0 && IsNameSurrogateReparse(path)) return PathCheckStatus.Unsafe;
            return PathCheckStatus.Safe;
        } catch (FileNotFoundException) {
            return PathCheckStatus.Missing;
        } catch (DirectoryNotFoundException) {
            return PathCheckStatus.Missing;
        } catch (IOException) {
            return PathCheckStatus.TransientError;
        } catch (UnauthorizedAccessException) {
            return PathCheckStatus.TransientError;
        } catch (Exception) {
            return PathCheckStatus.Unsafe;
        }
    }

    sealed class CloakFileLock : IDisposable {
        FileStream _stream;
        bool _locked;

        CloakFileLock(FileStream stream) {
            _stream = stream;
            _locked = true;
        }

        public static bool TryAcquire(string cloakJsonPath, int timeoutMs, out CloakFileLock fileLock) {
            fileLock = null;
            if (string.IsNullOrWhiteSpace(cloakJsonPath)) return false;
            string dir;
            try { dir = Path.GetDirectoryName(Path.GetFullPath(cloakJsonPath)); }
            catch { return false; }
            if (string.IsNullOrEmpty(dir) || !Directory.Exists(dir)) return false;
            if (HasReparseAncestor(cloakJsonPath)) return false;
            string lockPath = Path.Combine(dir, "primary_cloak.lock");
            var sw = Stopwatch.StartNew();
            while (true) {
                if (HasReparseAncestor(lockPath)) return false;
                PathCheckStatus preCheck = CheckReparseOrDirectory(lockPath);
                if (preCheck == PathCheckStatus.Unsafe) return false;
                if (preCheck == PathCheckStatus.TransientError) {
                    long rem = timeoutMs - sw.ElapsedMilliseconds;
                    if (rem <= 0) return false;
                    Thread.Sleep((int)Math.Min(20, rem));
                    continue;
                }
                FileStream stream = null;
                try {
                    stream = new FileStream(lockPath, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.ReadWrite);
                    if (HasReparseAncestor(lockPath)) {
                        stream.Dispose();
                        return false;
                    }
                    BY_HANDLE_FILE_INFORMATION openInfo, pathInfo;
                    if (!GetFileInformationByHandle(stream.SafeFileHandle, out openInfo)) {
                        stream.Dispose();
                        long rem = timeoutMs - sw.ElapsedMilliseconds;
                        if (rem <= 0) return false;
                        Thread.Sleep((int)Math.Min(20, rem));
                        continue;
                    }
                    if ((openInfo.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
                        stream.Dispose();
                        return false;
                    }
                    PathCheckStatus postCheck = TryGetFileIdStatus(lockPath, out pathInfo);
                    if (postCheck == PathCheckStatus.Unsafe) {
                        stream.Dispose();
                        return false;
                    }
                    if (postCheck != PathCheckStatus.Safe || !SameFileId(openInfo, pathInfo)) {
                        stream.Dispose();
                        long rem = timeoutMs - sw.ElapsedMilliseconds;
                        if (rem <= 0) return false;
                        Thread.Sleep((int)Math.Min(20, rem));
                        continue;
                    }
                    while (true) {
                        var ov = new OVERLAPPED();
                        if (LockFileEx(stream.SafeFileHandle, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, ref ov)) {
                            fileLock = new CloakFileLock(stream);
                            return true;
                        }
                        int err = Marshal.GetLastWin32Error();
                        if (err != ERROR_LOCK_VIOLATION) {
                            stream.Dispose();
                            return false;
                        }
                        long rem = timeoutMs - sw.ElapsedMilliseconds;
                        if (rem <= 0) {
                            stream.Dispose();
                            return false;
                        }
                        Thread.Sleep((int)Math.Min(20, rem));
                    }
                } catch (IOException) {
                    if (stream != null) stream.Dispose();
                    long rem = timeoutMs - sw.ElapsedMilliseconds;
                    if (rem <= 0) return false;
                    Thread.Sleep((int)Math.Min(20, rem));
                } catch (UnauthorizedAccessException) {
                    if (stream != null) stream.Dispose();
                    long rem = timeoutMs - sw.ElapsedMilliseconds;
                    if (rem <= 0) return false;
                    Thread.Sleep((int)Math.Min(20, rem));
                } catch {
                    if (stream != null) stream.Dispose();
                    return false;
                }
            }
        }

        public void Dispose() {
            if (_stream == null) return;
            try {
                if (_locked) {
                    var ov = new OVERLAPPED();
                    UnlockFileEx(_stream.SafeFileHandle, 0, 1, 0, ref ov);
                    _locked = false;
                }
            } catch {}
            try { _stream.Dispose(); } catch {}
            _stream = null;
        }
    }

    static PathCheckStatus TryGetFileIdStatus(string path, out BY_HANDLE_FILE_INFORMATION info) {
        info = new BY_HANDLE_FILE_INFORMATION();
        if (HasReparseAncestor(path)) return PathCheckStatus.Unsafe;
        PathCheckStatus pathStatus = CheckReparseOrDirectory(path);
        if (pathStatus != PathCheckStatus.Safe) return pathStatus;
        try {
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete)) {
                if (!GetFileInformationByHandle(stream.SafeFileHandle, out info)) return PathCheckStatus.TransientError;
                if ((info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) return PathCheckStatus.Unsafe;
                return PathCheckStatus.Safe;
            }
        } catch (FileNotFoundException) {
            return PathCheckStatus.Missing;
        } catch (DirectoryNotFoundException) {
            return PathCheckStatus.Missing;
        } catch (IOException) {
            return PathCheckStatus.TransientError;
        } catch (UnauthorizedAccessException) {
            return PathCheckStatus.TransientError;
        } catch (Exception) {
            return PathCheckStatus.Unsafe;
        }
    }

    static bool TryGetFileId(string path, out BY_HANDLE_FILE_INFORMATION info) {
        return TryGetFileIdStatus(path, out info) == PathCheckStatus.Safe;
    }

    static bool SameFileId(BY_HANDLE_FILE_INFORMATION a, BY_HANDLE_FILE_INFORMATION b) {
        return a.VolumeSerialNumber == b.VolumeSerialNumber
            && a.FileIndexHigh == b.FileIndexHigh
            && a.FileIndexLow == b.FileIndexLow;
    }

    static void ClearCloakStateLocked(string path, uint ownerPid, string expectedToken) {
        for (int attempt = 0; attempt < 5; attempt++) {
            if (attempt > 0) Thread.Sleep(50);
            if (HasReparseAncestor(path)) return;
            BY_HANDLE_FILE_INFORMATION beforeId;
            bool hasBeforeId = TryGetFileId(path, out beforeId);
            Dictionary<string, object> cur;
            var status = TryReadCloakStateStatus(path, out cur);
            if (status == CloakReadStatus.TransientError) continue;
            if (status != CloakReadStatus.Ok || !CloakStateMatches(cur, ownerPid, expectedToken)) return;
            try {
                if (IsNameSurrogateReparse(path) || HasReparseAncestor(path)) return;
                if (hasBeforeId) {
                    BY_HANDLE_FILE_INFORMATION afterId;
                    if (!TryGetFileId(path, out afterId) || !SameFileId(beforeId, afterId)) continue;
                }
                File.Delete(path);
                return;
            } catch (IOException) {}
            catch (UnauthorizedAccessException) {}
        }
    }

    static Dictionary<string, object> ReadWatchdogState(string path, uint ownerPid, string expectedToken,
            out Dictionary<string, object> state) {
        CloakReadStatus status = TryReadCloakStateStatus(path, out state);
        for (int i = 0; status == CloakReadStatus.TransientError && i < 5; i++) {
            Thread.Sleep(50);
            status = TryReadCloakStateStatus(path, out state);
        }
        if (status == CloakReadStatus.TransientError || status == CloakReadStatus.Invalid) {
            return new Dictionary<string, object> { { "ok", false }, { "recovered", false },
                { "error", status == CloakReadStatus.Invalid ? "invalid_cloak_state" : "cloak_state_read_failed" } };
        }
        if (status == CloakReadStatus.NotFound || !CloakStateMatches(state, ownerPid, expectedToken))
            return new Dictionary<string, object> { { "ok", true }, { "recovered", false }, { "reason", "cleared_or_replaced" } };
        return null;
    }

    static bool IsLivePid(uint pid) {
        IntPtr handle = OpenProcess(SYNCHRONIZE, false, pid);
        if (handle == IntPtr.Zero) return Marshal.GetLastWin32Error() == ERROR_ACCESS_DENIED;
        try { return WaitForSingleObject(handle, 0) == WAIT_TIMEOUT; }
        finally { CloseHandle(handle); }
    }

    static string ProcessCreationToken(IntPtr handle) {
        System.Runtime.InteropServices.ComTypes.FILETIME creation, exitTime, kernel, user;
        if (!GetProcessTimes(handle, out creation, out exitTime, out kernel, out user)) return "";
        return string.Format("filetime:{0:x8}{1:x8}", unchecked((uint)creation.dwHighDateTime), unchecked((uint)creation.dwLowDateTime));
    }

    static bool IsVerifiedSavedGeminiPid(uint pid, Dictionary<uint, string> savedPidTokens,
            IntPtr cloakHwnd, uint windowPid, bool validWindow) {
        if (pid == 0) return false;
        IntPtr handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, false, pid);
        bool canWait = handle != IntPtr.Zero;
        if (!canWait) {
            if (Marshal.GetLastWin32Error() != ERROR_ACCESS_DENIED) return false;
            handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
            if (handle == IntPtr.Zero)
                return Marshal.GetLastWin32Error() == ERROR_ACCESS_DENIED && validWindow && pid == windowPid
                    && GetWindowPid(cloakHwnd) == pid && IsPrimaryWindowClassAndTitle(cloakHwnd);
        }
        try {
            uint exitCode;
            if (canWait ? WaitForSingleObject(handle, 0) != WAIT_TIMEOUT
                        : !GetExitCodeProcess(handle, out exitCode) || exitCode != STILL_ACTIVE) return false;
            string saved;
            if (savedPidTokens != null && savedPidTokens.TryGetValue(pid, out saved) && saved != null
                    && saved.StartsWith("filetime:", StringComparison.OrdinalIgnoreCase)
                    && !string.Equals(saved, ProcessCreationToken(handle), StringComparison.OrdinalIgnoreCase)) return false;
            int size = 32768;
            var image = new StringBuilder(size);
            return QueryFullProcessImageNameW(handle, 0, image, ref size)
                && string.Equals(Path.GetFileName(image.ToString()), "Gemini.exe", StringComparison.OrdinalIgnoreCase);
        } finally {
            CloseHandle(handle);
        }
    }

    static bool TryGetProcessToken(uint pid, out string token) {
        token = "";
        if (pid == 0) return false;
        IntPtr handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, false, pid);
        bool canWait = handle != IntPtr.Zero;
        if (!canWait) {
            if (Marshal.GetLastWin32Error() != ERROR_ACCESS_DENIED) return false;
            handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
            if (handle == IntPtr.Zero) return Marshal.GetLastWin32Error() == ERROR_ACCESS_DENIED;
        }
        try {
            // An exited process can also return STILL_ACTIVE (259) as its exit code.
            if (canWait) {
                if (WaitForSingleObject(handle, 0) != WAIT_TIMEOUT) return false;
            } else {
                uint exitCode;
                if (!GetExitCodeProcess(handle, out exitCode)) return true;
                if (exitCode != STILL_ACTIVE) return false;
            }
            token = ProcessCreationToken(handle);
            return true;
        } finally {
            CloseHandle(handle);
        }
    }

    static bool IsOwnerProcessAlive(uint pid, string ownerToken) {
        string currentToken;
        if (!TryGetProcessToken(pid, out currentToken)) return false;
        if (string.IsNullOrEmpty(currentToken) || string.IsNullOrEmpty(ownerToken)
                || !ownerToken.StartsWith("filetime:", StringComparison.OrdinalIgnoreCase)) {
            return IsLivePid(pid);
        }
        return string.Equals(currentToken, ownerToken, StringComparison.OrdinalIgnoreCase);
    }

    static string GetStringField(Dictionary<string, object> d, string key) {
        object value;
        return d != null && d.TryGetValue(key, out value) ? (value as string ?? "") : "";
    }

    static bool ParsePlacementFlag(string flag, ref bool wasTopmost, ref bool restoreMaximized, ref long origPrevHwnd) {
        if (flag == "--was-topmost") wasTopmost = true;
        else if (flag == "--restore-maximized") restoreMaximized = true;
        else if (flag.StartsWith("--prev-hwnd=")) long.TryParse(flag.Substring(flag.IndexOf('=') + 1), out origPrevHwnd);
        else return false;
        return true;
    }

    static Dictionary<string, object> CmdPrimaryCloakWatchdog(uint ownerPid, string cloakJsonPath, int maxLeaseSec, string expectedToken) {
        maxLeaseSec = Math.Max(1, Math.Min(3700, maxLeaseSec));
        string expectedOwnerToken = "";
        Dictionary<string, object> initialState;
        if (TryReadCloakState(cloakJsonPath, out initialState) && CloakStateMatches(initialState, ownerPid, expectedToken)) {
            expectedOwnerToken = GetStringField(initialState, "owner_token");
        }
        IntPtr hProc = OpenProcess(SYNCHRONIZE, false, ownerPid);
        int openErr = hProc == IntPtr.Zero ? Marshal.GetLastWin32Error() : 0;
        Stopwatch sw = Stopwatch.StartNew();
        try {
            if (hProc != IntPtr.Zero || openErr == ERROR_ACCESS_DENIED) {
                int invalidReads = 0;
                while (sw.Elapsed.TotalSeconds < maxLeaseSec) {
                    if (!string.IsNullOrEmpty(expectedOwnerToken)
                            && expectedOwnerToken.StartsWith("filetime:", StringComparison.OrdinalIgnoreCase)
                            && !IsOwnerProcessAlive(ownerPid, expectedOwnerToken)) {
                        break;
                    }
                    int remMs = Math.Max(1, (int)((maxLeaseSec - sw.Elapsed.TotalSeconds) * 1000));
                    if (hProc != IntPtr.Zero) {
                        uint waitRes = WaitForSingleObject(hProc, (uint)Math.Min(1000, remMs));
                        if (waitRes == WAIT_OBJECT_0) break;
                    } else {
                        Thread.Sleep(Math.Min(1000, remMs));
                        if (!IsOwnerProcessAlive(ownerPid, expectedOwnerToken)) break;
                    }
                    Dictionary<string, object> cur;
                    var status = TryReadCloakStateStatus(cloakJsonPath, out cur);
                    if (status == CloakReadStatus.Invalid) {
                        if (++invalidReads <= 3) continue;
                        return new Dictionary<string, object> { { "ok", false }, { "recovered", false }, { "error", "invalid_cloak_state" } };
                    }
                    invalidReads = 0;
                    if (status == CloakReadStatus.TransientError) continue;
                    if (status == CloakReadStatus.NotFound || !CloakStateMatches(cur, ownerPid, expectedToken)) {
                        return new Dictionary<string, object> { { "ok", true }, { "recovered", false }, { "reason", "cleared_by_owner" } };
                    }
                    if (string.IsNullOrEmpty(expectedOwnerToken)) {
                        expectedOwnerToken = GetStringField(cur, "owner_token");
                    }
                }
            }
        } finally {
            if (hProc != IntPtr.Zero) CloseHandle(hProc);
        }
        Dictionary<string, object> state;
        var failure = ReadWatchdogState(cloakJsonPath, ownerPid, expectedToken, out state);
        if (failure != null) return failure;
        var primary = FindPrimaryProcs();
        CloakFileLock cloakLock;
        if (!CloakFileLock.TryAcquire(cloakJsonPath, 5000, out cloakLock)) {
            failure = ReadWatchdogState(cloakJsonPath, ownerPid, expectedToken, out state);
            if (failure != null) return failure;
            return new Dictionary<string, object> { { "ok", false }, { "recovered", false }, { "error", "cloak_lock_timeout" } };
        }
        using (cloakLock) {
            // Process discovery may outlast the original lease. Re-verify under primary_cloak.lock before acting.
            failure = ReadWatchdogState(cloakJsonPath, ownerPid, expectedToken, out state);
            if (failure != null) return failure;
            long hwnd = GetLong(state, "hwnd", 0);
            var savedPids = new HashSet<uint>();
            object saved;
            if (state.TryGetValue("pids", out saved) && !(saved is string) && saved is System.Collections.IEnumerable) {
                foreach (object value in (System.Collections.IEnumerable)saved) {
                    uint pid;
                    if (uint.TryParse(Convert.ToString(value), out pid) && pid > 0) savedPids.Add(pid);
                }
            }
            var livePids = new HashSet<uint>();
            if (Convert.ToBoolean(primary["ok"])) {
                foreach (int pid in (List<int>)primary["pids"]) {
                    if (pid > 0 && (savedPids.Count == 0 || savedPids.Contains((uint)pid))) livePids.Add((uint)pid);
                }
            } else {
                // Both the window handle and a saved PID can be recycled during the lease.
                var cloakHwnd = new IntPtr(hwnd);
                bool validWindow = hwnd > 0 && IsWindow(cloakHwnd);
                uint windowPid = validWindow ? GetWindowPid(cloakHwnd) : 0;
                var savedPidTokens = new Dictionary<uint, string>();
                var tokens = state.TryGetValue("pid_tokens", out saved) ? saved as Dictionary<string, object> : null;
                foreach (uint pid in savedPids) {
                    savedPidTokens[pid] = GetStringField(tokens, pid.ToString());
                    if (IsVerifiedSavedGeminiPid(pid, savedPidTokens, cloakHwnd, windowPid, validWindow)) livePids.Add(pid);
                }
                if (savedPids.Count == 0 || (livePids.Count == 0 && validWindow)) return primary;
            }
            if (livePids.Count == 0) {
                ClearCloakStateLocked(cloakJsonPath, ownerPid, expectedToken);
                return new Dictionary<string, object> { { "ok", true }, { "recovered", false }, { "reason", "gemini_not_running" } };
            }
            long origEx = GetLong(state, "orig_ex_style", -1);
            long prevFg = GetLong(state, "prev_fg", 0);
            bool wasIconic = GetBool(state, "was_iconic", false);
            bool wasVisible = GetBool(state, "was_visible", true);
            bool wasTopmost = GetBool(state, "was_topmost", false);
            bool restoreMaximized = GetBool(state, "restore_maximized", false);
            long origPrevHwnd = GetLong(state, "orig_prev_hwnd", 0);
            var endRes = CmdPrimaryCloak("end", livePids, origEx, new IntPtr(prevFg), wasIconic,
                hwnd > 0 ? new IntPtr(hwnd) : IntPtr.Zero, wasVisible, wasTopmost, restoreMaximized,
                origPrevHwnd > 0 ? new IntPtr(origPrevHwnd) : IntPtr.Zero);
            string endErr = endRes.ContainsKey("error") ? Convert.ToString(endRes["error"]) : "";
            bool recycledNonGemini = hwnd > 0 && string.Equals(endErr, "pid_mismatch", StringComparison.Ordinal)
                && !IsOwnerProcessAlive(ownerPid, expectedOwnerToken)
                && (!IsWindow(new IntPtr(hwnd)) || IsNonGeminiPid(GetWindowPid(new IntPtr(hwnd)), primary));
            bool confirmed = (endRes.ContainsKey("ok") && Convert.ToBoolean(endRes["ok"]))
                || (endRes.ContainsKey("already_uncloaked") && Convert.ToBoolean(endRes["already_uncloaked"]))
                || string.Equals(endErr, "no_window", StringComparison.Ordinal)
                || recycledNonGemini;
            if (confirmed) ClearCloakStateLocked(cloakJsonPath, ownerPid, expectedToken);
            if (recycledNonGemini) endRes["cleared_stale_state"] = true;
            endRes["watchdog"] = true;
            endRes["owner_pid"] = ownerPid;
            return endRes;
        }
    }

    static bool IsNonGeminiPid(uint pid, Dictionary<string, object> primary) {
        if (pid == 0) return true;
        if (primary != null && primary.ContainsKey("ok") && Convert.ToBoolean(primary["ok"])) {
            var primPids = primary["pids"] as List<int>;
            if (primPids != null && primPids.Contains((int)pid)) return false;
        }
        try {
            using (var proc = Process.GetProcessById((int)pid)) {
                return !string.Equals(proc.ProcessName, "Gemini", StringComparison.OrdinalIgnoreCase);
            }
        } catch (ArgumentException) {
            return true;
        } catch {
            return false;
        }
    }

    static void EnableDpiAwareness() {
        try { if (SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) return; }
        catch (EntryPointNotFoundException) {}
        try { if (SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE) == 0) return; }
        catch (DllNotFoundException) {}
        catch (EntryPointNotFoundException) {}
        SetProcessDPIAware();
    }
}
