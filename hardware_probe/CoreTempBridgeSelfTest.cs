// Synthetic tests only: does not load PluginNetInterface or start Core Temp.
using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using CoreTemp.Plugin;
using ImageArchiver.CoreTempBridge;

internal static class CoreTempBridgeSelfTest
{
    private static int assertions;
    private static int cases;
    private const string Session = "1234567890abcdef1234567890abcdef";
    private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    private static void Check(bool value, string message)
    {
        assertions++;
        if (!value) throw new Exception(message);
    }
    private static void Idle(Bridge bridge) { Check(bridge.WaitForIdle(5000), "Writer did not finish"); }
    private static Dictionary<string, object> Read(string folder)
    {
        string path = Path.Combine(folder, "sample.json");
        using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
        using (StreamReader reader = new StreamReader(stream, new UTF8Encoding(false, true)))
            return (Dictionary<string, object>)Json.DeserializeObject(reader.ReadToEnd());
    }
    private static long Number(Dictionary<string, object> value, string name) { return Convert.ToInt64(value[name]); }
    private static string Folder(string root, string name, string config)
    {
        string directory = Path.Combine(root, name);
        Directory.CreateDirectory(directory);
        if (config != null) File.WriteAllText(Path.Combine(directory, "bridge-session.json"), config, new UTF8Encoding(false));
        return directory;
    }
    private static string Config(string session) { return "{\"session\":\"" + session + "\"}"; }
    private static CoreTempSharedData Data()
    {
        CoreTempSharedData data = new CoreTempSharedData();
        data.uiCoreCnt = 2;
        data.uiCPUCnt = 1;
        data.fTemp = new float[] { 45.5f, 51.25f };
        data.uiTjMax = new uint[] { 100 };
        data.fVID = 1.2345f;
        data.fCPUSpeed = 3900;
        data.fFSBSpeed = 100;
        data.fMultipier = 39;
        data.CPUName = "Synthetic CPU\n\"测试\"\\";
        return data;
    }
    private static void Run(string root)
    {
        string folder = Folder(root, "lifecycle", Config(Session));
        Bridge bridge = new Bridge(folder);
        IPlugin plugin = bridge;
        Check(plugin.Start() == eStartStatus.Success, "Start failed");
        Idle(bridge);
        Check((string)Read(folder)["status"] == "stopped", "Start invented a sensor sample");
        Check(plugin.Configure() == eConfigureStatus.Unsupported, "Unexpected configuration UI");
        cases++;

        CoreTempSharedData data = Data();
        plugin.Update(data);
        data.fTemp[0] = 999; // SDK buffers must be copied before callback return.
        Idle(bridge);
        Dictionary<string, object> packet = Read(folder);
        Check((string)packet["status"] == "available", "Valid callback unavailable");
        Check((string)packet["session"] == Session && Number(packet, "protocol") == 1, "Wrong identity");
        Check(Number(packet, "version") == 1 && !(bool)packet["power_supported"] && !(bool)packet["tdp_supported"], "Invented v2 support");
        Check(((object[])packet["power"]).Length == 0 && ((object[])packet["tdp"]).Length == 0, "Invented power");
        Check(Convert.ToDouble(((object[])packet["temperature"])[0]) == 45.5, "Callback array not copied");
        Check((string)packet["name"] == data.CPUName, "Name JSON escaping failed");
        Check(Number(packet, "timestamp_unix_ms") > 1700000000000L, "Invalid callback time");
        long prior = Number(packet, "sequence");
        string generation = (string)packet["callback_id"];
        Check(System.Text.RegularExpressions.Regex.IsMatch(generation, "\\A[0-9a-f]{32}\\z"), "Invalid callback generation");
        File.Copy(Path.Combine(folder, "sample.json"), Path.Combine(root, "valid-callback.json"));
        cases++;

        plugin.Stop(); Idle(bridge);
        packet = Read(folder);
        Check((string)packet["status"] == "stopped" && Number(packet, "sequence") > prior, "Stop did not invalidate sample");
        prior = Number(packet, "sequence");
        plugin.Update(Data()); Idle(bridge);
        Check(Number(Read(folder), "sequence") == prior, "Update accepted after Stop");
        Check(plugin.Start() == eStartStatus.Success, "Cannot restart stopped plugin");
        plugin.Update(Data()); Idle(bridge);
        Check(Number(Read(folder), "sequence") > prior, "Sequence reset within session");
        Check((string)Read(folder)["callback_id"] != generation, "Restart reused callback generation");
        // The host may unload and construct a new object in the same app session.
        Bridge replacement = new Bridge(Folder(root, "replacement", Config(Session)));
        Check(replacement.Start() == eStartStatus.Success, "Replacement start failed");
        replacement.Update(Data()); Idle(replacement);
        Check((string)Read(Path.Combine(root, "replacement"))["callback_id"] != generation, "Replacement reused generation");
        replacement.Stop(); Idle(replacement);
        cases++;

        data = Data(); data.uiCoreCnt = 257;
        plugin.Update(data); Idle(bridge);
        Check((string)Read(folder)["status"] == "error", "Oversized dimensions accepted"); cases++;
        data = Data(); data.fTemp = new float[1];
        plugin.Update(data); Idle(bridge);
        Check((string)Read(folder)["status"] == "error", "Short array accepted"); cases++;
        data = Data(); data.ucFahrenheit = 2;
        plugin.Update(data); Idle(bridge);
        Check((string)Read(folder)["status"] == "error", "Invalid flag accepted"); cases++;

        data = Data(); data.fTemp[0] = Single.NaN; data.fVID = Single.PositiveInfinity; data.fCPUSpeed = Single.NegativeInfinity;
        plugin.Update(data); Idle(bridge); packet = Read(folder);
        Check(((object[])packet["temperature"])[0] == null && packet["vid"] == null && packet["speed"] == null, "Nonfinite value leaked into JSON"); cases++;

        data = Data(); data.uiCPUCnt = 128; data.uiCoreCnt = 2;
        data.fTemp = new float[256]; data.uiTjMax = new uint[128]; data.CPUName = new string('中', 500);
        plugin.Update(data); Idle(bridge); packet = Read(folder);
        Check(((object[])packet["temperature"]).Length == 256 && ((object[])packet["tjmax"]).Length == 128, "Maximum topology failed");
        Check(((string)packet["name"]).Length == 100, "Name not bounded");
        Check(new FileInfo(Path.Combine(folder, "sample.json")).Length <= Bridge.MaximumPacketBytes, "Packet exceeds limit"); cases++;

        string[] badConfigs = { null, "{}", "{\"session\":123}", Config("../bad"), Config(Session) + "trailing", new string(' ', 4097) };
        for (int i = 0; i < badConfigs.Length; i++)
        {
            string bad = Folder(root, "bad-config-" + i, badConfigs[i]);
            Bridge rejected = new Bridge(bad);
            Check(rejected.Start() == eStartStatus.Failed, "Bad config accepted " + i);
            Check(!File.Exists(Path.Combine(bad, "sample.json")), "Rejected config created sample");
            cases++;
        }

        string io = Folder(root, "io-failure", Config(Session));
        Directory.CreateDirectory(Path.Combine(io, "sample.json"));
        Bridge failing = new Bridge(io);
        Check(failing.Start() == eStartStatus.Success, "Valid session refused before writer test");
        failing.Update(Data()); Idle(failing);
        Check(failing.LastWriteError != null, "Write failure not recorded");
        Directory.Delete(Path.Combine(io, "sample.json")); // Empty test directory only.
        failing.Update(Data()); Idle(failing);
        Check((string)Read(io)["status"] == "available" && failing.LastWriteError == null, "No recovery on new callback");
        failing.Stop(); Idle(failing); cases++;

        int parseErrors = 0;
        bool reading = true;
        Thread reader = new Thread(delegate() {
            while (Volatile.Read(ref reading))
            {
                try { Read(folder); }
                catch (IOException) { }
                catch (Exception) { Interlocked.Increment(ref parseErrors); }
                Thread.Sleep(1);
            }
        });
        reader.Start();
        for (int i = 0; i < 300; i++) { data = Data(); data.fCPUSpeed = 1000 + i; plugin.Update(data); }
        Idle(bridge);
        Volatile.Write(ref reading, false); reader.Join();
        Check(parseErrors == 0, "Reader observed partial JSON");
        Check(Convert.ToDouble(Read(folder)["speed"]) == 1299, "Newest callback dropped");
        Check(Directory.GetFiles(folder, "sample.*.tmp").Length == 0, "Temporary output leaked");
        plugin.Remove("Z:\\must-not-be-touched"); Idle(bridge);
        Check((string)Read(folder)["status"] == "stopped", "Remove did not stop"); cases++;
    }

    public static int Main(string[] args)
    {
        try
        {
            if (args.Length != 1) throw new ArgumentException("Supply a fresh fixture directory");
            string root = Path.GetFullPath(args[0]);
            if (Directory.Exists(root) || File.Exists(root)) throw new IOException("Fixture directory already exists");
            Directory.CreateDirectory(root);
            Run(root);
            Console.WriteLine(Json.Serialize(new Dictionary<string, object> {
                { "ok", true }, { "cases", cases }, { "assertions", assertions },
                { "scope", "synthetic managed v1 callbacks only" }, { "clr", Environment.Version.ToString() },
                { "native_host_started", false }, { "shared_memory_used", false }
            }));
            return 0;
        }
        catch (Exception error) { Console.Error.WriteLine(error); return 1; }
    }
}
