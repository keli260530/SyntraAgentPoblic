// Syntra 解除安裝程式（安裝目錄裡的 Uninstall.exe）
//
// 把安裝程式與 Syntra 執行時放到系統上的東西全部清掉：
//   1. 結束從安裝目錄執行中的 Syntra 程序
//   2. 桌面／開始功能表／開機啟動資料夾／工作列釘選裡指向這個安裝的捷徑
//   3. HKCU\...\Run 開機自啟項目（SyntraHub 與舊名稱）、HKCU\...\Uninstall\Syntra 註冊
//   4. %APPDATA%\SyntraHub（啟動跳板、開機紀錄、首次引導標記）
//   5. 沙箱用的 AppContainer 設定檔「Syntra.Sandbox」
//   6. 暫存資料夾（%TEMP%\syntra_ui、syntra_pdf_*、syntra_wpn_*）
//   7. 安裝目錄本身
//   8. （使用者勾選時）個人資料：文件\Syntra 等（設定、API 金鑰、對話紀錄、記憶）
//
// 兩種安裝都支援：
//   • 安裝版（Syntra_Setup.exe 裝的，目錄有 Syntra.exe＋runtime\）：整個安裝目錄刪掉。
//   • 一鍵安裝版（原始碼資料夾跑 一鍵安裝_Syntra.bat，目錄有 desktop_app.py＋core\）：
//     刪 .venv、.syntra、__pycache__ 與系統上的東西；程式資料夾本身預設保留，勾選才刪（git 專案不提供刪除）；
//     當初若由一鍵安裝用 winget 自動裝了 Python，可勾選一併移除。
//     解除安裝_Syntra.bat 會用 Windows 內建的 csc 把本檔編譯到暫存資料夾再執行。
//
// 用法：
//   Uninstall.exe                    → 圖形化：確認 → 進度 → 結果
//   /DELETEFOLDER                    → 一鍵安裝版：連程式資料夾一起刪
//   /REMOVEPYTHON                    → 一鍵安裝版：移除當初自動安裝的 Python
//   Uninstall.exe /S [/PURGE]        → 靜默解除安裝；/PURGE 連個人資料一起刪（預設保留）
//   Uninstall.exe /D=<安裝目錄>       → 指定安裝目錄（預設為 Uninstall.exe 所在目錄）
//   /TESTROOT=<資料夾>               → 測試用：桌面、開始功能表、AppData、文件、暫存、登錄檔全部改指到測試位置
//
// 安全規則：
//   • 目錄裡沒有 Syntra.exe＋runtime\（或 desktop_app.py）就拒絕刪除。
//   • 安裝目錄名稱不含 "Syntra"，或是使用者家目錄、桌面、文件、磁碟根目錄等系統資料夾（或它們的上層）時，
//     不整個刪資料夾，只刪 install_manifest.txt 記錄的、安裝時放進去的項目。
//   • 個人資料預設保留；只刪我們自己的資料夾，絕不刪系統資料夾。
//   • 捷徑、開機項目只刪「指向這個安裝」的，其他程式的不動。
//
// 註：本檔需以 .NET Framework 4 內建 csc（C# 5）編譯，不能用 $"" 字串插值、?. 等新語法。
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Syntra 解除安裝程式")]
[assembly: AssemblyProduct("Syntra Agent")]
[assembly: AssemblyDescription("Syntra Agent 解除安裝程式")]
[assembly: AssemblyVersion("2.5.1.0")]

internal sealed class UninstallOptions
{
    public string InstallDir;
    public bool Silent;
    public bool Purge;
    public bool DeleteFolder;   // 一鍵安裝版：刪程式資料夾
    public bool RemovePython;   // 一鍵安裝版：移除當初自動安裝的 Python
    public bool Stage2;      // 已從暫存資料夾的複本執行（才能刪掉安裝目錄裡的 Uninstall.exe）
    public bool ShowResult;  // 第二階段要顯示結果視窗
    public string TestRoot;  // 測試模式

    public string ToArgs()
    {
        var sb = new StringBuilder();
        sb.Append("/_STAGE2 /D=\"").Append(InstallDir).Append("\"");
        if (Silent) sb.Append(" /S");
        if (Purge) sb.Append(" /PURGE");
        if (DeleteFolder) sb.Append(" /DELETEFOLDER");
        if (RemovePython) sb.Append(" /REMOVEPYTHON");
        if (ShowResult) sb.Append(" /_UI");
        if (!string.IsNullOrEmpty(TestRoot)) sb.Append(" /TESTROOT=\"").Append(TestRoot).Append("\"");
        return sb.ToString();
    }
}

/// <summary>系統位置。測試模式全部改指到測試資料夾，絕不碰真實的桌面、登錄檔與個人資料。</summary>
internal sealed class SysPaths
{
    public bool Test;
    public string Desktop, Programs, Startup, AppData, LocalAppData, Documents, Temp, TaskbarPinned;
    public string RunKey, UninstallKey;
    public readonly List<string> ExtraDataDirs = new List<string>();   // 使用者自訂的個人資料位置（環境變數）
    public readonly List<string> Protected = new List<string>();

