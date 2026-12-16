using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Syntra Windows 安裝嚮導")]
[assembly: AssemblyProduct("Syntra Agent")]
[assembly: AssemblyDescription("Syntra Agent MIT 開源多代理桌面協作平台安裝程式")]
[assembly: AssemblyVersion("1.0.0.0")]

internal class ModernWizardForm : Form
{
    private Panel headerPanel;
    private Label titleLabel;
    private Label subtitleLabel;
    private Panel contentPanel;
    private Panel footerPanel;
    private Button btnBack;
    private Button btnNext;
    private Button btnCancel;

    private int currentStep = 0;

    private TextBox txtPath;
    private Label lblDiskInfo;
    private CheckBox chkDesktopShortcut;
    private CheckBox chkStartMenuAndUninstall;
    private CheckBox chkAutoStart;
    private TextBox txtLicenseKey;
    private ProgressBar progressBar;
    private Label lblStatus;
    private CheckBox chkLaunchNow;
    private CheckBox chkAgreeTerms;
    private bool optAgreeTerms = false;
    private const string SITE_URL = "https://syntraagent.keli260530.workers.dev";

    private string installPath;
    private bool optDesktopShortcut = true;
    private bool optStartMenuAndUninstall = true;
    private bool optAutoStart = false;
    private string optLicenseKey = "";

    private const long MIN_FREE_MB = 350;

    public ModernWizardForm()
    {
        InitializeComponents();
        ShowStep(0);
    }

    private void InitializeComponents()
    {
        this.Text = "Syntra Agent 安裝程式 (V1.000 · MIT)";
        this.Size = new Size(600, 540);
        this.StartPosition = FormStartPosition.CenterScreen;
        this.FormBorderStyle = FormBorderStyle.FixedDialog;
        this.MaximizeBox = false;
        this.BackColor = Color.FromArgb(15, 18, 26);
        this.ForeColor = Color.White;
        this.Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Regular);

        headerPanel = new Panel
        {
            Dock = DockStyle.Top,
            Height = 74,
            BackColor = Color.FromArgb(24, 30, 44)
        };
        titleLabel = new Label
        {
            Text = "Syntra Agent 安裝嚮導",
            Font = new Font("Microsoft JhengHei UI", 13F, FontStyle.Bold),
            ForeColor = Color.White,
            Location = new Point(24, 13),
            AutoSize = true
        };
        subtitleLabel = new Label
        {
            Text = "MIT 開源核心 · 內建獨立環境 · 自動適應您的電腦設定",
            Font = new Font("Microsoft JhengHei UI", 9F),
            ForeColor = Color.FromArgb(203, 213, 225),
            Location = new Point(25, 42),
            AutoSize = true
        };
        headerPanel.Controls.Add(titleLabel);
        headerPanel.Controls.Add(subtitleLabel);

        footerPanel = new Panel
        {
            Dock = DockStyle.Bottom,
            Height = 58,
            BackColor = Color.FromArgb(24, 30, 44)
        };
        btnCancel = new Button
        {
            Text = "取消",
            Size = new Size(86, 34),
            Location = new Point(486, 12),
            FlatStyle = FlatStyle.Flat,
            BackColor = Color.FromArgb(51, 65, 85),
            ForeColor = Color.White
        };
        btnCancel.Click += (s, e) => { if (currentStep == 2) return; this.Close(); };

