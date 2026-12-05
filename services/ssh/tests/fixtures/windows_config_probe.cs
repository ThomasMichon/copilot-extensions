using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;

class WindowsConfigProbe
{
    [DllImport("kernel32.dll")]
    static extern IntPtr GetConsoleWindow();

    static int Main(string[] args)
    {
        string marker = Environment.GetEnvironmentVariable("SSH_FIXTURE_PROBE_MARKER");
        if (Array.IndexOf(args, "--child") >= 0)
        {
            File.WriteAllText(marker + ".child", GetConsoleWindow().ToInt64().ToString());
            Thread.Sleep(60000);
            return 0;
        }
        string stage = Environment.GetEnvironmentVariable("SSH_FIXTURE_PROBE_STAGE");
        if (Array.IndexOf(args, stage) >= 0)
        {
            Process child = Process.Start(new ProcessStartInfo {
                FileName = Assembly.GetExecutingAssembly().Location,
                Arguments = "--child",
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            });
            Process self = Process.GetCurrentProcess();
            File.WriteAllLines(marker, new string[] {
                self.Id.ToString(), self.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(),
                child.Id.ToString(), child.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(),
                GetConsoleWindow().ToInt64().ToString()
            });
            Thread.Sleep(60000);
            return 0;
        }
        if (Array.IndexOf(args, "-G") >= 0)
        {
            Console.WriteLine("hostname gateway.invalid");
            Console.WriteLine("user owner");
            Console.WriteLine("port 22");
            Console.WriteLine("proxyjump none");
            Console.WriteLine("proxycommand fixture-provider --stdio");
            return 0;
        }
        if (Array.IndexOf(args, "-V") >= 0)
        {
            Console.Error.WriteLine("OpenSSH_for_Windows_fixture");
            return 0;
        }
        return 2;
    }
}