    public static SysPaths Real()
    {
        var p = new SysPaths();
        p.Desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        p.Programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
        p.Startup = Environment.GetFolderPath(Environment.SpecialFolder.Startup);
        p.AppData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
        p.LocalAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        p.Documents = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments);
        p.Temp = Path.GetTempPath();
        p.TaskbarPinned = Path.Combine(p.AppData, @"Microsoft\Internet Explorer\Quick Launch\User Pinned");
        p.RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        p.UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\Syntra";
        foreach (string name in new[] { "SYNTRA_USER_DATA_DIR", "SYNTRA_DATA_DIR", "SYNTRA_PROFILE_DIR" })
        {
            string v = null;
            try { v = Environment.GetEnvironmentVariable(name, EnvironmentVariableTarget.User); } catch { }
            if (string.IsNullOrEmpty(v)) v = Environment.GetEnvironmentVariable(name);
            if (!string.IsNullOrEmpty(v)) p.ExtraDataDirs.Add(Environment.ExpandEnvironmentVariables(v.Trim().Trim('"')));
        }
        Environment.SpecialFolder[] sf = {
            Environment.SpecialFolder.UserProfile, Environment.SpecialFolder.Desktop, Environment.SpecialFolder.DesktopDirectory,
            Environment.SpecialFolder.MyDocuments, Environment.SpecialFolder.MyPictures, Environment.SpecialFolder.MyMusic,
            Environment.SpecialFolder.MyVideos, Environment.SpecialFolder.ApplicationData, Environment.SpecialFolder.LocalApplicationData,
            Environment.SpecialFolder.CommonApplicationData, Environment.SpecialFolder.ProgramFiles, Environment.SpecialFolder.ProgramFilesX86,
            Environment.SpecialFolder.Windows, Environment.SpecialFolder.System, Environment.SpecialFolder.SystemX86,
            Environment.SpecialFolder.Programs, Environment.SpecialFolder.StartMenu, Environment.SpecialFolder.Startup,
            Environment.SpecialFolder.CommonDesktopDirectory, Environment.SpecialFolder.CommonDocuments,
            Environment.SpecialFolder.CommonPrograms, Environment.SpecialFolder.Favorites
        };
        foreach (var f in sf) p.Protected.Add(Environment.GetFolderPath(f));
        p.Protected.Add(KnownFolder("{374DE290-123F-4565-9164-39C4925E467B}"));   // 下載
        foreach (string env in new[] { "USERPROFILE", "PUBLIC", "OneDrive", "OneDriveConsumer", "OneDriveCommercial", "TEMP", "TMP", "ProgramW6432" })
            p.Protected.Add(Environment.GetEnvironmentVariable(env));
        p.Protected.Add(p.Temp);
        p.Protected.Add(p.TaskbarPinned);
        return p;
    }

    public static SysPaths ForTest(string root)
    {
        var p = new SysPaths();
        p.Test = true;
        p.Desktop = Path.Combine(root, "Desktop");
        p.Programs = Path.Combine(root, @"StartMenu\Programs");
        p.Startup = Path.Combine(root, @"StartMenu\Programs\Startup");
        p.AppData = Path.Combine(root, @"AppData\Roaming");
        p.LocalAppData = Path.Combine(root, @"AppData\Local");
        p.Documents = Path.Combine(root, "Documents");
        p.Temp = Path.Combine(root, "Temp");
        p.TaskbarPinned = Path.Combine(p.AppData, @"Microsoft\Internet Explorer\Quick Launch\User Pinned");
        p.RunKey = @"Software\SyntraUninstallTest\Run";
        p.UninstallKey = @"Software\SyntraUninstallTest\Uninstall\Syntra";
        foreach (string s in new[] { root, p.Desktop, p.Programs, p.Startup, p.AppData, p.LocalAppData, p.Documents, p.Temp, p.TaskbarPinned })
            p.Protected.Add(s);
        return p;
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    private static extern int SHGetKnownFolderPath([MarshalAs(UnmanagedType.LPStruct)] Guid rfid, uint flags, IntPtr token, out IntPtr path);

    private static string KnownFolder(string guid)
    {
        try
        {
            IntPtr ptr;
            if (SHGetKnownFolderPath(new Guid(guid), 0, IntPtr.Zero, out ptr) == 0)
            {
                string s = Marshal.PtrToStringUni(ptr);
                Marshal.FreeCoTaskMem(ptr);
                return s;
            }
        }
        catch { }
        return null;
    }
}

internal sealed class Uninstaller
{
    // 安裝檔放進安裝目錄的項目（沒有 install_manifest.txt 的舊版安裝用這份）
    private static readonly string[] DefaultManifest = {
        "core", "ui", "cli", "assets", "scripts", "installer", "runtime", "data", "logs", "__pycache__",
        "Syntra.exe", "Uninstall.exe", "Uninstall.bat", "install_manifest.txt",
        "desktop_app.py", "syntra_headless.py", "tray_launcher.py", "requirements.txt",
        "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "VERSION",
        "一鍵安裝_Syntra.bat", "開啟_Syntra_星樞.bat", "開啟_Syntra_星樞.vbs", "開啟_Syntra_無介面伺服器.bat"
    };
    private static readonly string[] OurRunValues = { "SyntraHub", "SyntraAgent", "GeminiDesktopAgent" };
    private static readonly string[] OurShortcutNames = {
        "Syntra.lnk", "Syntra 星樞.lnk", "開啟 Gemini 桌面 Agent.lnk", "解除安裝 Syntra.lnk", "Syntra 星樞.cmd"
    };
    // 個人資料夾的子資料夾（使用者資料根目錄＝安裝目錄時，選「保留」要留下這些）
    private static readonly string[] UserDataSubdirs = { "data", "user_profile", "skills" };
    private const string SandboxProfile = "Syntra.Sandbox";

    private readonly UninstallOptions opt;
    private readonly SysPaths sp;
    private readonly string dir;        // 正規化後的安裝目錄（沒有結尾反斜線）
    private readonly string hubDir;
    public readonly List<string> Done = new List<string>();
    public readonly List<string> Kept = new List<string>();
    public readonly List<string> Failed = new List<string>();
    public bool DirFullyRemovable;      // 交給最後的 cmd 把整個安裝目錄刪掉
    public bool DirTouched;             // 有動到安裝目錄本身（不是只清 .venv）
    public bool InstallDirExists;
    public readonly bool SourceMode;    // 一鍵安裝版（原始碼資料夾）
    public Action<string, int> Progress;
    private const string PythonMarker = ".syntra_installed_python";

    public Uninstaller(UninstallOptions o, SysPaths p)
    {
        opt = o;
        sp = p;
        dir = Norm(o.InstallDir);
        hubDir = Norm(Path.Combine(sp.AppData, "SyntraHub"));
        SourceMode = Directory.Exists(dir) && !Directory.Exists(Path.Combine(dir, "runtime")) &&
                     File.Exists(Path.Combine(dir, "desktop_app.py"));
    }

    public string Dir { get { return dir; } }

    /// <summary>程式資料夾是 git 專案（開發者的工作資料夾，不提供整個刪除）。</summary>
    public bool IsGitRepo { get { return Directory.Exists(Path.Combine(dir, ".git")) || File.Exists(Path.Combine(dir, ".git")); } }

    /// <summary>一鍵安裝時用 winget 自動裝的 Python 套件 ID（沒有就是 null）。</summary>
    public string AutoInstalledPython
    {
        get
        {
            try
            {
                string f = Path.Combine(dir, PythonMarker);
                if (!File.Exists(f)) return null;
                string id = File.ReadAllText(f).Trim();
                foreach (char c in id) if (!(char.IsLetterOrDigit(c) || c == '.' || c == '-')) return null;
                return id.Length > 0 ? id : null;
            }
            catch { return null; }
        }
    }

    /// <summary>一鍵安裝版可以整個刪掉程式資料夾嗎（不是 git 專案、不是系統資料夾）。</summary>
    public bool CanDeleteSourceFolder { get { return SourceMode && !IsGitRepo && !IsProtected(dir); } }

    private void Step(string text, int pct)
    {
        Action<string, int> cb = Progress;
        if (cb != null) { try { cb(text, pct); } catch { } }
    }

    // ------------------------------------------------------------------ 路徑工具
    public static string Norm(string path)
    {
        if (string.IsNullOrEmpty(path)) return "";
        try { path = Path.GetFullPath(path.Trim().Trim('"')); } catch { }
        if (path.Length > 3) path = path.TrimEnd('\\', '/');
        return path;
    }

    public static bool SamePath(string a, string b)
    {
        if (string.IsNullOrEmpty(a) || string.IsNullOrEmpty(b)) return false;
        return string.Equals(Norm(a), Norm(b), StringComparison.OrdinalIgnoreCase);
    }

    /// <summary>child 是否在 parent 裡面（或相同）。</summary>
    public static bool IsInside(string child, string parent)
    {
        if (string.IsNullOrEmpty(child) || string.IsNullOrEmpty(parent)) return false;
        string c = Norm(child), p = Norm(parent);
        if (string.Equals(c, p, StringComparison.OrdinalIgnoreCase)) return true;
        string pp = p.EndsWith("\\") ? p : p + "\\";
        return c.StartsWith(pp, StringComparison.OrdinalIgnoreCase);
    }