        btnNext = new Button
        {
            Text = "下一步 >",
            Size = new Size(100, 34),
            Location = new Point(376, 12),
            FlatStyle = FlatStyle.Flat,
            BackColor = Color.FromArgb(16, 185, 129),
            ForeColor = Color.FromArgb(4, 19, 13),
            Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold)
        };
        btnNext.Click += (s, e) => OnNextClicked();

        btnBack = new Button
        {
            Text = "< 上一步",
            Size = new Size(86, 34),
            Location = new Point(280, 12),
            FlatStyle = FlatStyle.Flat,
            BackColor = Color.FromArgb(51, 65, 85),
            ForeColor = Color.White,
            Visible = false
        };
        btnBack.Click += (s, e) => { if (currentStep > 0 && currentStep != 2) ShowStep(currentStep - 1); };

        footerPanel.Controls.Add(btnBack);
        footerPanel.Controls.Add(btnNext);
        footerPanel.Controls.Add(btnCancel);

        contentPanel = new Panel
        {
            Dock = DockStyle.Fill,
            Padding = new Padding(24, 18, 24, 18),
            BackColor = Color.FromArgb(15, 18, 26)
        };

        this.Controls.Add(contentPanel);
        this.Controls.Add(footerPanel);
        this.Controls.Add(headerPanel);

        // 預設安裝至使用者專屬目錄（免系統管理員權限，絕不污染桌面）
        installPath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Syntra");
    }

    private void UpdateDiskSpaceLabel()
    {
        if (lblDiskInfo == null) return;
        try
        {
            string full = Path.GetFullPath(installPath);
            string root = Path.GetPathRoot(full);
            DriveInfo di = new DriveInfo(root);
            long freeMb = di.AvailableFreeSpace / (1024L * 1024L);
            if (freeMb < MIN_FREE_MB)
            {
                lblDiskInfo.ForeColor = Color.FromArgb(248, 113, 113);
                lblDiskInfo.Text = string.Format("⚠ 磁碟 {0} 剩餘空間不足：{1:N0} MB（至少需要 {2} MB）", root, freeMb, MIN_FREE_MB);
            }
            else
            {
                lblDiskInfo.ForeColor = Color.FromArgb(52, 211, 153);
                lblDiskInfo.Text = string.Format("✓ 磁碟 {0} 剩餘空間：{1:N0} MB（需求約 {2} MB）", root, freeMb, MIN_FREE_MB);
            }
        }
        catch
        {
            lblDiskInfo.ForeColor = Color.FromArgb(251, 191, 36);
            lblDiskInfo.Text = "請選擇有效的本機安裝路徑。";
        }
    }

    private bool ValidateInstallTarget(out string errorMessage)
    {
        errorMessage = "";
        if (string.IsNullOrWhiteSpace(installPath))
        {
            errorMessage = "安裝路徑不可為空白。";
            return false;
        }
        try
        {
            string full = Path.GetFullPath(installPath);
            string root = Path.GetPathRoot(full);
            DriveInfo di = new DriveInfo(root);
            long freeMb = di.AvailableFreeSpace / (1024L * 1024L);
            if (freeMb < MIN_FREE_MB)
            {
                errorMessage = string.Format("磁碟 {0} 剩餘空間僅 {1:N0} MB，至少需要 {2} MB。", root, freeMb, MIN_FREE_MB);
                return false;
            }
            bool existed = Directory.Exists(full);
            if (!existed) Directory.CreateDirectory(full);
            string probe = Path.Combine(full, ".syntra_write_probe_" + Guid.NewGuid().ToString("N"));
            File.WriteAllText(probe, "ok");
            File.Delete(probe);
            if (!existed && Directory.GetFileSystemEntries(full).Length == 0)
            {
                try { Directory.Delete(full); } catch { }
            }
            return true;
        }
        catch (UnauthorizedAccessException)
        {
            errorMessage = "無法寫入目標路徑（權限不足）。建議改選個人目錄（預設 %LOCALAPPDATA%\\Syntra）或以系統管理員身分執行。";
            return false;
        }
        catch (Exception ex)
        {
            errorMessage = "無法使用此安裝路徑：" + ex.Message;
            return false;
        }
    }

    private void ShowStep(int step)
    {
        currentStep = step;
        contentPanel.Controls.Clear();

        if (step == 0)
        {
            titleLabel.Text = "歡迎使用 Syntra Agent 安裝程式";
            subtitleLabel.Text = "選擇安裝資料夾（內建獨立環境，無需另外安裝 Python）";
            btnBack.Visible = false;
            btnNext.Text = "下一步 >";
            btnNext.Enabled = true;

            Label lblIntro = new Label
            {
                Text = "Syntra 提供類似 OpenCode 的帶 UI 多代理桌面執行環境與本機安全沙箱（MIT 開源）。\n本安裝程式不包含任何 AI 模型權重或 API Key，安裝後可自由接入自有 API 或本機模型。",
                Location = new Point(24, 16),
                Size = new Size(530, 46),
                ForeColor = Color.White
            };

            Label lblPath = new Label
            {
                Text = "目標安裝路徑（預設為個人應用目錄，免系統管理員權限）：",
                Location = new Point(24, 78),
                AutoSize = true,
                Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold),
                ForeColor = Color.White
            };

            txtPath = new TextBox
            {
                Text = installPath,
                Location = new Point(24, 106),
                Size = new Size(430, 26),
                BackColor = Color.FromArgb(30, 41, 59),
                ForeColor = Color.White,
                BorderStyle = BorderStyle.FixedSingle
            };
            txtPath.TextChanged += (s, e) => { installPath = txtPath.Text.Trim(); UpdateDiskSpaceLabel(); };

            Button btnBrowse = new Button
            {
                Text = "瀏覽...",
                Location = new Point(464, 105),
                Size = new Size(84, 28),
                FlatStyle = FlatStyle.Flat,
                BackColor = Color.FromArgb(51, 65, 85),
                ForeColor = Color.White
            };
            btnBrowse.Click += (s, e) =>
            {
                using (FolderBrowserDialog fbd = new FolderBrowserDialog())
                {
                    fbd.SelectedPath = Directory.Exists(installPath) ? installPath : Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
                    if (fbd.ShowDialog() == DialogResult.OK)
                    {
                        string chosen = fbd.SelectedPath.TrimEnd('\\');
                        if (!chosen.EndsWith("\\Syntra", StringComparison.OrdinalIgnoreCase))
                            chosen = Path.Combine(chosen, "Syntra");
                        txtPath.Text = chosen;
                    }
                }
            };

            lblDiskInfo = new Label
            {
                Location = new Point(24, 142),
                Size = new Size(524, 22),
                ForeColor = Color.FromArgb(52, 211, 153),
                Font = new Font("Microsoft JhengHei UI", 9F, FontStyle.Bold)
            };
            UpdateDiskSpaceLabel();

            chkDesktopShortcut = new CheckBox
            {
                Text = "在桌面建立單一「Syntra」捷徑（不建立額外批次檔）",
                Checked = optDesktopShortcut,
                Location = new Point(24, 180),
                AutoSize = true,
                ForeColor = Color.White,
                Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold)
            };
            chkDesktopShortcut.CheckedChanged += (s, e) => { optDesktopShortcut = chkDesktopShortcut.Checked; };

            chkStartMenuAndUninstall = new CheckBox
            {
                Text = "建立開始功能表捷徑（含「解除安裝 Syntra」）",
                Checked = optStartMenuAndUninstall,
                Location = new Point(24, 212),
                AutoSize = true,
                ForeColor = Color.White
            };
            chkStartMenuAndUninstall.CheckedChanged += (s, e) => { optStartMenuAndUninstall = chkStartMenuAndUninstall.Checked; };

            chkAutoStart = new CheckBox
            {
                Text = "開機時自動於右下角系統列靜默常駐（不彈窗、不搶焦點）",
                Checked = optAutoStart,
                Location = new Point(24, 244),
                AutoSize = true,
                ForeColor = Color.FromArgb(203, 213, 225)
            };
            chkAutoStart.CheckedChanged += (s, e) => { optAutoStart = chkAutoStart.Checked; };

            contentPanel.Controls.Add(lblIntro);
            contentPanel.Controls.Add(lblPath);
            contentPanel.Controls.Add(txtPath);
            contentPanel.Controls.Add(btnBrowse);
            contentPanel.Controls.Add(lblDiskInfo);
            contentPanel.Controls.Add(chkDesktopShortcut);
            contentPanel.Controls.Add(chkStartMenuAndUninstall);
            contentPanel.Controls.Add(chkAutoStart);

            // 同意條款：預設不勾，沒勾不能下一步
            chkAgreeTerms = new CheckBox
            {
                Text = "我已年滿 13 歲（未成年者已取得家長或監護人同意），並已閱讀且同意服務條款與隱私權政策",
                Checked = optAgreeTerms,
                Location = new Point(24, 284),
                Size = new Size(530, 40),
                ForeColor = Color.White,
                AccessibleName = "同意服務條款與隱私權政策"
            };
            chkAgreeTerms.CheckedChanged += (s, e) => { optAgreeTerms = chkAgreeTerms.Checked; btnNext.Enabled = optAgreeTerms; };

            LinkLabel lnkLegal = new LinkLabel
            {
                Text = "閱讀：服務條款　隱私權政策　退款政策",
                Location = new Point(24, 328),
                AutoSize = true,
                LinkColor = Color.FromArgb(125, 211, 252),
                ActiveLinkColor = Color.FromArgb(186, 230, 253),
                VisitedLinkColor = Color.FromArgb(196, 181, 253)
            };
            lnkLegal.Links.Clear();
            lnkLegal.Links.Add(3, 4, SITE_URL + "/terms.html");
            lnkLegal.Links.Add(8, 5, SITE_URL + "/privacy.html");
            lnkLegal.Links.Add(14, 4, SITE_URL + "/refund.html");
            lnkLegal.LinkClicked += (s, e) =>
            {
                try { Process.Start(new ProcessStartInfo((string)e.Link.LinkData) { UseShellExecute = true }); } catch { }
            };
            contentPanel.Controls.Add(chkAgreeTerms);
            contentPanel.Controls.Add(lnkLegal);
            btnNext.Enabled = optAgreeTerms;
        }
        else if (step == 1)
        {
            titleLabel.Text = "核心元件確認與選配授權";
            subtitleLabel.Text = "純淨 MIT 核心即裝即用；獨立閉源 DLC 可於安裝後依需求載入";
            btnBack.Visible = true;
            btnNext.Text = "開始安裝";
            btnNext.Enabled = true;

            Panel pnlCoreItem = new Panel
            {
                Location = new Point(24, 18),
                Size = new Size(524, 62),
                BackColor = Color.FromArgb(20, 38, 44)
            };
            Label lblCoreTitle = new Label
            {
                Text = "☑  Syntra Pure Core 主程式 + 本機隔離沙箱（MIT 開源必要核心）",
                Location = new Point(12, 10),
                AutoSize = true,
                ForeColor = Color.FromArgb(52, 211, 153),
                Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold)
            };
            Label lblCoreSub = new Label
            {
                Text = "包含多代理協作、零閃爍桌控、軟體自主學習、動態模型掃描與沙箱執行環境",
                Location = new Point(32, 35),
                AutoSize = true,
                ForeColor = Color.White,
                Font = new Font("Microsoft JhengHei UI", 8.5F)
            };
            pnlCoreItem.Controls.Add(lblCoreTitle);
            pnlCoreItem.Controls.Add(lblCoreSub);

            Label lblDlcNote = new Label
            {
                Text = "ℹ 官方閉源擴充模組（如進階資安防護 DLC / 專案架構師 DLC）屬獨立商業套件，\n  不包含於開源安裝包中；安裝完成後可隨時於「設定 → DLC 擴充管理」匯入或兌換。",
                Location = new Point(24, 96),
                Size = new Size(524, 42),
                ForeColor = Color.FromArgb(203, 213, 225),
                Font = new Font("Microsoft JhengHei UI", 8.8F)
            };

            Label lblKey = new Label
            {
                Text = "🔑 預先匯入 Ed25519 官方 DLC 授權憑證（選填，留空即以完整開源版啟動）：",
                Location = new Point(24, 156),
                AutoSize = true,
                Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold),
                ForeColor = Color.White
            };

            txtLicenseKey = new TextBox
            {
                Text = optLicenseKey,
                Location = new Point(24, 184),
                Size = new Size(524, 26),
                BackColor = Color.FromArgb(30, 41, 59),
                ForeColor = Color.FromArgb(52, 211, 153),
                BorderStyle = BorderStyle.FixedSingle
            };
            txtLicenseKey.TextChanged += (s, e) => { optLicenseKey = txtLicenseKey.Text.Trim(); };

            Label lblSummary = new Label
            {
                Text = "安裝路徑：" + installPath + "\n升級安裝時將自動保留您的既有對話紀錄、設定與 API 金鑰，絕不覆蓋。",
                Location = new Point(24, 226),
                Size = new Size(524, 42),
                ForeColor = Color.FromArgb(52, 211, 153),
                Font = new Font("Microsoft JhengHei UI", 8.8F)
            };

            contentPanel.Controls.Add(pnlCoreItem);
            contentPanel.Controls.Add(lblDlcNote);
            contentPanel.Controls.Add(lblKey);
            contentPanel.Controls.Add(txtLicenseKey);
            contentPanel.Controls.Add(lblSummary);
        }
        else if (step == 2)
        {
            titleLabel.Text = "正在安裝 Syntra Agent...";
            subtitleLabel.Text = "正在部署獨立執行環境與捷徑，請稍候";
            btnBack.Visible = false;
            btnNext.Enabled = false;
            btnCancel.Enabled = false;

            lblStatus = new Label
            {
                Text = "正在檢查並準備安裝目錄...",
                Location = new Point(24, 60),
                Size = new Size(524, 26),
                ForeColor = Color.White,
                Font = new Font("Microsoft JhengHei UI", 9.5F, FontStyle.Bold)
            };

            progressBar = new ProgressBar
            {
                Location = new Point(24, 96),
                Size = new Size(524, 24),
                Minimum = 0,
                Maximum = 100,
                Value = 10
            };

            contentPanel.Controls.Add(lblStatus);
            contentPanel.Controls.Add(progressBar);

            ThreadPool.QueueUserWorkItem(RunExtractionWork);
        }
        else if (step == 3)
        {
            titleLabel.Text = "Syntra Agent 安裝完成！";
            subtitleLabel.Text = "所有元件已部署完畢，可隨時從桌面或開始功能表啟動";
            btnBack.Visible = false;
            btnNext.Text = "完成";
            btnNext.Enabled = true;
            btnCancel.Visible = false;

            Label lblDone = new Label
            {
                Text = "🎉 安裝成功！\n\n" +
                       "• 安裝目錄：" + installPath + "\n" +
                       "• 桌面捷徑：" + (optDesktopShortcut ? "已建立單一「Syntra」圖示" : "未建立（依您的選擇）") + "\n" +
                       "• 解除安裝：可於 Windows「設定 → 應用程式」或執行安裝目錄內的 Uninstall.exe 乾淨移除",
                Location = new Point(24, 28),
                Size = new Size(524, 120),
                ForeColor = Color.White
            };

            chkLaunchNow = new CheckBox
            {
                Text = "立即啟動 Syntra Agent",
                Checked = true,
                Location = new Point(24, 168),
                AutoSize = true,
                Font = new Font("Microsoft JhengHei UI", 10F, FontStyle.Bold),
                ForeColor = Color.FromArgb(52, 211, 153)
            };

            contentPanel.Controls.Add(lblDone);
            contentPanel.Controls.Add(chkLaunchNow);
        }
    }

    private void OnNextClicked()
    {
        if (currentStep == 0)
        {
            if (!optAgreeTerms)
            {
                MessageBox.Show(this, "請先閱讀並勾選同意服務條款與隱私權政策。", "需要同意條款", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return;
            }
            string err;
            if (!ValidateInstallTarget(out err))
            {
                MessageBox.Show(this, err, "安裝路徑檢查", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            ShowStep(1);
        }
        else if (currentStep == 1)
        {
            ShowStep(2);
        }
        else if (currentStep == 3)
        {
            if (chkLaunchNow != null && chkLaunchNow.Checked) LaunchSyntra();
            this.Close();
        }
    }

    private void RunExtractionWork(object state)
    {
        try
        {
            UpdateProgress("正在檢查是否已有舊版 Syntra 運行中...", 15);
            Installer.StopRunningInstancesInDir(installPath);

            UpdateProgress("正在準備專屬目錄...", 22);
            if (!Directory.Exists(installPath)) Directory.CreateDirectory(installPath);

            UpdateProgress("正在釋放程式與內建獨立執行環境...", 30);
            Installer.ExtractPayload(installPath, (done, total) =>
                UpdateProgress("正在釋放檔案... " + done + " / " + total, 30 + (int)(52L * done / Math.Max(1, total))));

            UpdateProgress("正在寫入安裝組態...", 85);
            Installer.SaveConfiguration(installPath, optLicenseKey);

            // 不論有沒有勾開始功能表，一律註冊解除安裝（有安裝就要能卸乾淨）
            UpdateProgress("正在註冊解除安裝資訊...", 88);
            Installer.CreateUninstallerAndRegister(installPath);

            if (optDesktopShortcut)
            {
                UpdateProgress("正在桌面建立單一「Syntra」捷徑...", 90);
                Installer.CreateShortcut(
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "Syntra.lnk"),
                    installPath);
            }

            if (optStartMenuAndUninstall)
            {
                UpdateProgress("正在建立開始功能表捷徑...", 94);
                string smDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "Syntra");
                Directory.CreateDirectory(smDir);
                Installer.CreateShortcut(Path.Combine(smDir, "Syntra.lnk"), installPath);
                string unExe = Path.Combine(installPath, "Uninstall.exe");
                if (File.Exists(unExe))
                    Installer.CreateShortcut(Path.Combine(smDir, "解除安裝 Syntra.lnk"), installPath, unExe, "解除安裝 Syntra Agent");
            }

            if (optAutoStart)
            {
                Installer.SetAutoStart(installPath, true);
            }

            UpdateProgress("安裝完成！", 100);
            Thread.Sleep(250);
            this.Invoke(new Action(() => ShowStep(3)));
        }
        catch (Exception ex)
        {
            this.Invoke(new Action(() =>
            {
                MessageBox.Show(this, "安裝過程發生錯誤：\n" + ex.Message, "安裝錯誤", MessageBoxButtons.OK, MessageBoxIcon.Error);
                btnCancel.Enabled = true;
                btnBack.Visible = true;
            }));
        }
    }

    private void LaunchSyntra()
    {
        try
        {
            string exePath = Path.Combine(installPath, "Syntra.exe");
            if (File.Exists(exePath))
            {
                Process.Start(new ProcessStartInfo(exePath) { WorkingDirectory = installPath, UseShellExecute = true });
            }
        }
        catch { }
    }

    private void UpdateProgress(string text, int val)
    {
        if (this.InvokeRequired)
        {
            this.Invoke(new Action(() => UpdateProgress(text, val)));
            return;
        }
        if (lblStatus != null) lblStatus.Text = text;
        if (progressBar != null) progressBar.Value = Math.Min(100, Math.Max(0, val));
    }
}

