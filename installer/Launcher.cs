using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class Launcher
{
    [STAThread]
    private static void Main()
    {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string script = Path.Combine(dir, "run.py");

        string pythonw = Path.Combine(dir, @".venv\Scripts\pythonw.exe");
        if (!File.Exists(pythonw))
        {
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string[] candidates =
            {
                Path.Combine(local, @"Programs\Python\Python313\pythonw.exe"),
                Path.Combine(local, @"Programs\Python\Python312\pythonw.exe"),
                Path.Combine(local, @"Programs\Python\Python311\pythonw.exe"),
            };
            foreach (string c in candidates)
            {
                if (File.Exists(c)) { pythonw = c; break; }
            }
        }

        if (!File.Exists(pythonw))
        {
            MessageBox.Show(
                "没有找到 Python（pythonw.exe）。\n请重新运行安装程序并勾选“创建 Python 环境”，或自行安装 Python 3.11+。",
                "浮译 · 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }
        if (!File.Exists(script))
        {
            MessageBox.Show("安装目录里缺少 run.py，请重新安装。", "浮译 · 启动失败",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }

        try
        {
            var psi = new ProcessStartInfo(pythonw, "\"" + script + "\"");
            psi.WorkingDirectory = dir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            Process.Start(psi);
        }
        catch (Exception ex)
        {
            MessageBox.Show("启动失败：" + ex.Message, "浮译 · 启动失败",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}
