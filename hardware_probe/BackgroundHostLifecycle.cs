// Background-host protocol v1. Native window actions are injectable and are
// only permitted for the SDK-provided window owned by this very process.
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

namespace ImageArchiver.CoreTempBridge
{
    internal sealed class BrokerMutexGoneException : IOException { }
    internal sealed class HostWindowNotReadyException : IOException { }
    internal sealed class StatusPublicationBusyException : IOException
    {
        internal readonly int Win32Code;
        internal StatusPublicationBusyException(int code, IOException cause)
            : base("Status replacement is temporarily sharing-locked", cause) { Win32Code = code; }
    }
    internal sealed class RecoveryRequest
    {
        internal readonly string Id;
        internal readonly long RequestedAtMilliseconds;
        internal RecoveryRequest(string id, long requestedAtMilliseconds)
        { Id = id; RequestedAtMilliseconds = requestedAtMilliseconds; }
    }

    internal interface IBackgroundHostWindow
    {
        void HideOwnWindow();
        void CloseOwnWindow();
    }

    internal interface IBackgroundHostStorage
    {
        // A null result means contention, never permission to skip the gate.
        IDisposable EnterGate();
        void HoldHostLeaseUntilProcessExit();
        int CountLiveClients();
        void WriteStatus(Dictionary<string, object> status);
        RecoveryRequest ReadRecoveryRequest(string callbackId, long nowMilliseconds);
    }

    internal sealed class BackgroundHostLifecycle : IDisposable
    {
        private readonly object gate = new object();
        private readonly IBackgroundHostStorage storage;
        private readonly IBackgroundHostWindow window;
        private readonly Func<long> now;
        private readonly string session;
        private readonly long created;
        private readonly ManualResetEvent stop = new ManualResetEvent(false);
        private Thread worker;
        private int workersOutstanding;
        private int ticksOutstanding;
        private bool leased;
        private volatile bool disposed;
        private bool hidden;
        private bool closeRequested;
        private long sequence;
        private volatile string state;
        private string error;
        private int active;
        private int publicationFailures;
        private int errorWin32;
        internal const int MaximumPublicationFailures = 20;
        private string callbackId, lastRecoveryRequest;
        private RecoveryRequest pendingRecoveryRequest;
        private readonly HashSet<string> seenRecoveryRequests = new HashSet<string>(StringComparer.Ordinal);
        internal const int MaximumRecoveryRequests = 64;

        internal BackgroundHostLifecycle(string session, IBackgroundHostStorage storage,
                                         IBackgroundHostWindow window, Func<long> now)
        {
            if (session == null || !Regex.IsMatch(session, "\\A[0-9a-f]{32}\\z"))
                throw new ArgumentException("Invalid broker session");
            this.session = session;
            this.storage = storage;
            this.window = window;
            this.now = now;
            created = now();
        }

        internal bool CanPublish { get { return state == "ready" && !disposed; } }
        internal bool IsQuiescent { get { return disposed &&
            Interlocked.CompareExchange(ref workersOutstanding, 0, 0) == 0 &&
            Interlocked.CompareExchange(ref ticksOutstanding, 0, 0) == 0; } }
        internal string State { get { return state; } }
        internal string Error { get { return error; } }

        internal void SetCallbackGeneration(string value)
        {
            if (!Regex.IsMatch(value ?? "", "\\A[0-9a-f]{32}\\z")) throw new ArgumentException("Invalid callback generation");
            lock (gate)
            {
                if (worker != null || callbackId != null) throw new InvalidOperationException("Callback generation already bound");
                callbackId = value;
            }
        }

        internal void Begin()
        {
            lock (gate)
            {
                if (disposed) throw new ObjectDisposedException("BackgroundHostLifecycle");
                if (worker != null) return;
                worker = new Thread(Run);
                worker.IsBackground = true;
                worker.Name = "imagearchiver-host-lifetime";
                Interlocked.Increment(ref workersOutstanding);
                try { worker.Start(); }
                catch { Interlocked.Decrement(ref workersOutstanding); throw; }
            }
        }