internal static class Installer
{
    private const string UNINSTALL_REG_KEY = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\Syntra";
    private const string RUN_REG_KEY = @"Software\Microsoft\Windows\CurrentVersion\Run";

    // 重裝／升級時永不覆蓋的使用者資料
    private static readonly string[] KeepIfExists = {
        "data/mcp_servers.json",
        "data/settings.json",
        "data/api_providers.json",
        "data/google_token.json",
        "data/dlc_licenses.json"
    };

    public static void StopRunningInstancesInDir(string installPath)
    {
        try
        {
            string normRoot = Path.GetFullPath(installPath).TrimEnd('\\') + "\\";
            int selfPid = Process.GetCurrentProcess().Id;
            foreach (Process p in Process.GetProcessesByName("Syntra"))
            {
                try
                {
                    if (p.Id == selfPid) continue;
                    string exe = p.MainModule != null ? p.MainModule.FileName : "";
                    if (!string.IsNullOrEmpty(exe) && exe.StartsWith(normRoot, StringComparison.OrdinalIgnoreCase))
                    {
                        try { p.CloseMainWindow(); } catch { }
                        if (!p.WaitForExit(2000))
                        {
                            try { p.Kill(); p.WaitForExit(2000); } catch { }
                        }
                    }
                }
                catch { }
                finally { try { p.Dispose(); } catch { } }
            }
        }
        catch { }
    }