    /// <summary>文字（捷徑目標、登錄檔值）裡是否提到 folder 這個路徑（或它底下的東西）。</summary>
    public static bool MentionsPath(string text, string folder)
    {
        if (string.IsNullOrEmpty(text) || string.IsNullOrEmpty(folder)) return false;
        int idx = 0;
        while ((idx = text.IndexOf(folder, idx, StringComparison.OrdinalIgnoreCase)) >= 0)
        {
            int end = idx + folder.Length;
            if (end >= text.Length) return true;
            char ch = text[end];
            if (ch == '\\' || ch == '/' || ch == '"' || ch == ' ' || ch == '\'') return true;
            idx = end;
        }
        return false;
    }

    /// <summary>不能整個刪掉的資料夾：磁碟根目錄、系統／使用者資料夾，以及它們的上層。</summary>
    public bool IsProtected(string path)
    {
        string n = Norm(path);
        if (n.Length == 0) return true;
        try { if (SamePath(Path.GetPathRoot(n), n)) return true; } catch { return true; }
        foreach (string pr in sp.Protected)
        {
            if (string.IsNullOrEmpty(pr)) continue;
            if (IsInside(pr, n)) return true;   // n 就是它，或是它的上層
        }
        return false;
    }

    public bool LooksLikeSyntraInstall()
    {
        bool installed = File.Exists(Path.Combine(dir, "Syntra.exe")) && Directory.Exists(Path.Combine(dir, "runtime"));
        bool source = File.Exists(Path.Combine(dir, "desktop_app.py")) && Directory.Exists(Path.Combine(dir, "core"));
        return installed || source;
    }

    /// <summary>安裝目錄是 Syntra 專用資料夾（可以整個刪掉）。</summary>
    public bool IsDedicatedDir()
    {
        string leaf = Path.GetFileName(dir) ?? "";
        return leaf.IndexOf("syntra", StringComparison.OrdinalIgnoreCase) >= 0 && !IsProtected(dir);
    }

    /// <summary>個人資料可能放的位置（runtime_paths.user_data_root 的候選＋環境變數自訂位置）。</summary>
    public List<string> PersonalDataDirs()
    {
        var list = new List<string>();
        foreach (string d in sp.ExtraDataDirs) AddUnique(list, d);
        AddUnique(list, Path.Combine(sp.Documents, "Syntra"));
        AddUnique(list, Path.Combine(sp.LocalAppData, "Syntra"));
        return list;
    }

    private static void AddUnique(List<string> list, string p)
    {
        if (string.IsNullOrEmpty(p)) return;
        foreach (string x in list) if (SamePath(x, p)) return;
        list.Add(Norm(p));
    }

    // ------------------------------------------------------------------ 主流程
    public void Run()
    {
        InstallDirExists = Directory.Exists(dir);
        Step("正在結束執行中的 Syntra...", 5);
        StopProcesses();
        Step("正在移除捷徑...", 20);
        CleanShortcuts();
        Step("正在移除開機自動啟動與「應用程式」清單項目...", 30);
        CleanRegistry();
        bool sourceAlive = OtherSyntraCopyAlive();
        Step("正在清除啟動跳板、沙箱設定檔與暫存檔...", 40);
        CleanHub(sourceAlive);
        if (!sourceAlive) { RemoveSandboxReadGrants(); DeleteSandboxProfile(); }
        CleanTemp();
        if (opt.Purge)
        {
            Step("正在刪除個人資料...", 50);
            DeletePersonalData();
        }
        else
        {
            foreach (string d in PersonalDataDirs())
                if (Directory.Exists(d) && !SamePath(d, dir)) Kept.Add("個人資料（設定、API 金鑰、對話紀錄、記憶）：" + d);
        }
        if (SourceMode && opt.RemovePython)
        {
            Step("正在移除當初自動安裝的 Python（可能需要一兩分鐘）...", 60);
            RemoveAutoPython();
        }
        if (InstallDirExists)
        {
            Step("正在刪除程式檔...", 75);
            if (!SourceMode) RemoveInstallDir(false);
            else if (opt.DeleteFolder && CanDeleteSourceFolder) RemoveInstallDir(true);
            else
            {
                CleanSourceFolder();
                if (opt.DeleteFolder) Kept.Add("這是 git 專案或系統資料夾，為安全起見不整個刪除：" + dir);
            }
        }
        Step("完成", 100);
    }

    private static readonly string[] PythonHosts = { "python.exe", "pythonw.exe", "py.exe", "pyw.exe", "syntra.exe" };

    /// <summary>從安裝目錄執行的程序，以及用 Python 執行這個資料夾（或 SyntraHub 跳板）的程序。
    /// 一鍵安裝版的 .venv\Scripts\pythonw.exe 只是轉接器，真正的程序是系統 Python，所以要看命令列。
    /// 只看 Python 類程序的命令列，避免誤關開著這個資料夾的編輯器或終端機。</summary>
    private void StopProcesses()
    {
        if (!Directory.Exists(dir)) return;
        int self = Process.GetCurrentProcess().Id;
        string selfStage1 = Path.Combine(dir, "Uninstall.exe");
        bool hubGoing = !OtherSyntraCopyAlive();
        var pids = new List<int>();
        try
        {
            using (var q = new System.Management.ManagementObjectSearcher(
                "SELECT ProcessId, ExecutablePath, CommandLine FROM Win32_Process"))
            {
                foreach (System.Management.ManagementObject mo in q.Get())
                {
                    try
                    {
                        int pid = Convert.ToInt32(mo["ProcessId"]);
                        string exe = Convert.ToString(mo["ExecutablePath"]);
                        string cmd = Convert.ToString(mo["CommandLine"]);
                        if (pid == self || SamePath(exe, selfStage1)) continue;
                        bool ours = !string.IsNullOrEmpty(exe) && IsInside(exe, dir);
                        string name = Path.GetFileName(exe ?? "").ToLowerInvariant();
                        if (!ours && Array.IndexOf(PythonHosts, name) >= 0)
                            ours = MentionsPath(cmd, dir) || (hubGoing && MentionsPath(cmd, hubDir));
                        if (ours) pids.Add(pid);
                    }
                    catch { }
                    finally { mo.Dispose(); }
                }
            }
        }
        catch
        {
            // WMI 不能用時退回只看執行檔位置
            foreach (Process p in Process.GetProcesses())
            {
                try
                {
                    string exe = p.MainModule.FileName;
                    if (p.Id != self && IsInside(exe, dir) && !SamePath(exe, selfStage1)) pids.Add(p.Id);
                }
                catch { }
                finally { p.Dispose(); }
            }
        }
        int stopped = 0;
        foreach (int pid in pids)
        {
            try
            {
                using (Process p = Process.GetProcessById(pid))
                {
                    try { p.CloseMainWindow(); } catch { }
                    if (!p.WaitForExit(3000))
                    {
                        try { p.Kill(); p.WaitForExit(5000); } catch { }
                    }
                    stopped++;
                }
            }
            catch { }
        }
        if (stopped > 0) Done.Add("已結束執行中的 Syntra 程序 " + stopped + " 個");
    }