        private void Run()
        {
            try
            {
                while (!stop.WaitOne(0))
                {
                    Tick();
                    if (state == "draining") return;
                    if (stop.WaitOne(500)) return;
                }
            }
            finally { Interlocked.Decrement(ref workersOutstanding); }
        }

        // Synthetic harness calls Tick with fake storage and a fake HWND API.
        internal void Tick()
        {
            Interlocked.Increment(ref ticksOutstanding);
            try
            {
                lock (gate)
                {
                    if (disposed || state == "draining") return;
                    if (state == "error" && !leased) return;
                    try
                    {
                        if (!leased)
                        {
                            storage.HoldHostLeaseUntilProcessExit();
                            leased = true;
                        }
                        if (disposed) return;
                        IDisposable admission;
                        try { admission = storage.EnterGate(); }
                        catch (BrokerMutexGoneException)
                        {
                            // The first GUI can exit while Windows is awaiting UAC.
                            // The absent, never-recreated gate means no join can succeed.
                            if (disposed) return;
                            if (state == "error") return;
                            window.HideOwnWindow();
                            if (disposed) return;
                            hidden = true;
                            active = 0;
                            state = "draining";
                            if (!Publish() || disposed) return;
                            window.CloseOwnWindow();
                            if (disposed) return;
                            closeRequested = true;
                            Publish();
                            return;
                        }
                        if (admission == null) return;
                        using (admission)
                        {
                            if (disposed) return;
                            if (TryExplicitRecovery() || state == "error") return;
                            window.HideOwnWindow();
                            if (disposed) return;
                            hidden = true;
                            active = storage.CountLiveClients();
                            if (disposed) return;
                            if (active < 0 || active > FileBackgroundHostStorage.MaximumActiveClients)
                                throw new IOException("Invalid live-client count");
                            if (active == 0)
                            {
                                // Commit under admission gate; Stop may not cancel
                                // in-flight IO, so Start must await quiescence.
                                state = "draining";
                                if (!Publish() || disposed) return;
                                window.CloseOwnWindow();
                                if (disposed) return;
                                closeRequested = true;
                                Publish();
                            }
                            else
                            {
                                state = "ready";
                                Publish();
                            }
                        }
                    }
                    catch (StatusPublicationBusyException failure)
                    {
                        if (disposed) return;
                        errorWin32 = failure.Win32Code;
                        // Only a typed sharing/lock conflict from atomic status
                        // replacement is recoverable. Never reinterpret a lease,
                        // window, permission or malformed-input failure as busy.
                        // A committed normal close must never be sent twice.
                        if (closeRequested) return;
                        if (++publicationFailures >= MaximumPublicationFailures)
                            Fail("status_publication_busy_timeout");
                        else
                        {
                            state = "publication_pending";
                            error = "status_publication_busy";
                        }
                    }
                    catch (HostWindowNotReadyException)
                    {
                        if (disposed) return;
                        if (state == "ready") Fail("host_window_became_visible");
                        else if (now() - created >= 10000) Fail("host_window_not_ready");
                    }
                    catch (Exception failure) { if (!disposed) { errorWin32 = Marshal.GetHRForException(failure) & 0xffff; Fail(failure.GetType().Name); } }
                }
            }
            finally { Interlocked.Decrement(ref ticksOutstanding); }
        }

        private bool Publish()
        {
            if (disposed) return false;
            bool recovering = state == "ready" || state == "draining";
            storage.WriteStatus(new Dictionary<string, object> {
                { "protocol", 1 }, { "session", session }, { "state", state },
                { "sequence", checked(++sequence) }, { "timestamp_unix_ms", now() },
                { "active_clients", active }, { "window_hidden_requested", hidden },
                { "close_requested", closeRequested }, { "error", recovering ? null : error },
                { "error_win32", recovering || errorWin32 == 0 ? null : (object)errorWin32 },
                { "recovery_supported", callbackId != null }, { "callback_id", callbackId },
                { "recovery_request_id", lastRecoveryRequest }
            });
            if (recovering) { publicationFailures = 0; error = null; errorWin32 = 0; }
            return !disposed;
        }