    public static void ExtractPayload(string installPath, Action<int, int> progress)
    {
        Assembly asm = Assembly.GetExecutingAssembly();
        string resourceName = null;
        foreach (string n in asm.GetManifestResourceNames())
            if (n.EndsWith(".zip", StringComparison.OrdinalIgnoreCase)) { resourceName = n; break; }
        if (resourceName == null) throw new InvalidOperationException("安裝程式內找不到程式封包");

        string root = Path.GetFullPath(installPath).TrimEnd('\\') + "\\";
        // 記錄安裝放進去的最上層項目，解除安裝時（安裝在非專用資料夾）只刪這些
        var topLevel = new List<string>();
        bool dataExisted = Directory.Exists(Path.Combine(root, "data"));
        using (Stream stream = asm.GetManifestResourceStream(resourceName))
        using (ZipArchive zip = new ZipArchive(stream, ZipArchiveMode.Read))
        {
            int total = zip.Entries.Count, done = 0;
            foreach (ZipArchiveEntry entry in zip.Entries)
            {
                done++;
                string rel = entry.FullName.Replace('\\', '/');
                string target = Path.GetFullPath(Path.Combine(root, rel));
                if (!target.StartsWith(root, StringComparison.OrdinalIgnoreCase)) continue;
                string top = rel.Split('/')[0];
                if (top.Length > 0 && !topLevel.Contains(top)) topLevel.Add(top);
                if (rel.EndsWith("/")) { Directory.CreateDirectory(target); continue; }
                if (Array.IndexOf(KeepIfExists, rel) >= 0 && File.Exists(target)) continue;
                Directory.CreateDirectory(Path.GetDirectoryName(target));
                entry.ExtractToFile(target, true);
                if (progress != null && (done % 200 == 0 || done == total)) progress(done, total);
            }
        }
        WriteManifest(root, topLevel, dataExisted);
    }