    // ---- 捷徑
    private static string ReadShortcut(string lnk)
    {
        try
        {
            Type t = Type.GetTypeFromProgID("WScript.Shell");
            if (t == null) return null;
            dynamic shell = Activator.CreateInstance(t);
            dynamic sc = shell.CreateShortcut(lnk);
            string target = (string)sc.TargetPath ?? "";
            string args = (string)sc.Arguments ?? "";
            string wd = (string)sc.WorkingDirectory ?? "";
            return target + "\n" + args + "\n" + wd;
        }
        catch { return null; }
    }

    private bool ShortcutIsOurs(string file, bool hubGoing)
    {
        string name = Path.GetFileName(file);
        bool knownName = Array.Exists(OurShortcutNames, n => string.Equals(n, name, StringComparison.OrdinalIgnoreCase));
        string info;
        if (file.EndsWith(".cmd", StringComparison.OrdinalIgnoreCase))
        {
            if (!knownName) return false;
            try { info = File.ReadAllText(file); } catch { return false; }
        }
        else
        {
            info = ReadShortcut(file);
            if (info == null) return false;
        }
        if (MentionsPath(info, dir)) return true;
        if (hubGoing && MentionsPath(info, hubDir)) return true;
        if (knownName)
        {
            // 同名而且目標已經不存在 → 舊版留下的壞捷徑
            string target = info.Split('\n')[0].Trim();
            if (target.Length > 0 && Path.IsPathRooted(target) && !File.Exists(target) && !Directory.Exists(target)) return true;
        }
        return false;
    }

    private void CleanShortcuts()
    {
        bool hubGoing = !OtherSyntraCopyAlive();
        int n = 0;
        var roots = new List<KeyValuePair<string, bool>> {   // (資料夾, 是否往下層找)
            new KeyValuePair<string, bool>(sp.Desktop, false),
            new KeyValuePair<string, bool>(sp.Programs, true),
            new KeyValuePair<string, bool>(sp.Startup, false),
            new KeyValuePair<string, bool>(sp.TaskbarPinned, true)
        };
        foreach (var kv in roots)
        {
            if (string.IsNullOrEmpty(kv.Key) || !Directory.Exists(kv.Key)) continue;
            var files = new List<string>();
            try
            {
                SearchOption so = kv.Value ? SearchOption.AllDirectories : SearchOption.TopDirectoryOnly;
                files.AddRange(Directory.GetFiles(kv.Key, "*.lnk", so));
                files.AddRange(Directory.GetFiles(kv.Key, "*.cmd", SearchOption.TopDirectoryOnly));
            }
            catch { }
            foreach (string f in files)
            {
                if (!ShortcutIsOurs(f, hubGoing)) continue;
                try { File.Delete(f); n++; } catch (Exception ex) { Failed.Add("捷徑 " + f + "：" + ex.Message); }
            }
        }
        string smDir = Path.Combine(sp.Programs, "Syntra");
        if (Directory.Exists(smDir))
        {
            try
            {
                if (Directory.GetFileSystemEntries(smDir).Length == 0) Directory.Delete(smDir, false);
                else Kept.Add("開始功能表資料夾裡還有其他檔案，未刪除：" + smDir);
            }
            catch { }
        }
        if (n > 0) Done.Add("已刪除捷徑 " + n + " 個（桌面／開始功能表／開機啟動／工作列）");
    }

    // ---- 登錄檔
    private static string FirstExe(string cmd)
    {
        if (string.IsNullOrEmpty(cmd)) return "";
        cmd = cmd.Trim();
        if (cmd.StartsWith("\""))
        {
            int end = cmd.IndexOf('"', 1);
            return end > 1 ? cmd.Substring(1, end - 1) : "";
        }
        int sp = cmd.IndexOf(' ');
        return sp > 0 ? cmd.Substring(0, sp) : cmd;
    }

    private void CleanRegistry()
    {
        bool hubGoing = !OtherSyntraCopyAlive();
        try
        {
            using (RegistryKey run = Registry.CurrentUser.OpenSubKey(sp.RunKey, true))
            {
                if (run != null)
                {
                    foreach (string name in run.GetValueNames())
                    {
                        string data = Convert.ToString(run.GetValue(name, "", RegistryValueOptions.DoNotExpandEnvironmentNames));
                        string expanded = Environment.ExpandEnvironmentVariables(data);
                        bool ourName = Array.Exists(OurRunValues, v => string.Equals(v, name, StringComparison.OrdinalIgnoreCase));
                        bool ours = MentionsPath(expanded, dir) || (ourName && hubGoing && MentionsPath(expanded, hubDir));
                        if (!ours && ourName)
                        {
                            string exe = FirstExe(expanded);
                            if (exe.Length > 0 && Path.IsPathRooted(exe) && !File.Exists(exe)) ours = true;   // 指向已不存在的程式（只看完整路徑）
                        }
                        if (!ours)
                        {
                            if (ourName) Kept.Add("開機自啟項目「" + name + "」指向另一份 Syntra，未刪除");
                            continue;
                        }
                        run.DeleteValue(name, false);
                        Done.Add("已移除開機自動啟動項目「" + name + "」");
                    }
                }
            }
        }
        catch (Exception ex) { Failed.Add("開機自啟登錄項目：" + ex.Message); }

        foreach (string keyPath in new[] { sp.UninstallKey, sp.UninstallKey + ".Source" })
        {
            try
            {
                string loc = null;
                bool exists = false;
                using (RegistryKey k = Registry.CurrentUser.OpenSubKey(keyPath))
                {
                    if (k != null) { exists = true; loc = Convert.ToString(k.GetValue("InstallLocation", "")); }
                }
                if (!exists) continue;
                if (string.IsNullOrEmpty(loc) || SamePath(loc, dir) || !Directory.Exists(loc))
                {
                    Registry.CurrentUser.DeleteSubKeyTree(keyPath, false);
                    Done.Add("已從 Windows「應用程式」清單移除 Syntra");
                }
                else Kept.Add("Windows「應用程式」清單裡的 Syntra 指向另一個安裝位置（" + loc + "），未移除");
            }
            catch (Exception ex) { Failed.Add("解除安裝註冊資訊：" + ex.Message); }
        }
    }

    // ---- %APPDATA%\SyntraHub
    private bool? otherAlive;

    /// <summary>電腦上是否還有另一份 Syntra（例如原始碼版）在用 %APPDATA%\SyntraHub。</summary>
    private bool OtherSyntraCopyAlive()
    {
        if (otherAlive.HasValue) return otherAlive.Value;
        bool alive = false;
        try
        {
            string loc = Path.Combine(hubDir, "current_project_dir.txt");
            if (File.Exists(loc))
            {
                string proj = File.ReadAllText(loc).Trim();
                if (proj.Length > 0 && !IsInside(proj, dir) && File.Exists(Path.Combine(proj, "desktop_app.py")))
                    alive = true;
            }
        }
        catch { }
        otherAlive = alive;
        return alive;
    }