        private bool TryExplicitRecovery()
        {
            if (callbackId == null) return false;
            RecoveryRequest request = storage.ReadRecoveryRequest(callbackId, now());
            if (pendingRecoveryRequest == null)
            {
                if (request == null || seenRecoveryRequests.Contains(request.Id)) return false;
                if (seenRecoveryRequests.Count >= MaximumRecoveryRequests) return false;
                seenRecoveryRequests.Add(request.Id);
                lastRecoveryRequest = request.Id;
                pendingRecoveryRequest = request;
            }
            else if (!SameRecoveryRequest(request))
            {
                Fail("recovery_request_expired_or_changed");
                return true;
            }
            try
            {
                // The request cannot name another PID, HWND or runtime. This
                // same-process SDK window is revalidated by CloseOwnWindow.
                state = "draining";
                if (!Publish() || disposed) return true;
                // Publication may block or be retried. Re-read immediately
                // before the side effect and require the same original
                // timestamp, not a refreshed timestamp on a replayed ID.
                if (!SameRecoveryRequest(storage.ReadRecoveryRequest(callbackId, now())))
                {
                    Fail("recovery_request_expired_or_changed");
                    return true;
                }
                if (disposed) return true;
                window.CloseOwnWindow();
                if (disposed) return true;
                closeRequested = true;
                pendingRecoveryRequest = null;
                Publish();
                return true;
            }
            catch (StatusPublicationBusyException) { throw; }
            catch
            {
                // A failed close or other ambiguous IO is attempted once per
                // explicit request, never repeatedly by the control worker.
                pendingRecoveryRequest = null;
                throw;
            }
        }

        private bool SameRecoveryRequest(RecoveryRequest request)
        {
            // ReadRecoveryRequest validates against the clock sampled before
            // file IO. Check again after it returns, since that IO can itself
            // cross the deadline (or the wall clock can move backwards).
            long checkedAt = now();
            return request != null && request.RequestedAtMilliseconds >= 0 &&
                request.RequestedAtMilliseconds <= checkedAt &&
                checkedAt - request.RequestedAtMilliseconds <= 10000 &&
                pendingRecoveryRequest != null &&
                request.Id == pendingRecoveryRequest.Id &&
                request.RequestedAtMilliseconds == pendingRecoveryRequest.RequestedAtMilliseconds;
        }

        private void Fail(string reason)
        {
            state = "error";
            error = reason;
            pendingRecoveryRequest = null;
            try { Publish(); } catch (Exception) { }
            // An ambiguous lease/window/store failure never closes any process.
        }

        public void Dispose()
        {
            if (disposed) return;
            disposed = true;
            state = "stopped";
            stop.Set();
            // The process-lifetime host lease is deliberately not released:
            // stopping a plug-in is not evidence that Core Temp has exited.
            // A filesystem operation has no hard latency bound; never block the
            // host UI thread waiting for the lifecycle worker or dispose its event.
        }
    }

    internal interface IBackgroundWindowApi
    {
        uint CurrentProcessId { get; }
        uint WindowProcessId(IntPtr hwnd);
        bool IsVisible(IntPtr hwnd);
        bool HideAsync(IntPtr hwnd);
        bool PostClose(IntPtr hwnd);
    }

