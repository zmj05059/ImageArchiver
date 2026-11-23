// Implements the actual v1 IPlugin contract in the hash-pinned Core Temp SDK.
// Data arrives as an in-process callback; this code never opens a memory mapping.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using CoreTemp.Plugin;

[assembly: InternalsVisibleTo("CoreTempBridgeSelfTest")]

namespace ImageArchiver.CoreTempBridge
{
    public sealed class Bridge : IPlugin
    {
        internal const int MaximumPacketBytes = 65536;
        private const int MaximumConfigBytes = 4096;
        private readonly object gate = new object();
        private readonly string directory;
        private readonly ManualResetEventSlim idle = new ManualResetEventSlim(true);
        private Dictionary<string, object> pending;
        private bool scheduled;
        private bool started;
        private string session;
        private string callbackId;
        private long sequence;
        private long previousWrite;
        private string lastWriteError;
        private static readonly DateTime Epoch = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc);

        public Bridge() : this(Path.GetDirectoryName(typeof(Bridge).Assembly.Location)) { }

        // Only the synthetic harness can supply a directory. The hosted plug-in
        // always uses its own assembly directory, never cwd or a path from JSON.
        internal Bridge(string directory)
        {
            this.directory = Path.GetFullPath(directory);
        }

        public string Name { get { return "ImageArchiver Bridge"; } }
        public string Description { get { return "Core Temp v1 callbacks to bounded local JSON; VID is not measured Vcore."; } }
        public string Version { get { return "2.7.1"; } }
        public CoreTempPluginProxy CoreTempPluginProxyReference { get; set; }

        public eStartStatus Start()
        {
            try
            {
                lock (gate)
                {
                    if (started) return eStartStatus.Success;
                    string nextSession = ReadSession();
                    if (!String.Equals(session, nextSession, StringComparison.Ordinal)) sequence = 0;
                    session = nextSession;
                    callbackId = Guid.NewGuid().ToString("N");
                    started = true;
                    QueueLocked(Packet("stopped", "awaiting_first_callback", UnixMilliseconds()));
                    return eStartStatus.Success;
                }
            }
            catch (Exception)
            {
                lock (gate) { started = false; }
                return eStartStatus.Failed;
            }
        }

        public void Update(CoreTempSharedData data)
        {
            long receivedAt = UnixMilliseconds();
            lock (gate)
            {
                if (!started) return;
                try
                {
                    if (data.uiCPUCnt < 1 || data.uiCPUCnt > 128 || data.uiCoreCnt < 1 ||
                        data.uiCoreCnt > 256 || (ulong)data.uiCPUCnt * data.uiCoreCnt > 256 ||
                        data.ucFahrenheit > 1 || data.ucDeltaToTjMax > 1)
                        throw new ArgumentException("Invalid callback dimensions or flags");
                    int count = checked((int)(data.uiCPUCnt * data.uiCoreCnt));
                    int cpus = checked((int)data.uiCPUCnt);
                    if (data.fTemp == null || data.fTemp.Length < count ||
                        data.uiTjMax == null || data.uiTjMax.Length < cpus)
                        throw new ArgumentException("Truncated callback arrays");

                    object[] temperatures = new object[count];
                    uint[] limits = new uint[cpus];
                    for (int i = 0; i < count; i++) temperatures[i] = Finite(data.fTemp[i]);
                    Array.Copy(data.uiTjMax, limits, cpus);
                    Dictionary<string, object> packet = Packet("available", "callback", receivedAt);
                    packet["cores"] = data.uiCoreCnt;
                    packet["cpus"] = data.uiCPUCnt;
                    packet["version"] = 1;
                    packet["temperature"] = temperatures;
                    packet["tjmax"] = limits;
                    packet["fahrenheit"] = data.ucFahrenheit != 0;
                    packet["delta"] = data.ucDeltaToTjMax != 0;
                    packet["vid"] = Finite(data.fVID);
                    packet["speed"] = Finite(data.fCPUSpeed);
                    packet["bus_speed"] = Finite(data.fFSBSpeed);
                    // fMultipier is the spelling in the official managed v1 SDK.
                    packet["multiplier"] = Finite(data.fMultipier);
                    packet["name"] = BoundedName(data.CPUName);
                    packet["tdp_supported"] = false;
                    packet["power_supported"] = false;
                    packet["tdp"] = new object[0];
                    packet["power"] = new object[0];
                    QueueLocked(packet);
                }
                catch (Exception)
                {
                    try { QueueLocked(Packet("error", "invalid_callback", receivedAt)); }
                    catch (Exception) { started = false; }
                }
            }
        }

        public void Stop()
        {
            lock (gate)
            {
                started = false;
                if (session == null) return;
                try { QueueLocked(Packet("stopped", "plugin_stopped", UnixMilliseconds())); }
                catch (Exception) { }
            }
        }

        public eConfigureStatus Configure() { return eConfigureStatus.Unsupported; }
        public void Remove(string path) { Stop(); } // Never deletes a caller-supplied path.