    private static void WriteManifest(string root, List<string> topLevel, bool dataExisted)
    {
        try
        {
            string mf = Path.Combine(root, "install_manifest.txt");
            var names = new List<string>();
            if (File.Exists(mf))   // 升級安裝：保留舊清單的項目
                foreach (string l in File.ReadAllLines(mf, Encoding.UTF8))
                    if (l.Trim().Length > 0 && !l.StartsWith("#") && !names.Contains(l.Trim())) names.Add(l.Trim());
            foreach (string t in topLevel) if (!names.Contains(t)) names.Add(t);
            if (!dataExisted && !names.Contains("data")) names.Add("data");
            foreach (string t in new[] { "Uninstall.bat", "install_manifest.txt" }) if (!names.Contains(t)) names.Add(t);
            File.WriteAllText(mf, "# Syntra 安裝時放進這個資料夾的項目（解除安裝程式依此清除，請勿編輯）\r\n" +
                string.Join("\r\n", names.ToArray()) + "\r\n", new UTF8Encoding(false));
        }
        catch { }
    }

    public static void SaveConfiguration(string installPath, string licenseKey)
    {
        try
        {
            string configDir = Path.Combine(installPath, "data");
            Directory.CreateDirectory(configDir);
            string configFile = Path.Combine(configDir, "install_config.json");
            string safeKey = (licenseKey ?? "").Replace("\\", "").Replace("\"", "");
            string json = "{\r\n  \"install_version\": \"1.0.0\",\r\n  \"edition\": \"mit-core\",\r\n  \"license_token\": \"" + safeKey + "\"\r\n}\r\n";
            File.WriteAllText(configFile, json, Encoding.UTF8);
        }
        catch { }
    }

