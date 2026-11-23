// Independent background bridge source. Original CoreTempBridge.cs and its sealed bundle remain unchanged.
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

[assembly: InternalsVisibleTo("BackgroundHostLifecycleSelfTest")]

namespace ImageArchiver.CoreTempBridge
{
    public sealed class BackgroundBridge : IPlugin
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

        private readonly Func<string, BackgroundHostLifecycle> lifecycleFactory;
        private readonly bool startWorker;
        private readonly Action<byte[]> snapshotWriter;
        private BackgroundHostLifecycle lifecycle;

        public BackgroundBridge() : this(Path.GetDirectoryName(typeof(BackgroundBridge).Assembly.Location), null, true) { }

        // Only the synthetic harness can supply a directory. The hosted plug-in
        // always uses its own assembly directory, never cwd or a path from JSON.
        internal BackgroundBridge(string directory, Func<string, BackgroundHostLifecycle> lifecycleFactory, bool startWorker)
            : this(directory, lifecycleFactory, startWorker, null) { }

        internal BackgroundBridge(string directory, Func<string, BackgroundHostLifecycle> lifecycleFactory,
                                  bool startWorker, Action<byte[]> snapshotWriter)
        {
            this.directory = Path.GetFullPath(directory);
            this.lifecycleFactory = lifecycleFactory;
            this.startWorker = startWorker;
            this.snapshotWriter = snapshotWriter;
        }

        public string Name { get { return "ImageArchiver Background Bridge"; } }
        public string Description { get { return "Core Temp v1 callbacks to bounded local JSON; VID is not measured Vcore."; } }
        public string Version { get { return "2.7.2.1"; } }
        public CoreTempPluginProxy CoreTempPluginProxyReference { get; set; }

        public eStartStatus Start()
        {
            lock (gate)
            {
                if (started) return eStartStatus.Success;
                // Stop never waits on disk IO. Refuse replacement until BOTH the
                // old lifecycle and old snapshot writer have actually finished.
                if ((lifecycle != null && !lifecycle.IsQuiescent) || !idle.IsSet)
                    return eStartStatus.Failed;
                BackgroundHostLifecycle candidate = null;
                try
                {
                    string nextSession = ReadSession();
                    if (session != null && !String.Equals(session, nextSession, StringComparison.Ordinal))
                        throw new InvalidDataException("A running background host cannot change broker session");
                    session = nextSession;
                    candidate = lifecycleFactory != null ? lifecycleFactory(session) : new BackgroundHostLifecycle(
                        session, new FileBackgroundHostStorage(directory, session),
                        new NativeBackgroundHostWindow(delegate {
                            return CoreTempPluginProxyReference == null ? IntPtr.Zero : CoreTempPluginProxyReference.ParentHandle.Handle;
                        }), UnixMilliseconds);
                    if (candidate == null) throw new InvalidOperationException("No lifecycle supplied");
                    lifecycle = candidate;
                    callbackId = Guid.NewGuid().ToString("N");
                    candidate.SetCallbackGeneration(callbackId);
                    if (startWorker) candidate.Begin();
                    started = true;
                    QueueLocked(Packet("stopped", "awaiting_first_callback", UnixMilliseconds()));
                    return eStartStatus.Success;
                }
                catch (Exception)
                {
                    // Only this invocation's object can be disposed; all field
                    // changes remain under the same gate as Start and Stop.
                    if (candidate != null) candidate.Dispose();
                    started = false;
                    return eStartStatus.Failed;
                }
            }
        }

        public void Update(CoreTempSharedData data)
        {
            long receivedAt = UnixMilliseconds();
            lock (gate)
            {
                if (!started || lifecycle == null || !lifecycle.CanPublish) return;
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
                if (lifecycle != null) lifecycle.Dispose();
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
            return FileBackgroundHostStorage.ReadSession(directory);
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
                    if (snapshotWriter == null) AtomicWrite(bytes);
                    else snapshotWriter(bytes); // Synthetic test hook only.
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
            FileBackgroundHostStorage.RejectReparseChain(directory);
            string target = Path.Combine(directory, "sample.json");
            FileBackgroundHostStorage.RejectReparseChain(target);
            string temporary = Path.Combine(directory, "sample." + Guid.NewGuid().ToString("N") + ".tmp");
            using (FileStream stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                stream.Write(bytes, 0, bytes.Length);
                stream.Flush(true);
            }
            // Retain failed publications for diagnosis; never delete old samples.
            if (File.Exists(target)) File.Replace(temporary, target, null);
            else File.Move(temporary, target);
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
