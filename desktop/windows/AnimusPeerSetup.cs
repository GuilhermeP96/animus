using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;

internal static class AnimusPeerSetup
{
    private static void CopyResource(string resource, string destination)
    {
        using (var input = Assembly.GetExecutingAssembly().GetManifestResourceStream(resource))
        using (var output = new FileStream(destination, FileMode.CreateNew))
        {
            if (input == null) throw new InvalidOperationException("Missing setup resource: " + resource);
            input.CopyTo(output);
        }
    }

    private static void ExtractRuntime(string root)
    {
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("python.zip"))
        using (var archive = new ZipArchive(stream, ZipArchiveMode.Read))
        {
            var prefix = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            foreach (var entry in archive.Entries)
            {
                var destination = Path.GetFullPath(Path.Combine(prefix, entry.FullName));
                if (!destination.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("Invalid runtime archive path.");
                if (string.IsNullOrEmpty(entry.Name))
                    Directory.CreateDirectory(destination);
                else
                {
                    Directory.CreateDirectory(Path.GetDirectoryName(destination));
                    using (var input = entry.Open())
                    using (var output = new FileStream(destination, FileMode.CreateNew))
                        input.CopyTo(output);
                }
            }
        }
    }

    private static string Quote(string value)
    {
        return "\"" + value + "\"";
    }

    private static int Main(string[] args)
    {
        bool smoke = Array.IndexOf(args, "--self-test") >= 0;
        bool pause = !smoke && Array.IndexOf(args, "--no-pause") < 0 && !Console.IsInputRedirected;
        string stage = Path.Combine(Path.GetTempPath(), "Animus Setup " + Guid.NewGuid().ToString("N"));
        int result = 1;
        try
        {
            Console.WriteLine("Animus Peer Setup");
            Directory.CreateDirectory(stage);
            string runtime = Path.Combine(stage, "python");
            ExtractRuntime(runtime);
            string bootstrap = Path.Combine(stage, "bootstrap.py");
            string bundle = Path.Combine(stage, "bundle.zip");
            string installer = Path.Combine(stage, "install-peer.ps1");
            CopyResource("bootstrap.py", bootstrap);
            CopyResource("bundle.zip", bundle);
            CopyResource("install-peer.ps1", installer);
            string arguments = "-I " + Quote(bootstrap) + " --embedded-bundle " + Quote(bundle) +
                " --native-script " + Quote(installer);
            string kit = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "peer.env");
            if (smoke) arguments += " --self-test";
            else if (File.Exists(kit)) arguments += " " + Quote(kit);

            var start = new ProcessStartInfo(Path.Combine(runtime, "python.exe"), arguments)
            {
                WorkingDirectory = stage,
                UseShellExecute = false
            };
            using (var process = Process.Start(start))
            {
                process.WaitForExit();
                result = process.ExitCode;
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("Animus setup stopped: " + error.Message);
        }
        finally
        {
            if (Directory.Exists(stage))
            {
                try { Directory.Delete(stage, true); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
        }
        if (pause)
        {
            Console.WriteLine(result == 0 ? "Setup finished. Press Enter to close." : "Setup failed. Press Enter to close.");
            Console.ReadLine();
        }
        return result;
    }
}