    private void CleanHub(bool sourceAlive)
    {
        if (!Directory.Exists(hubDir)) return;
        if (sourceAlive)
        {
            Kept.Add("%APPDATA%\\SyntraHub 還在被另一份 Syntra（原始碼版）使用，未刪除");
            return;
        }
        int fails = DeleteTree(hubDir);
        if (fails == 0) Done.Add("已刪除 " + hubDir);
        else Failed.Add(hubDir + " 有 " + fails + " 個項目刪不掉");
    }

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)]
    private static extern int DeleteAppContainerProfile(string name);

    /// <summary>審查員沙箱檢查（core/team_check.py）授權沙箱唯讀 Python 安裝資料夾；照 read_grants.txt 移除這些授權。
    /// 檔案格式：第一行沙箱 SID，之後每行一個資料夾。</summary>
    private void RemoveSandboxReadGrants()
    {
        if (sp.Test) return;
        string list = Path.Combine(sp.LocalAppData, @"Syntra_Runtime\sandbox\read_grants.txt");
        string[] lines;
        try { if (!File.Exists(list)) return; lines = File.ReadAllLines(list); } catch { return; }
        if (lines.Length < 2) return;
        string sid = lines[0].Trim();
        if (!sid.StartsWith("S-1-15-2-", StringComparison.OrdinalIgnoreCase)) return;   // 只移除沙箱 SID
        int n = 0;
        for (int i = 1; i < lines.Length; i++)
        {
            string d = lines[i].Trim();
            if (d.Length == 0 || !Directory.Exists(d)) continue;
            try
            {
                var psi = new ProcessStartInfo("icacls", "\"" + d + "\" /remove *" + sid + " /C /Q")
                { UseShellExecute = false, CreateNoWindow = true };
                using (Process p = Process.Start(psi))
                {
                    if (p.WaitForExit(600000) && p.ExitCode == 0) n++;
                    else Failed.Add("移除沙箱對 " + d + " 的讀取授權失敗");
                }
            }
            catch (Exception ex) { Failed.Add("移除沙箱讀取授權失敗：" + ex.Message); }
        }
        if (n > 0) Done.Add("已移除沙箱對 " + n + " 個 Python 資料夾的唯讀授權");
    }

    private void DeleteSandboxProfile()
    {
        if (sp.Test) return;
        try
        {
            int hr = DeleteAppContainerProfile(SandboxProfile);
            if (hr == 0) Done.Add("已移除沙箱隔離設定檔（" + SandboxProfile + "）");
        }
        catch { }   // Windows 7 沒有這個 API
    }

    private void CleanTemp()
    {
        if (!Directory.Exists(sp.Temp)) return;
        int n = 0;
        foreach (string pattern in new[] { "syntra_ui", "syntra_pdf_*", "syntra_wpn_*" })
        {
            string[] dirs;
            try { dirs = Directory.GetDirectories(sp.Temp, pattern); } catch { continue; }
            foreach (string d in dirs) if (DeleteTree(d) == 0) n++;
        }
        if (n > 0) Done.Add("已清除暫存資料夾 " + n + " 個");
    }

    private void DeletePersonalData()
    {
        foreach (string d in PersonalDataDirs())
        {
            if (!Directory.Exists(d)) continue;
            if (IsInside(d, dir)) continue;   // 在安裝目錄裡，會跟安裝目錄一起刪
            if (IsProtected(d))
            {
                Kept.Add("個人資料位置是系統資料夾，為安全起見不刪除：" + d);
                continue;
            }
            int fails = DeleteTree(d);
            if (fails == 0) Done.Add("已刪除個人資料：" + d);
            else Failed.Add("個人資料 " + d + " 有 " + fails + " 個項目刪不掉（可能被其他程式開著）");
        }
    }

    // ---- 一鍵安裝版
    /// <summary>保留程式資料夾，只刪一鍵安裝建立的東西：.venv、.syntra、__pycache__、Python 標記檔。</summary>
    private void CleanSourceFolder()
    {
        DirTouched = false;
        int fails = 0, n = 0;
        foreach (string sub in new[] { ".venv", ".syntra" })
        {
            string d = Path.Combine(dir, sub);
            if (Directory.Exists(d)) { fails += DeleteTree(d); n++; }
        }
        string marker = Path.Combine(dir, PythonMarker);
        if (File.Exists(marker) && !opt.RemovePython)
            Kept.Add("一鍵安裝時自動裝的 Python 沒有移除（其他程式可能也在用）");
        if (File.Exists(marker)) DeleteFile(marker);
        int caches = 0;
        fails += DeletePycache(dir, ref caches);
        if (fails == 0) Done.Add("已刪除一鍵安裝建立的執行環境（.venv）與快取（" + (n + caches) + " 個資料夾）");
        else Failed.Add("執行環境有 " + fails + " 個項目刪不掉（可能被其他程式開著）");
        Kept.Add("程式資料夾保留（沒有勾選刪除）：" + dir);
    }

    private static int DeletePycache(string root, ref int count)
    {
        int fails = 0;
        string[] subs;
        try { subs = Directory.GetDirectories(root); } catch { return 0; }
        foreach (string d in subs)
        {
            string name = Path.GetFileName(d);
            try { if ((File.GetAttributes(d) & FileAttributes.ReparsePoint) != 0) continue; } catch { continue; }
            if (name == ".git" || name.StartsWith(".venv", StringComparison.OrdinalIgnoreCase) || name == "node_modules") continue;
            if (name == "__pycache__") { fails += DeleteTree(d); count++; }
            else fails += DeletePycache(d, ref count);
        }
        return fails;
    }

    private void RemoveAutoPython()
    {
        string id = AutoInstalledPython;
        if (id == null) return;
        if (sp.Test) { Done.Add("（測試模式）略過移除 Python：" + id); return; }
        try
        {
            var psi = new ProcessStartInfo("winget",
                "uninstall -e --id " + id + " --scope user --silent --disable-interactivity --accept-source-agreements")
            { UseShellExecute = false, CreateNoWindow = true };
            using (Process p = Process.Start(psi))
            {
                if (!p.WaitForExit(600000)) { try { p.Kill(); } catch { } Failed.Add("移除 Python 逾時"); return; }
                if (p.ExitCode == 0) Done.Add("已移除一鍵安裝時自動裝的 Python（" + id + "）");
                else Failed.Add("移除 Python 失敗（winget 代碼 " + p.ExitCode + "），可到 Windows「設定 → 應用程式」手動移除");
            }
        }
        catch (Exception ex) { Failed.Add("移除 Python 失敗：" + ex.Message); }
    }

    /// <summary>個人資料真的放在安裝目錄裡：安裝目錄是個人資料候選位置之一，而且其他候選位置都不存在
    /// （runtime_paths.user_data_root 在「文件」不能寫入時會退回 %LOCALAPPDATA%\Syntra＝預設安裝目錄）。</summary>
    private bool PersonalDataLivesInInstallDir()
    {
        bool candidate = false, elsewhere = false;
        foreach (string d in PersonalDataDirs())
        {
            if (SamePath(d, dir)) candidate = true;
            else if (Directory.Exists(d)) elsewhere = true;
        }
        return candidate && !elsewhere && Directory.Exists(Path.Combine(dir, "user_profile"));
    }

    // ---- 安裝目錄
    private List<string> ReadManifest()
    {
        var names = new List<string>();
        string mf = Path.Combine(dir, "install_manifest.txt");
        if (File.Exists(mf))
        {
            try
            {
                foreach (string raw in File.ReadAllLines(mf, Encoding.UTF8))
                {
                    string s = raw.Trim();
                    if (s.Length == 0 || s.StartsWith("#")) continue;
                    if (s.IndexOfAny(new[] { '\\', '/', ':' }) >= 0 || s == "." || s == "..") continue;
                    names.Add(s);
                }
            }
            catch { }
        }
        if (names.Count == 0) names.AddRange(DefaultManifest);
        foreach (string must in new[] { "Uninstall.exe", "Uninstall.bat", "install_manifest.txt" })
            if (!names.Contains(must)) names.Add(must);
        return names;
    }

    private void RemoveInstallDir(bool forceWhole)
    {
        DirTouched = true;
        bool dedicated = forceWhole || IsDedicatedDir();
        // 使用者資料根目錄剛好就是安裝目錄（例如「文件」不能寫入時退回 %LOCALAPPDATA%\Syntra）而且選擇保留
        var keepNames = new List<string>();
        if (!opt.Purge && PersonalDataLivesInInstallDir())
        {
            foreach (string sub in UserDataSubdirs)
                if (Directory.Exists(Path.Combine(dir, sub))) keepNames.Add(sub);
        }
        if (keepNames.Count > 0)
            Kept.Add("個人資料放在安裝目錄裡，已保留：" + string.Join("、", keepNames.ToArray()) + "（位於 " + dir + "）");

        List<string> targets = new List<string>();
        if (dedicated)
        {
            try { targets.AddRange(Directory.GetFileSystemEntries(dir)); } catch { }
        }
        else
        {
            foreach (string name in ReadManifest()) targets.Add(Path.Combine(dir, name));
            Kept.Add("安裝目錄不是 Syntra 專用資料夾，只刪安裝時放進去的檔案：" + dir);
        }

        int fails = 0;
        foreach (string t in targets)
        {
            string name = Path.GetFileName(t);
            if (keepNames.Exists(k => string.Equals(k, name, StringComparison.OrdinalIgnoreCase))) continue;
            if (Directory.Exists(t)) fails += DeleteTree(t);
            else if (File.Exists(t)) fails += DeleteFile(t) ? 0 : 1;
        }

        bool empty = false;
        try { empty = Directory.GetFileSystemEntries(dir).Length == 0; } catch { }
        if (empty)
        {
            try { Directory.Delete(dir, false); } catch { }
        }
        // 剩下的（多半是正在執行的 Uninstall.exe 本身）交給結束後的 cmd 處理
        DirFullyRemovable = (dedicated || empty) && keepNames.Count == 0;
        if (!Directory.Exists(dir)) Done.Add("已刪除安裝目錄：" + dir);
        else if (fails <= 1) Done.Add("已刪除安裝目錄的程式檔：" + dir);
        else Failed.Add("安裝目錄有 " + fails + " 個項目刪不掉（可能被其他程式開著），可稍後手動刪除：" + dir);
    }

    // ---- 刪除工具（不跟進目錄連結／junction，避免刪到連結指向的別處資料）
    private static bool DeleteFile(string f)
    {
        for (int i = 0; i < 3; i++)
        {
            try
            {
                File.SetAttributes(f, FileAttributes.Normal);
                File.Delete(f);
                return true;
            }
            catch (FileNotFoundException) { return true; }
            catch (DirectoryNotFoundException) { return true; }
            catch { Thread.Sleep(300); }
        }
        return !File.Exists(f);
    }

    /// <summary>刪掉整個資料夾，盡量刪，回傳刪不掉的項目數。</summary>
    public static int DeleteTree(string path)
    {
        int fails = 0;
        FileAttributes attr;
        try { attr = File.GetAttributes(path); } catch { return 0; }
        if ((attr & FileAttributes.ReparsePoint) != 0)
        {
            try { Directory.Delete(path, false); } catch { fails++; }   // 只刪連結本身
            return fails;
        }
        string[] files = new string[0], dirs = new string[0];
        try { files = Directory.GetFiles(path); } catch { }
        try { dirs = Directory.GetDirectories(path); } catch { }
        foreach (string f in files) if (!DeleteFile(f)) fails++;
        foreach (string d in dirs) fails += DeleteTree(d);
        for (int i = 0; i < 3; i++)
        {
            try
            {
                File.SetAttributes(path, FileAttributes.Directory);
                Directory.Delete(path, false);
                break;
            }
            catch (DirectoryNotFoundException) { break; }
            catch { Thread.Sleep(300); }
        }
        if (Directory.Exists(path) && fails == 0) fails = 1;
        return fails;
    }

    public string Report()
    {
        var sb = new StringBuilder();
        foreach (string s in Done) sb.Append("✔ ").AppendLine(s);
        foreach (string s in Kept) sb.Append("• ").AppendLine(s);
        foreach (string s in Failed) sb.Append("✖ ").AppendLine(s);
        return sb.ToString();
    }
}