    public static void CreateShortcut(string shortcutPath, string installPath)
    {
        CreateShortcut(shortcutPath, installPath, Path.Combine(installPath, "Syntra.exe"), "Syntra · Windows 多代理桌面協作平台");
    }

    public static void CreateShortcut(string shortcutPath, string installPath, string targetExe, string description)
    {
        try
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType != null)
            {
                dynamic shell = Activator.CreateInstance(shellType);
                dynamic shortcut = shell.CreateShortcut(shortcutPath);
                shortcut.TargetPath = targetExe;
                shortcut.WorkingDirectory = installPath;
                shortcut.Description = description;
                string iconPath = Path.Combine(installPath, "assets", "syntra_icon.ico");
                shortcut.IconLocation = File.Exists(iconPath) ? iconPath : targetExe;
                shortcut.Save();
            }
        }
        catch { }
    }

    public static void SetAutoStart(string installPath, bool enable)
    {
        try
        {
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RUN_REG_KEY, true))
            {
                if (key == null) return;
                if (enable)
                    key.SetValue("SyntraHub", "\"" + Path.Combine(installPath, "Syntra.exe") + "\" --tray");
                else
                    key.DeleteValue("SyntraHub", false);
            }
        }
        catch { }
    }

    public static void CreateUninstallerAndRegister(string installPath)
    {
        try
        {
            // Uninstall.exe 隨程式封包一起安裝；Uninstall.bat 只是給習慣用批次檔的人（與舊版說明）的入口
            string uninstallExe = Path.Combine(installPath, "Uninstall.exe");
            string uninstallBat = Path.Combine(installPath, "Uninstall.bat");
            File.WriteAllText(uninstallBat,
                "@echo off\r\n" +
                "rem 解除安裝 Syntra Agent（實際工作由同資料夾的 Uninstall.exe 執行）\r\n" +
                "start \"\" \"%~dp0Uninstall.exe\" %*\r\n", new UTF8Encoding(false));
            if (!File.Exists(uninstallExe)) return;

            using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UNINSTALL_REG_KEY))
            {
                if (key != null)
                {
                    string iconPath = Path.Combine(installPath, "assets", "syntra_icon.ico");
                    key.SetValue("DisplayName", "Syntra Agent");
                    key.SetValue("DisplayVersion", "2.5.1");
                    key.SetValue("Publisher", "Syntra Contributors (MIT)");
                    key.SetValue("InstallLocation", installPath);
                    key.SetValue("InstallDate", DateTime.Now.ToString("yyyyMMdd"));
                    key.SetValue("DisplayIcon", File.Exists(iconPath) ? iconPath : Path.Combine(installPath, "Syntra.exe"));
                    key.SetValue("UninstallString", "\"" + uninstallExe + "\"");
                    key.SetValue("QuietUninstallString", "\"" + uninstallExe + "\" /S");
                    key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                    key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                    try
                    {
                        long bytes = 0;
                        foreach (string f in Directory.GetFiles(installPath, "*", SearchOption.AllDirectories))
                            bytes += new FileInfo(f).Length;
                        key.SetValue("EstimatedSize", (int)(bytes / 1024), RegistryValueKind.DWord);
                    }
                    catch { }
                }
            }
        }
        catch { }
    }
}

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        // 靜默安裝：Syntra_Setup.exe /S [/D=安裝路徑] [/NOREG]（給測試與企業部署用）
        // /NOREG：不寫入 Windows「應用程式」清單（自動化測試用，避免蓋掉本機真正的安裝紀錄）
        bool silent = false, noReg = false;
        string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Syntra");
        foreach (string a in args)
        {
            if (a.Equals("/S", StringComparison.OrdinalIgnoreCase)) silent = true;
            else if (a.Equals("/NOREG", StringComparison.OrdinalIgnoreCase)) noReg = true;
            else if (a.StartsWith("/D=", StringComparison.OrdinalIgnoreCase)) dir = a.Substring(3).Trim('"');
        }
        if (silent)
        {
            try
            {
                Installer.StopRunningInstancesInDir(dir);
                Directory.CreateDirectory(dir);
                Installer.ExtractPayload(dir, null);
                Installer.SaveConfiguration(dir, "");
                if (!noReg) Installer.CreateUninstallerAndRegister(dir);
                return 0;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine(ex.ToString());
                return 1;
            }
        }

        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new ModernWizardForm());
        return 0;
    }
}