    internal sealed class Win32BackgroundWindowApi : IBackgroundWindowApi
    {
        [DllImport("kernel32.dll")] private static extern uint GetCurrentProcessId();
        [DllImport("user32.dll", SetLastError = true)]
        private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
        [DllImport("user32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool ShowWindowAsync(IntPtr hwnd, int show);
        [DllImport("user32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool IsWindowVisible(IntPtr hwnd);
        [DllImport("user32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool PostMessage(IntPtr hwnd, uint message, IntPtr wparam, IntPtr lparam);

        public uint CurrentProcessId { get { return GetCurrentProcessId(); } }
        public uint WindowProcessId(IntPtr hwnd)
        {
            uint pid;
            return GetWindowThreadProcessId(hwnd, out pid) == 0 ? 0 : pid;
        }
        public bool IsVisible(IntPtr hwnd) { return IsWindowVisible(hwnd); }
        public bool HideAsync(IntPtr hwnd) { return ShowWindowAsync(hwnd, 0); }
        public bool PostClose(IntPtr hwnd) { return PostMessage(hwnd, 0x0010, IntPtr.Zero, IntPtr.Zero); }
    }

    internal sealed class NativeBackgroundHostWindow : IBackgroundHostWindow
    {
        private readonly Func<IntPtr> sdkWindow;
        private readonly IBackgroundWindowApi api;
        private IntPtr accepted;
        internal NativeBackgroundHostWindow(Func<IntPtr> sdkWindow)
            : this(sdkWindow, new Win32BackgroundWindowApi()) { }
        internal NativeBackgroundHostWindow(Func<IntPtr> sdkWindow, IBackgroundWindowApi api)
        { this.sdkWindow = sdkWindow; this.api = api; }

        private IntPtr OwnWindow()
        {
            IntPtr hwnd = sdkWindow();
            if (hwnd == IntPtr.Zero && accepted == IntPtr.Zero) throw new HostWindowNotReadyException();
            uint pid = hwnd == IntPtr.Zero ? 0 : api.WindowProcessId(hwnd);
            if (hwnd == IntPtr.Zero || pid == 0 || pid != api.CurrentProcessId ||
                (accepted != IntPtr.Zero && accepted != hwnd))
                throw new IOException("SDK window does not belong to this host");
            accepted = hwnd;
            return hwnd;
        }

        public void HideOwnWindow()
        {
            IntPtr hwnd = OwnWindow();
            if (api.IsVisible(hwnd))
            {
                // ShowWindowAsync reports enqueue success (unlike ShowWindow's
                // prior-visibility return). Confirm hidden on a later tick.
                if (!api.HideAsync(hwnd))
                    throw new IOException("Cannot request background host window hide");
                throw new HostWindowNotReadyException();
            }
            // This controls only the SDK main window; native startup flashes,
            // separate error dialogs and notification icons require field testing.
        }

        public void CloseOwnWindow()
        {
            // CoreTemp.ini must contain CloseToSystray=0 so WM_CLOSE requests exit.
            if (!api.PostClose(OwnWindow()))
                throw new IOException("Cannot request background host normal close");
        }
    }

    internal sealed class FileBackgroundHostStorage : IBackgroundHostStorage
    {
        internal const int MaximumActiveClients = 16;
        internal const int MaximumLeaseFiles = 64;
        internal const string MutexPrefix = @"Local\ImageArchiver.SensorBroker.v1.";
        private readonly string root;
        private readonly string session;
        private Mutex admission;
        private bool ownHostLease;
        private static readonly object heldGate = new object();
        private static readonly List<FileStream> processLeases = new List<FileStream>();
        private static readonly HashSet<string> processLeasePaths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        private static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);

        static FileBackgroundHostStorage()
        {
            AppDomain.CurrentDomain.ProcessExit += delegate {
                lock (heldGate) { foreach (FileStream lease in processLeases) lease.Dispose(); }
            };
        }

        internal FileBackgroundHostStorage(string directory, string session)
        {
            if (!Regex.IsMatch(session ?? "", "\\A[0-9a-f]{32}\\z"))
                throw new ArgumentException("Invalid broker session");
            root = Path.GetFullPath(directory);
            this.session = session;
            RejectReparseChain(root);
        }

        internal static string ReadSession(string directory)
        {
            string path = Path.Combine(Path.GetFullPath(directory), "bridge-session.json");
            RejectReparseChain(path);
            byte[] bytes = new byte[4097];
            int size = 0;
            using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                int read;
                while (size < bytes.Length && (read = stream.Read(bytes, size, bytes.Length - size)) != 0)
                    size += read;
            }
            if (size > 4096) throw new InvalidDataException("Background config too large");
            JavaScriptSerializer serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 4 };
            Dictionary<string, object> config = serializer.DeserializeObject(Utf8.GetString(bytes, 0, size).TrimStart('\uFEFF')) as Dictionary<string, object>;
            object schema, id, background;
            if (config == null || config.Count != 3 || !config.TryGetValue("schema", out schema) ||
                !(schema is int) || (int)schema != 2 || !config.TryGetValue("session", out id) ||
                !(id is string) || !Regex.IsMatch((string)id, "\\A[0-9a-f]{32}\\z") ||
                !config.TryGetValue("background", out background) || !(background is bool) || !(bool)background)
                throw new InvalidDataException("Invalid background bridge config");
            return (string)id;
        }

        public IDisposable EnterGate()
        {
            if (admission == null)
            {
                try { admission = Mutex.OpenExisting(MutexPrefix + session); }
                catch (WaitHandleCannotBeOpenedException) { throw new BrokerMutexGoneException(); }
            }
            bool owned;
            try { owned = admission.WaitOne(0); }
            catch (AbandonedMutexException)
            {
                // The protected admission decision may be incomplete. Release the
                // granted ownership and fail closed; never guess which client won.
                admission.ReleaseMutex();
                throw new IOException("Abandoned broker admission gate");
            }
            return owned ? new MutexOwner(admission) : null;
        }

        private sealed class MutexOwner : IDisposable
        {
            private Mutex mutex;
            internal MutexOwner(Mutex mutex) { this.mutex = mutex; }
            public void Dispose() { Mutex value = mutex; mutex = null; if (value != null) value.ReleaseMutex(); }
        }

        public void HoldHostLeaseUntilProcessExit()
        {
            if (ownHostLease) return;
            string path = Path.Combine(root, "host.lease");
            RejectReparseChain(path);
            lock (heldGate)
            {
                // A stopped/reloaded plug-in can reuse this process's retained
                // lease. No PID lookup or cross-process ownership transfer occurs.
                if (processLeasePaths.Contains(path)) { ownHostLease = true; return; }
                FileStream lease = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite);
                try
                {
                    if (lease.Length != 1) throw new InvalidDataException("Invalid host lease size");
                    lease.Lock(0, 1);
                    processLeases.Add(lease);
                    processLeasePaths.Add(path);
                    ownHostLease = true;
                }
                catch { lease.Dispose(); throw; }
            }
        }

        public int CountLiveClients()
        {
            string clients = Path.Combine(root, "clients");
            RejectReparseChain(clients);
            int count = 0, active = 0;
            // Enumerate lazily and stop at the cap instead of allocating an
            // unbounded file list from an untrusted runtime directory.
            foreach (string path in Directory.EnumerateFileSystemEntries(clients))
            {
                if (++count > MaximumLeaseFiles) throw new InvalidDataException("Too many broker lease files");
                if (!Regex.IsMatch(Path.GetFileName(path), "\\A[0-9a-f]{32}\\.lease\\z"))
                    throw new InvalidDataException("Invalid broker lease name");
                RejectReparseChain(path);
                if ((File.GetAttributes(path) & FileAttributes.Directory) != 0)
                    throw new InvalidDataException("Client lease is a directory");
                using (FileStream lease = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite))
                {
                    if (lease.Length != 1) throw new InvalidDataException("Invalid client lease size");
                    try { lease.Lock(0, 1); }
                    catch (IOException failure)
                    {
                        // Sharing errors, access errors and transient IO failures
                        // do not prove either a live or an exited client.
                        if ((Marshal.GetHRForException(failure) & 0xffff) != 33) throw;
                        if (++active > MaximumActiveClients) throw new InvalidDataException("Too many live broker clients");
                        continue;
                    }
                    lease.Unlock(0, 1);
                }
            }
            return active;
        }

        public void WriteStatus(Dictionary<string, object> status)
        {
            RejectReparseChain(root);
            string target = Path.Combine(root, "status.json");
            RejectReparseChain(target);
            JavaScriptSerializer serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 4 };
            byte[] content = Utf8.GetBytes(serializer.Serialize(status) + "\n");
            if (content.Length > 4096) throw new InvalidDataException("Broker status too large");
            string temporary = Path.Combine(root, "status." + Guid.NewGuid().ToString("N") + ".tmp");
            using (FileStream stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                stream.Write(content, 0, content.Length);
                stream.Flush(true);
            }
            // Failed publication is left as evidence; never delete existing state.
            ReplaceStatus(temporary, target);
        }