/// <summary>跟安裝程式同一套深色外觀：上方標題列、中間內容、下方按鈕列。</summary>
internal class WizardForm : Form
{
    protected readonly Label TitleLabel, SubtitleLabel;
    protected readonly Panel Content, Footer;
    protected static readonly Color Bg = Color.FromArgb(15, 18, 26);
    protected static readonly Color Bar = Color.FromArgb(24, 30, 44);
    protected static readonly Color Muted = Color.FromArgb(203, 213, 225);

    public WizardForm(string title, string subtitle)
    {
        Text = "解除安裝 Syntra Agent";
        Size = new Size(600, 520);
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        MinimizeBox = false;
        BackColor = Bg;
        ForeColor = Color.White;
        Font = new Font("Microsoft JhengHei UI", 9.5F);
        try { Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location); } catch { }

        var header = new Panel { Dock = DockStyle.Top, Height = 74, BackColor = Bar };
        TitleLabel = new Label { Text = title, Font = new Font("Microsoft JhengHei UI", 13F, FontStyle.Bold),
                                 Location = new Point(24, 13), AutoSize = true, ForeColor = Color.White };
        SubtitleLabel = new Label { Text = subtitle, Font = new Font("Microsoft JhengHei UI", 9F),
                                    Location = new Point(25, 44), AutoSize = true, ForeColor = Muted };
        header.Controls.Add(TitleLabel);
        header.Controls.Add(SubtitleLabel);
        Footer = new Panel { Dock = DockStyle.Bottom, Height = 58, BackColor = Bar };
        Content = new Panel { Dock = DockStyle.Fill, BackColor = Bg };
        Controls.Add(Content);
        Controls.Add(Footer);
        Controls.Add(header);
    }

    /// <summary>太長的路徑從中間省略，讓畫面放得下（保留磁碟機與最後的資料夾名稱）。</summary>
    protected static string ShortPath(string p, int max)
    {
        if (string.IsNullOrEmpty(p) || p.Length <= max) return p;
        string root = Path.GetPathRoot(p) ?? "";
        int keep = max - root.Length - 2;
        return root + "…" + p.Substring(p.Length - keep);
    }

    protected Button MakeButton(string text, int x, Color back, Color fore)
    {
        var b = new Button { Text = text, Size = new Size(110, 34), Location = new Point(x, 12),
                             FlatStyle = FlatStyle.Flat, BackColor = back, ForeColor = fore };
        b.FlatAppearance.BorderSize = 0;
        Footer.Controls.Add(b);
        return b;
    }
}