        private Dictionary<string, object> Packet(string status, string reason, long stamp)
        {
            sequence = checked(sequence + 1);
            return new Dictionary<string, object> {
                { "protocol", 1 }, { "session", session }, { "callback_id", callbackId }, { "sequence", sequence },
                { "timestamp_unix_ms", stamp }, { "status", status }, { "reason", reason }
            };
        }

        private string ReadSession()
        {
            RejectReparse(directory);
            string path = Path.Combine(directory, "bridge-session.json");
            RejectReparse(path);
            byte[] bytes = new byte[MaximumConfigBytes + 1];
            int total = 0;
            using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                int read;
                while (total < bytes.Length && (read = stream.Read(bytes, total, bytes.Length - total)) > 0)
                    total += read;
            }
            if (total > MaximumConfigBytes) throw new InvalidDataException("Session config exceeds limit");
            string json = new UTF8Encoding(false, true).GetString(bytes, 0, total).TrimStart('\uFEFF');
            JavaScriptSerializer serializer = Serializer(MaximumConfigBytes);
            Dictionary<string, object> config = serializer.DeserializeObject(json) as Dictionary<string, object>;
            object value;
            if (config == null || config.Count != 1 || !config.TryGetValue("session", out value) ||
                !(value is string) || !Regex.IsMatch((string)value, "\\A[0-9a-fA-F]{32}\\z"))
                throw new InvalidDataException("Invalid session config");
            return (string)value;
        }

        private void QueueLocked(Dictionary<string, object> packet)
        {
            pending = packet; // One latest snapshot; no unbounded queue or history.
            idle.Reset();
            if (scheduled) return;
            scheduled = true;
            if (!ThreadPool.QueueUserWorkItem(Drain))
            {
                scheduled = false;
                pending = null;
                idle.Set();
                throw new InvalidOperationException("Cannot schedule snapshot writer");
            }
        }

        private void Drain(object unused)
        {
            while (true)
            {
                // Disk IO and serialization run off the Core Temp callback thread.
                // Bound normal publications to four per second, always keeping the
                // newest callback timestamp rather than refreshing old readings.
                if (previousWrite != 0)
                {
                    double elapsed = (Stopwatch.GetTimestamp() - previousWrite) * 1000.0 / Stopwatch.Frequency;
                    if (elapsed < 250) Thread.Sleep((int)Math.Ceiling(250 - elapsed));
                }
                Dictionary<string, object> packet;
                lock (gate)
                {
                    packet = pending;
                    pending = null;
                    if (packet == null)
                    {
                        scheduled = false;
                        idle.Set();
                        return;
                    }
                }
                try
                {
                    string json = Serializer(MaximumPacketBytes).Serialize(packet) + "\n";
                    byte[] bytes = new UTF8Encoding(false, true).GetBytes(json);
                    if (bytes.Length > MaximumPacketBytes) throw new InvalidDataException("Packet exceeds limit");
                    AtomicWrite(bytes);
                    lock (gate) { lastWriteError = null; }
                }
                catch (Exception error)
                {
                    // No successful write is invented. Python will age out an
                    // earlier sample; the next real callback may retry publication.
                    lock (gate) { lastWriteError = error.GetType().Name; }
                }
                previousWrite = Stopwatch.GetTimestamp();
            }
        }

        private void AtomicWrite(byte[] bytes)
        {
            RejectReparse(directory);
            string target = Path.Combine(directory, "sample.json");
            RejectReparse(target);
            string temporary = Path.Combine(directory, "sample." + Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                using (FileStream stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                {
                    stream.Write(bytes, 0, bytes.Length);
                    stream.Flush(true);
                }
                if (File.Exists(target)) File.Replace(temporary, target, null);
                else File.Move(temporary, target);
            }
            finally
            {
                if (File.Exists(temporary)) File.Delete(temporary);
            }
        }

        private static void RejectReparse(string path)
        {
            if ((File.Exists(path) || Directory.Exists(path)) &&
                (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("Reparse points are not bridge files");
        }

        private static JavaScriptSerializer Serializer(int maximum)
        {
            return new JavaScriptSerializer { MaxJsonLength = maximum, RecursionLimit = 8 };
        }
        private static object Finite(float value)
        {
            return Single.IsNaN(value) || Single.IsInfinity(value) ? null : (object)value;
        }
        private static string BoundedName(string value)
        {
            if (value == null) return "";
            int length = Math.Min(value.Length, 100);
            if (length > 0 && Char.IsHighSurrogate(value[length - 1])) length--;
            return value.Substring(0, length);
        }
        private static long UnixMilliseconds() { return (long)(DateTime.UtcNow - Epoch).TotalMilliseconds; }
        internal bool WaitForIdle(int milliseconds) { return idle.Wait(milliseconds); }
        internal string LastWriteError { get { lock (gate) { return lastWriteError; } } }
    }
}