        public RecoveryRequest ReadRecoveryRequest(string callbackId, long nowMilliseconds)
        {
            string path = Path.Combine(root, "recovery-request.json");
            try
            {
                RejectReparseChain(path);
                if (!File.Exists(path)) return null;
                byte[] bytes = new byte[4097]; int length = 0;
                using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.Read,
                                                          FileShare.ReadWrite | FileShare.Delete))
                {
                    int read;
                    while (length < bytes.Length && (read = stream.Read(bytes, length, bytes.Length - length)) != 0)
                        length += read;
                }
                if (length > 4096) return null;
                JavaScriptSerializer serializer = new JavaScriptSerializer { MaxJsonLength = 4096, RecursionLimit = 4 };
                string text = Utf8.GetString(bytes, 0, length).TrimStart('\uFEFF');
                // This protocol contains only ASCII field names, fixed action,
                // hexadecimal identifiers and an integer. Reject escaped or
                // duplicated property names before the framework dictionary
                // parser can silently choose one of two conflicting values.
                if (text.IndexOf('\\') >= 0 || Regex.Matches(text, "\"[^\"]*\"\\s*:").Count != 6) return null;
                Dictionary<string, object> value = serializer.DeserializeObject(text) as Dictionary<string, object>;
                object protocol, boundSession, request, stamp, action, callback;
                if (value == null || value.Count != 6 ||
                    !value.TryGetValue("protocol", out protocol) || !(protocol is int) || (int)protocol != 1 ||
                    !value.TryGetValue("session", out boundSession) || !(boundSession is string) || (string)boundSession != session ||
                    !value.TryGetValue("request_id", out request) || !(request is string) || !Regex.IsMatch((string)request, "\\A[0-9a-f]{32}\\z") ||
                    !value.TryGetValue("action", out action) || !(action is string) || (string)action != "close_for_recovery" ||
                    !value.TryGetValue("expected_callback_id", out callback) || !(callback is string) || (string)callback != callbackId ||
                    !Regex.IsMatch(callbackId ?? "", "\\A[0-9a-f]{32}\\z") ||
                    !value.TryGetValue("requested_at_unix_ms", out stamp) || (!(stamp is int) && !(stamp is long))) return null;
                long timestamp = Convert.ToInt64(stamp);
                if (timestamp < 0 || timestamp > nowMilliseconds || nowMilliseconds - timestamp > 10000) return null;
                return new RecoveryRequest((string)request, timestamp);
            }
            // An invalid or partially-written request must not stop a healthy
            // sampler or grant permission to close. Preserve it for diagnosis.
            catch (IOException) { return null; }
            catch (UnauthorizedAccessException) { return null; }
            catch (ArgumentException) { return null; }
            catch (InvalidOperationException) { return null; }
            catch (OverflowException) { return null; }
        }

        internal static void ReplaceStatus(string temporary, string target)
        {
            // The retry consumes the same complete fsynced temporary file. A
            // failed replacement stays on disk for diagnosis; no old evidence
            // is deleted. Other IO failures retain their original fail-closed
            // behavior. There is no retry loop on the Core Temp callback thread.
            for (int attempt = 0; ; attempt++)
            {
                try
                {
                    if (File.Exists(target)) File.Replace(temporary, target, null);
                    else File.Move(temporary, target);
                    return;
                }
                catch (IOException failure)
                {
                    int code = Marshal.GetHRForException(failure) & 0xffff;
                    if (code != 32 && code != 33) throw;
                    if (attempt == 2) throw new StatusPublicationBusyException(code, failure);
                    Thread.Sleep(20);
                }
            }
        }

        internal static void RejectReparseChain(string path)
        {
            string current = Path.GetFullPath(path);
            while (!String.IsNullOrEmpty(current))
            {
                if ((File.Exists(current) || Directory.Exists(current)) &&
                    (File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("Reparse points are not broker paths");
                string parent = Path.GetDirectoryName(current);
                if (String.Equals(parent, current, StringComparison.OrdinalIgnoreCase)) break;
                current = parent;
            }
        }
    }
}