/// <summary>第 1 步：確認要移除什麼。</summary>
internal sealed class ConfirmForm : WizardForm
{
    public bool PurgeChosen, DeleteFolderChosen, RemovePythonChosen;

    public ConfirmForm(Uninstaller u)
        : base("要從這台電腦移除 Syntra Agent 嗎？",
               u.SourceMode ? "一鍵安裝版（原始碼資料夾）" : "安裝版")
    {
        int y = 16;
        string what = u.SourceMode
            ? "會移除：\n" +
              "• 一鍵安裝建立的執行環境（.venv）與快取\n" +
              "• 桌面、開始功能表、開機啟動的捷徑與自動啟動設定\n" +
              "• Windows「應用程式」清單裡的項目、啟動跳板、沙箱設定檔與暫存檔"
            : "會移除：\n" +
              "• 程式本體：" + ShortPath(u.Dir, 56) + "\n" +
              "• 桌面、開始功能表、開機啟動的捷徑與自動啟動設定\n" +
              "• Windows「應用程式」清單裡的項目、啟動跳板、沙箱設定檔與暫存檔";
        var body = new Label { Text = what, Location = new Point(24, y), Size = new Size(540, 86), ForeColor = Muted };
        Content.Controls.Add(body);
        y += 94;

        CheckBox chkFolder = null, chkPython = null;
        if (u.SourceMode)
        {
            if (u.CanDeleteSourceFolder)
            {
                chkFolder = new CheckBox { Text = "同時刪除程式資料夾本身：\n" + ShortPath(u.Dir, 64), Location = new Point(24, y),
                                           Size = new Size(540, 40), ForeColor = Color.White, CheckAlign = ContentAlignment.TopLeft,
                                           TextAlign = ContentAlignment.TopLeft };
                Content.Controls.Add(chkFolder);
            }
            else
            {
                Content.Controls.Add(new Label {
                    Text = "程式資料夾會保留（" + (u.IsGitRepo ? "這是 git 專案" : "這是系統資料夾") + "）：\n" + ShortPath(u.Dir, 64),
                    Location = new Point(24, y), Size = new Size(540, 40), ForeColor = Color.FromArgb(148, 163, 184) });
            }
            y += 44;
            string py = u.AutoInstalledPython;
            if (py != null)
            {
                chkPython = new CheckBox { Text = "同時移除一鍵安裝時自動裝的 Python（" + py + "）\n其他程式若也在用 Python 請不要勾",
                                           Location = new Point(24, y), Size = new Size(540, 40), ForeColor = Color.White,
                                           CheckAlign = ContentAlignment.TopLeft, TextAlign = ContentAlignment.TopLeft };
                Content.Controls.Add(chkPython);
                y += 46;
            }
        }

        string existing = "";
        foreach (string d in u.PersonalDataDirs()) if (Directory.Exists(d)) existing += "\n" + ShortPath(d, 64);
        var chkPurge = new CheckBox
        {
            Text = "同時刪除我的個人資料（設定、API 金鑰、對話紀錄、記憶、學到的軟體操作）" +
                   (existing.Length > 0 ? existing : "\n   （目前找不到個人資料夾）"),
            Location = new Point(24, y), Size = new Size(540, 62), ForeColor = Color.FromArgb(251, 191, 36),
            CheckAlign = ContentAlignment.TopLeft, TextAlign = ContentAlignment.TopLeft
        };
        Content.Controls.Add(chkPurge);
        y += 66;
        Content.Controls.Add(new Label {
            Text = "不勾選＝保留個人資料，之後重新安裝會自動接回原本的設定。勾選的項目刪除後無法復原。",
            Location = new Point(24, y), Size = new Size(540, 40), ForeColor = Color.FromArgb(148, 163, 184),
            Font = new Font("Microsoft JhengHei UI", 8.8F) });

        Button btnCancel = MakeButton("取消", 462, Color.FromArgb(51, 65, 85), Color.White);
        Button btnOk = MakeButton("解除安裝", 342, Color.FromArgb(220, 38, 38), Color.White);
        btnCancel.DialogResult = DialogResult.Cancel;
        btnOk.Click += (s, e) =>
        {
            PurgeChosen = chkPurge.Checked;
            DeleteFolderChosen = chkFolder != null && chkFolder.Checked;
            RemovePythonChosen = chkPython != null && chkPython.Checked;
            var risky = new List<string>();
            if (PurgeChosen) risky.Add("個人資料（含 API 金鑰與對話紀錄）");
            if (DeleteFolderChosen) risky.Add("程式資料夾 " + u.Dir);
            if (risky.Count > 0 && MessageBox.Show(this, "確定要永久刪除：\n• " + string.Join("\n• ", risky.ToArray()) + "\n\n刪除後無法復原。",
                    "確認刪除", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                return;
            DialogResult = DialogResult.OK;
            Close();
        };
        AcceptButton = btnCancel;   // 按 Enter 不會誤刪
        CancelButton = btnCancel;
    }
}

/// <summary>第 2、3 步：進度條，完成後顯示結果。</summary>
internal sealed class ProgressForm : WizardForm
{
    public int ExitCode = 1;
    private bool running = true;
    private readonly Label status;
    private readonly ProgressBar bar;
    private readonly TextBox result;
    private readonly Button btnDone;

    public ProgressForm(Uninstaller u)
        : base("正在解除安裝 Syntra Agent...", "請稍候，完成前請不要關閉這個視窗")
    {
        status = new Label { Text = "準備中...", Location = new Point(24, 24), Size = new Size(540, 26),
                             Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold) };
        bar = new ProgressBar { Location = new Point(24, 56), Size = new Size(540, 22), Minimum = 0, Maximum = 100 };
        result = new TextBox { Location = new Point(24, 92), Size = new Size(540, 250), Multiline = true, ReadOnly = true,
                               ScrollBars = ScrollBars.Vertical, BackColor = Color.FromArgb(30, 41, 59), ForeColor = Color.White,
                               BorderStyle = BorderStyle.FixedSingle, Visible = false };
        Content.Controls.Add(status);
        Content.Controls.Add(bar);
        Content.Controls.Add(result);
        btnDone = MakeButton("完成", 462, Color.FromArgb(16, 185, 129), Color.FromArgb(4, 19, 13));
        btnDone.Enabled = false;
        btnDone.Click += (s, e) => Close();
        FormClosing += (s, e) => { if (running) e.Cancel = true; };

        u.Progress = (text, pct) => BeginInvoke(new Action(() =>
        {
            status.Text = text;
            bar.Value = Math.Max(0, Math.Min(100, pct));
        }));
        Shown += (s, e) => ThreadPool.QueueUserWorkItem(_ =>
        {
            int code = 0;
            try { u.Run(); }
            catch (Exception ex) { u.Failed.Add("未預期的錯誤：" + ex.Message); code = 1; }
            if (u.Failed.Count > 0 && code == 0) code = 4;
            ExitCode = code;
            BeginInvoke(new Action(() =>
            {
                running = false;
                bar.Value = 100;
                TitleLabel.Text = code == 0 ? "Syntra Agent 已移除" : "Syntra Agent 已移除（部分項目未刪除）";
                SubtitleLabel.Text = code == 0 ? "所有項目都已清除完畢" : "下面標 ✖ 的項目沒刪掉，可稍後手動處理";
                status.Text = "處理結果：";
                result.Text = u.Report().Replace("\n", "\r\n").Replace("\r\r\n", "\r\n");
                result.Visible = true;
                result.Select(0, 0);
                btnDone.Enabled = true;
                btnDone.Focus();
            }));
        });
    }
}

internal static class UninstallProgram
{
    [STAThread]
    private static int Main(string[] args)
    {
        var opt = new UninstallOptions();
        opt.InstallDir = AppDomain.CurrentDomain.BaseDirectory;
        foreach (string a in args)
        {
            if (a.Equals("/S", StringComparison.OrdinalIgnoreCase)) opt.Silent = true;
            else if (a.Equals("/PURGE", StringComparison.OrdinalIgnoreCase)) opt.Purge = true;
            else if (a.Equals("/DELETEFOLDER", StringComparison.OrdinalIgnoreCase)) opt.DeleteFolder = true;
            else if (a.Equals("/REMOVEPYTHON", StringComparison.OrdinalIgnoreCase)) opt.RemovePython = true;
            else if (a.Equals("/_STAGE2", StringComparison.OrdinalIgnoreCase)) opt.Stage2 = true;
            else if (a.Equals("/_UI", StringComparison.OrdinalIgnoreCase)) opt.ShowResult = true;
            else if (a.StartsWith("/D=", StringComparison.OrdinalIgnoreCase)) opt.InstallDir = a.Substring(3).Trim('"');
            else if (a.StartsWith("/TESTROOT=", StringComparison.OrdinalIgnoreCase)) opt.TestRoot = a.Substring(10).Trim('"');
        }
        opt.InstallDir = Uninstaller.Norm(opt.InstallDir);
        SysPaths sp = string.IsNullOrEmpty(opt.TestRoot) ? SysPaths.Real() : SysPaths.ForTest(Uninstaller.Norm(opt.TestRoot));
        // 目前目錄不能留在要刪的資料夾裡（從 解除安裝_Syntra.bat 開啟時會繼承它）
        try { Directory.CreateDirectory(sp.Temp); Environment.CurrentDirectory = sp.Temp; } catch { }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);

        var u = new Uninstaller(opt, sp);
        if (Directory.Exists(opt.InstallDir) && !u.LooksLikeSyntraInstall())
        {
            Fail(opt, "這個資料夾看起來不是 Syntra 的安裝目錄，為了安全不會刪除任何東西：\n" + opt.InstallDir);
            return 3;
        }

        // 第一階段：詢問；在安裝目錄裡執行時，把自己複製到暫存資料夾再執行（才刪得掉安裝目錄裡的 Uninstall.exe）
        if (!opt.Stage2)
        {
            if (!opt.Silent)
            {
                using (var f = new ConfirmForm(u))
                {
                    if (f.ShowDialog() != DialogResult.OK) return 2;
                    opt.Purge = f.PurgeChosen;
                    opt.DeleteFolder = f.DeleteFolderChosen;
                    opt.RemovePython = f.RemovePythonChosen;
                }
                opt.ShowResult = true;
            }
            string self = Assembly.GetExecutingAssembly().Location;
            if (Uninstaller.IsInside(self, opt.InstallDir))
            {
                try
                {
                    string copy = Path.Combine(sp.Temp, "SyntraUninstall_" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".exe");
                    File.Copy(self, copy, true);
                    var psi = new ProcessStartInfo(copy, opt.ToArgs()) { UseShellExecute = false, WorkingDirectory = sp.Temp };
                    Process child = Process.Start(psi);
                    if (opt.Silent)
                    {
                        child.WaitForExit();
                        return child.ExitCode;
                    }
                    return 0;
                }
                catch (Exception ex)
                {
                    Fail(opt, "無法啟動解除安裝：" + ex.Message);
                    return 1;
                }
            }
        }

        // 第二階段（或不在安裝目錄裡執行時）：真正清除
        int code;
        if (opt.ShowResult)
        {
            using (var pf = new ProgressForm(u))
            {
                Application.Run(pf);
                code = pf.ExitCode;
            }
        }
        else
        {
            code = 0;
            try { u.Run(); }
            catch (Exception ex) { u.Failed.Add("未預期的錯誤：" + ex.Message); code = 1; }
            if (u.Failed.Count > 0 && code == 0) code = 4;
        }

        try
        {
            File.WriteAllText(Path.Combine(sp.Temp, "Syntra_uninstall.log"),
                DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "  解除安裝 " + opt.InstallDir + "\r\n" + u.Report(), new UTF8Encoding(true));
        }
        catch { }

        ScheduleFinalCleanup(opt, u, sp);
        return code;
    }

    /// <summary>結束後由獨立的 cmd 收尾：刪掉第一階段的 Uninstall.exe、安裝目錄剩下的部分、暫存的自己。</summary>
    private static void ScheduleFinalCleanup(UninstallOptions opt, Uninstaller u, SysPaths sp)
    {
        var cmds = new List<string>();
        string dir = opt.InstallDir;
        if (u.DirTouched && Directory.Exists(dir))
        {
            if (u.DirFullyRemovable)
                cmds.Add("for /l %i in (1,1,15) do @if exist \"" + dir + "\" (rmdir /s /q \"" + dir + "\" 2>nul & ping -n 2 127.0.0.1 >nul)");
            else
            {
                string ue = Path.Combine(dir, "Uninstall.exe");
                cmds.Add("for /l %i in (1,1,15) do @if exist \"" + ue + "\" (del /f /q \"" + ue + "\" 2>nul & ping -n 2 127.0.0.1 >nul)");
                cmds.Add("rmdir \"" + dir + "\" 2>nul");
            }
        }
        // 暫存資料夾裡的自己（第二階段複本，或 解除安裝_Syntra.bat 編譯出來的）
        string self = Assembly.GetExecutingAssembly().Location;
        if (Path.GetFileName(self).StartsWith("SyntraUninstall_", StringComparison.OrdinalIgnoreCase))
            cmds.Add("del /f /q \"" + self + "\" 2>nul");
        if (cmds.Count == 0) return;
        try
        {
            string line = "ping -n 3 127.0.0.1 >nul & " + string.Join(" & ", cmds.ToArray());
            var psi = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "cmd.exe"), "/d /c \"" + line + "\"")
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                WorkingDirectory = Directory.Exists(sp.Temp) ? sp.Temp : Path.GetTempPath()
            };
            Process.Start(psi);
        }
        catch { }
    }

    private static void Fail(UninstallOptions opt, string msg)
    {
        if (opt.Silent && !opt.ShowResult) { try { Console.Error.WriteLine(msg); } catch { } return; }
        MessageBox.Show(msg, "解除安裝 Syntra Agent", MessageBoxButtons.OK, MessageBoxIcon.Warning);
    }
}
