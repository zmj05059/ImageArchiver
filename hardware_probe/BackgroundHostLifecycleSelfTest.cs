// Synthetic only: fake HWND operations, independent empty files, no native host.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using CoreTemp.Plugin;
using ImageArchiver.CoreTempBridge;

internal static class BackgroundHostLifecycleSelfTest
{
    private const string Session = "1234567890abcdef1234567890abcdef";
    private static int assertions, cases;
    private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    private static void Check(bool ok, string why) { assertions++; if (!ok) throw new Exception(why); }
    private static void Throws<T>(Action action) where T : Exception
    { bool caught = false; try { action(); } catch (T) { caught = true; } Check(caught, "Expected " + typeof(T).Name); }
    private static void Case(Action action) { action(); cases++; }
    private static string Fresh(string root, string name)
    { string path = Path.Combine(root, name); if (Directory.Exists(path)) throw new IOException("Test path exists"); Directory.CreateDirectory(path); return path; }
    private static string Config(string id) { return "{\"schema\":2,\"session\":\"" + id + "\",\"background\":true}"; }
    private sealed class Scope : IDisposable
    { private readonly Action action; internal Scope(Action action) { this.action = action; } public void Dispose() { action(); } }
    private sealed class Store : IBackgroundHostStorage
    {
        internal int Live = 1, Holds, Writes, BusyWrites;
        internal bool Busy, Gone, Gate, HoldFail, CountFail, WriteFail;
        internal Action OnEnter, OnCount, OnWrite, OnRecoveryRead;
        internal Dictionary<string, object> Last;
        internal string RecoveryRequest;
        internal long RecoveryAt = 1000;
        public IDisposable EnterGate()
        {
            if (OnEnter != null) OnEnter();
            if (Gone) throw new BrokerMutexGoneException();
            if (Busy) return null;
            Check(!Gate, "Double gate"); Gate = true; return new Scope(delegate { Gate = false; });
        }
        public void HoldHostLeaseUntilProcessExit() { Holds++; if (HoldFail) throw new IOException(); }
        public int CountLiveClients() { Check(Gate, "Count outside admission mutex"); if (OnCount != null) OnCount(); if (CountFail) throw new IOException(); return Live; }
        public void WriteStatus(Dictionary<string, object> status)
        {
            Writes++;
            if (OnWrite != null) OnWrite();
            if (BusyWrites > 0) { BusyWrites--; throw new StatusPublicationBusyException(32, new IOException()); }
            if (WriteFail) throw new IOException();
            Last = new Dictionary<string, object>(status);
            if ((string)status["state"] == "ready" || (string)status["state"] == "draining")
                Check(Gate || Gone, "Admission publication outside mutex");
        }
        public RecoveryRequest ReadRecoveryRequest(string callbackId, long nowMilliseconds)
        {
            Check(Gate, "Recovery request read outside admission gate");
            if (OnRecoveryRead != null) OnRecoveryRead();
            if (RecoveryRequest == null || RecoveryAt < 0 || RecoveryAt > nowMilliseconds || nowMilliseconds - RecoveryAt > 10000) return null;
            return new RecoveryRequest(RecoveryRequest, RecoveryAt);
        }
    }
    private sealed class Window : IBackgroundHostWindow
    {
        internal int Hides, Closes;
        internal bool Wait, HideFail, CloseFail;
        internal Action OnClose;
        public void HideOwnWindow() { Hides++; if (Wait) throw new HostWindowNotReadyException(); if (HideFail) throw new IOException(); }
        public void CloseOwnWindow() { Closes++; if (OnClose != null) OnClose(); if (CloseFail) throw new IOException(); }
    }
    private sealed class Api : IBackgroundWindowApi
    {
        internal uint Owner = 100;
        internal bool Visible, HideResult = true, CloseResult = true;
        internal int Hides, Closes;
        public uint CurrentProcessId { get { return 100; } }
        public uint WindowProcessId(IntPtr hwnd) { return Owner; }
        public bool IsVisible(IntPtr hwnd) { return Visible; }
        public bool HideAsync(IntPtr hwnd) { Hides++; return HideResult; }
        public bool PostClose(IntPtr hwnd) { Closes++; return CloseResult; }
    }
    private static BackgroundHostLifecycle Life(Store store, Window window)
    { return new BackgroundHostLifecycle(Session, store, window, delegate { return 1000; }); }
    private static void Run(string root)
    {
        RecoveryAndPublicationTests(root);
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w);
            Check(!l.CanPublish, "Premature readings"); l.Tick();
            Check(l.CanPublish && l.State == "ready" && w.Closes == 0, "First live client failed");
            Check((int)s.Last["protocol"] == 1 && (string)s.Last["session"] == Session, "Wrong status identity");
            Check((bool)s.Last["window_hidden_requested"] && !(bool)s.Last["close_requested"], "Wrong window status");
            long first = (long)s.Last["sequence"]; s.Live = 2; l.Tick(); s.Live = 1; l.Tick();
            Check((int)s.Last["active_clients"] == 1 && (long)s.Last["sequence"] > first, "Two-client independence");
            Check(s.Holds == 1 && w.Closes == 0, "Lease reopened or one client closed host"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Live = 0 }; Window w = new Window();
            w.OnClose = delegate { Check(s.Gate && (string)s.Last["state"] == "draining", "Close did not commit drain under mutex"); };
            BackgroundHostLifecycle l = Life(s, w); l.Tick(); s.Live = 1; l.Tick();
            Check(l.State == "draining" && !l.CanPublish && w.Closes == 1 && (bool)s.Last["close_requested"], "Drain reopened or double close"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Gone = true }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "draining" && w.Closes == 1 && !l.CanPublish, "Late UAC host orphaned"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Busy = true }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(s.Writes == 0 && w.Hides == 0 && w.Closes == 0, "Busy gate bypassed"); s.Busy = false; l.Tick(); Check(l.CanPublish, "Busy gate cannot recover"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { HoldFail = true }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "error" && w.Hides == 0 && w.Closes == 0, "Host lease failure touched window"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { CountFail = true }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "error" && w.Closes == 0 && !s.Gate, "Ambiguous client IO treated as exit"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Live = 0, WriteFail = true }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "error" && w.Closes == 0, "Uncommitted drain closed host"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window { HideFail = true }; BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "error" && !l.CanPublish && w.Closes == 0, "Hide failure reported ready"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Live = 0 }; Window w = new Window { CloseFail = true }; BackgroundHostLifecycle l = Life(s, w); l.Tick();
            Check(l.State == "error" && !(bool)s.Last["close_requested"], "Failed close claimed success"); l.Tick(); Check(w.Closes == 1, "Close failure retried"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window { Wait = true }; long now = 1000;
            BackgroundHostLifecycle l = new BackgroundHostLifecycle(Session, s, w, delegate { return now; }); l.Tick();
            Check(s.Writes == 0 && !l.CanPublish, "Unready window published"); now = 10999; l.Tick(); Check(l.State == null, "Early window timeout");
            now = 11000; l.Tick(); Check(l.State == "error" && l.Error == "host_window_not_ready", "Window timeout missing"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick(); w.Wait = true; l.Tick();
            Check(!l.CanPublish && l.Error == "host_window_became_visible", "Visible-again host kept publishing"); l.Dispose();
        });
        Case(delegate {
            foreach (int n in new int[] { -1, 17 }) { Store s = new Store { Live = n }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick(); Check(l.State == "error" && w.Closes == 0, "Unbounded client count accepted"); l.Dispose(); }
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.Tick(); int writes = s.Writes;
            l.Dispose(); l.Tick(); Check(!l.CanPublish && l.State == "stopped" && s.Writes == writes && w.Closes == 0, "Plugin Stop treated as host exit");
            Check(s.Holds == 1, "Plugin Stop changed lifetime lease"); Throws<ObjectDisposedException>(delegate { l.Begin(); });
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); ManualResetEvent entered = new ManualResetEvent(false), release = new ManualResetEvent(false);
            s.OnEnter = delegate { entered.Set(); if (!release.WaitOne(5000)) throw new TimeoutException(); };
            BackgroundHostLifecycle l = Life(s, w); Thread blocked = new Thread(l.Tick); blocked.Start(); Check(entered.WaitOne(2000), "Synthetic worker did not enter IO");
            l.Dispose(); Check(!l.CanPublish && !l.IsQuiescent, "Dispose blocked or falsely declared quiescence"); release.Set(); Check(blocked.Join(3000), "Synthetic worker stuck");
            Check(s.Last == null && w.Hides == 0 && w.Closes == 0 && l.IsQuiescent, "Disposed worker continued after blocked gate");
        });
        Case(delegate {
            Api a = new Api { Owner = 999, Visible = true }; NativeBackgroundHostWindow w = new NativeBackgroundHostWindow(delegate { return new IntPtr(123); }, a);
            Throws<IOException>(w.HideOwnWindow); Throws<IOException>(w.CloseOwnWindow); Check(a.Hides == 0 && a.Closes == 0, "Foreign HWND controlled");
        });
        Case(delegate {
            Api a = new Api(); IntPtr hwnd = IntPtr.Zero; NativeBackgroundHostWindow w = new NativeBackgroundHostWindow(delegate { return hwnd; }, a);
            Throws<HostWindowNotReadyException>(w.HideOwnWindow); hwnd = new IntPtr(123); w.HideOwnWindow(); hwnd = new IntPtr(124);
            Throws<IOException>(w.CloseOwnWindow); Check(a.Closes == 0, "Changed HWND closed");
        });
        Case(delegate {
            Api a = new Api { Visible = true }; NativeBackgroundHostWindow w = new NativeBackgroundHostWindow(delegate { return new IntPtr(123); }, a);
            Throws<HostWindowNotReadyException>(w.HideOwnWindow); Check(a.Hides == 1, "No asynchronous hide requested"); a.Visible = false; w.HideOwnWindow(); w.CloseOwnWindow();
            Check(a.Hides == 1 && a.Closes == 1, "Invisible state not confirmed");
        });
        Case(delegate {
            Api a = new Api { Visible = true, HideResult = false }; NativeBackgroundHostWindow w = new NativeBackgroundHostWindow(delegate { return new IntPtr(123); }, a);
            Throws<IOException>(w.HideOwnWindow); a.CloseResult = false; Throws<IOException>(w.CloseOwnWindow);
        });
        Case(delegate {
            string folder = Fresh(root, "valid-config"); File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(Session));
            Check(FileBackgroundHostStorage.ReadSession(folder) == Session, "Valid schema 2 rejected");
            string[] bad = { "{}", "{\"session\":\"" + Session + "\"}", Config(Session).Replace("true", "false"), Config(Session).Replace("schema\":2", "schema\":1"),
                Config(Session).Replace("}", ",\"path\":\"elsewhere\"}"), Config("../elsewhere"), Config(Session) + "x", new string(' ', 4097) };
            for (int i = 0; i < bad.Length; i++) { string badFolder = Fresh(root, "bad-config-" + i); File.WriteAllText(Path.Combine(badFolder, "bridge-session.json"), bad[i]); bool failed = false; try { FileBackgroundHostStorage.ReadSession(badFolder); } catch (Exception) { failed = true; } Check(failed, "Invalid config accepted " + i); }
        });
        Case(delegate {
            string folder = Fresh(root, "file-storage"); string clients = Path.Combine(folder, "clients"); Directory.CreateDirectory(clients);
            FileBackgroundHostStorage store = new FileBackgroundHostStorage(folder, Session); Check(store.CountLiveClients() == 0, "Empty client list not empty");
            string file = Path.Combine(clients, new string('a', 32) + ".lease"); File.WriteAllBytes(file, new byte[] { 0 }); Check(store.CountLiveClients() == 0, "Stale file treated as alive");
            using (FileStream held = new FileStream(file, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite)) { held.Lock(0, 1); Check(store.CountLiveClients() == 1, "Lock violation 33 not recognized"); held.Unlock(0, 1); }
            Check(store.CountLiveClients() == 0, "Released lease remained alive");
            File.WriteAllBytes(Path.Combine(clients, "unexpected"), new byte[] { 0 }); Throws<InvalidDataException>(delegate { store.CountLiveClients(); });
        });
        Case(delegate {
            string folder = Fresh(root, "wrong-size"); string clients = Path.Combine(folder, "clients"); Directory.CreateDirectory(clients);
            File.WriteAllBytes(Path.Combine(clients, new string('a', 32) + ".lease"), new byte[] { 0, 1 });
            Throws<InvalidDataException>(delegate { new FileBackgroundHostStorage(folder, Session).CountLiveClients(); });
        });
        Case(delegate {
            string folder = Fresh(root, "too-many"); string clients = Path.Combine(folder, "clients"); Directory.CreateDirectory(clients);
            for (int i = 0; i < 65; i++) File.WriteAllBytes(Path.Combine(clients, i.ToString("x32") + ".lease"), new byte[] { 0 });
            Throws<InvalidDataException>(delegate { new FileBackgroundHostStorage(folder, Session).CountLiveClients(); });
        });
        Case(delegate {
            string folder = Fresh(root, "atomic-status"); FileBackgroundHostStorage store = new FileBackgroundHostStorage(folder, Session);
            store.WriteStatus(new Dictionary<string, object> { { "sequence", 1 } }); store.WriteStatus(new Dictionary<string, object> { { "sequence", 2 } });
            Check(Convert.ToInt32(((Dictionary<string, object>)Json.DeserializeObject(File.ReadAllText(Path.Combine(folder, "status.json"))))["sequence"]) == 2, "Status replacement failed");
            Throws<InvalidOperationException>(delegate { store.WriteStatus(new Dictionary<string, object> { { "error", new string('x', 5000) } }); });
        });
        Case(delegate {
            string folder = Fresh(root, "bridge"); File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(Session));
            Store store = new Store(); Window window = new Window(); BackgroundHostLifecycle lifecycle = null;
            BackgroundBridge bridge = new BackgroundBridge(folder, delegate(string id) { lifecycle = Life(store, window); return lifecycle; }, false);
            Check(bridge.Start() == eStartStatus.Success, "Bridge Start failed"); Check(bridge.WaitForIdle(5000), "Start writer timeout"); bridge.Update(Data()); Check(bridge.WaitForIdle(5000), "Early writer timeout");
            Check((string)ReadSample(folder)["status"] == "stopped", "Bridge published before hidden ready"); lifecycle.Tick();
            CoreTempSharedData data = Data(); bridge.Update(data); data.fTemp[0] = 999; Check(bridge.WaitForIdle(5000), "Valid writer timeout"); Dictionary<string, object> packet = ReadSample(folder);
            Check((string)packet["status"] == "available" && Convert.ToDouble(((object[])packet["temperature"])[0]) == 45.5, "Background callback not copied");
            string generation = (string)packet["callback_id"]; long sequence = Convert.ToInt64(packet["sequence"]);
            store.CountFail = true; lifecycle.Tick(); bridge.Update(Data()); Check(bridge.WaitForIdle(5000), "Failure writer timeout");
            Check(Convert.ToInt64(ReadSample(folder)["sequence"]) == sequence, "Bridge published after lifecycle failure");
            bridge.Stop(); Check(bridge.WaitForIdle(5000), "Stop writer timeout"); Check((string)ReadSample(folder)["status"] == "stopped", "Stop left sample available");
            store.CountFail = false; Check(bridge.Start() == eStartStatus.Success, "Bridge restart failed"); lifecycle.Tick(); bridge.Update(Data()); Check(bridge.WaitForIdle(5000), "Restart writer timeout");
            Check((string)ReadSample(folder)["callback_id"] != generation && Convert.ToInt64(ReadSample(folder)["sequence"]) > sequence, "Callback generation or sequence reused");
            bridge.Stop(); Check(bridge.WaitForIdle(5000), "Final writer timeout");
            File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(new string('f', 32))); Check(bridge.Start() == eStartStatus.Failed, "Running host adopted another session");
        });
        for (int phase = 0; phase < 3; phase++)
        {
            int blockedPhase = phase;
            Case(delegate { RestartDuringBlockedLifecycle(root, blockedPhase, 1); });
            Case(delegate { RestartDuringBlockedLifecycle(root, blockedPhase, 0); });
        }
        Case(delegate {
            string folder = Fresh(root, "blocked-snapshot"); File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(Session));
            ManualResetEvent entered = new ManualResetEvent(false), release = new ManualResetEvent(false);
            BackgroundHostLifecycle lifecycle = null; int generations = 0; bool block = false;
            BackgroundBridge bridge = new BackgroundBridge(folder, delegate(string id) { generations++; lifecycle = Life(new Store(), new Window()); return lifecycle; }, false,
                delegate(byte[] bytes) {
                    if (block) { block = false; entered.Set(); if (!release.WaitOne(5000)) throw new TimeoutException(); }
                    File.WriteAllBytes(Path.Combine(folder, "sample.json"), bytes);
                });
            Check(bridge.Start() == eStartStatus.Success && bridge.WaitForIdle(5000), "Writer fixture failed"); lifecycle.Tick(); block = true; bridge.Update(Data());
            Check(entered.WaitOne(2000), "Snapshot writer did not block"); bridge.Stop();
            Check(lifecycle.IsQuiescent && bridge.Start() == eStartStatus.Failed && generations == 1, "Old snapshot writer allowed replacement");
            release.Set(); Check(bridge.WaitForIdle(5000), "Old snapshot writer did not finish");
            Check((string)ReadSample(folder)["status"] == "stopped", "Final old write was not stopped");
            Check(bridge.Start() == eStartStatus.Success, "Cannot start after old writer idle"); lifecycle.Tick(); bridge.Update(Data()); Check(bridge.WaitForIdle(5000), "New snapshot writer timeout");
            Check((string)ReadSample(folder)["status"] == "available" && generations == 2, "New generation not available"); bridge.Stop(); Check(bridge.WaitForIdle(5000), "Writer fixture Stop timeout");
        });
        Case(delegate {
            string folder = Fresh(root, "concurrent-start-failure"); File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(Session));
            ManualResetEvent entered = new ManualResetEvent(false), release = new ManualResetEvent(false); int calls = 0; BackgroundHostLifecycle latest = null;
            BackgroundBridge bridge = new BackgroundBridge(folder, delegate(string id) {
                if (++calls == 1) { entered.Set(); if (!release.WaitOne(5000)) throw new TimeoutException(); throw new IOException("Synthetic construction failure"); }
                latest = Life(new Store(), new Window()); return latest;
            }, false);
            eStartStatus first = eStartStatus.Success, second = eStartStatus.Failed;
            Thread a = new Thread(delegate() { first = bridge.Start(); }); a.Start(); Check(entered.WaitOne(2000), "First factory did not enter");
            Thread b = new Thread(delegate() { second = bridge.Start(); }); b.Start(); release.Set(); Check(a.Join(3000) && b.Join(3000), "Concurrent starts stuck");
            Check(first == eStartStatus.Failed && second == eStartStatus.Success, "Concurrent start recovery failed"); latest.Tick(); Check(latest.CanPublish, "Failed Start disposed successful replacement");
            bridge.Stop(); Check(bridge.WaitForIdle(5000), "Concurrent fixture Stop timeout");
        });
        Case(delegate {
            Store store = new Store(); Window window = new Window(); ManualResetEvent entered = new ManualResetEvent(false), release = new ManualResetEvent(false);
            store.OnEnter = delegate { entered.Set(); if (!release.WaitOne(5000)) throw new TimeoutException(); };
            BackgroundHostLifecycle lifecycle = Life(store, window); lifecycle.Begin(); Check(entered.WaitOne(2000), "Worker did not enter"); lifecycle.Dispose();
            Check(!lifecycle.IsQuiescent, "Running worker ignored by quiescent gate"); release.Set(); Stopwatch watch = Stopwatch.StartNew();
            while (!lifecycle.IsQuiescent && watch.ElapsedMilliseconds < 3000) Thread.Sleep(10);
            Check(lifecycle.IsQuiescent && window.Hides == 0 && window.Closes == 0, "Disposed worker did not finish safely");
        });
    }

    private static void RecoveryAndPublicationTests(string root)
    {
        Case(delegate {
            long now = 10900; Store s = new Store(); Window w = new Window();
            BackgroundHostLifecycle l = new BackgroundHostLifecycle(Session, s, w, delegate { return now; }); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.RecoveryAt = 1000; s.BusyWrites = 1; l.Tick();
            Check(l.State == "publication_pending" && w.Closes == 0, "Near-expiry fixture did not defer");
            now = 11400; l.Tick(); Check(l.State == "error" && l.Error == "recovery_request_expired_or_changed" && w.Closes == 0, "Expired pending request closed host");
            s.RecoveryAt = now; l.Tick(); Check(w.Closes == 0 && l.State == "error", "Expired ID replay with refreshed timestamp accepted");
            s.RecoveryRequest = new string('d', 32); l.Tick(); Check(w.Closes == 1 && l.State == "draining", "Fresh request could not recover after expiry"); l.Dispose();
        });
        Case(delegate {
            long now = 10900; Store s = new Store(); Window w = new Window();
            BackgroundHostLifecycle l = new BackgroundHostLifecycle(Session, s, w, delegate { return now; }); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.RecoveryAt = 1000;
            s.OnWrite = delegate { now = 11001; }; l.Tick();
            Check(l.State == "error" && w.Closes == 0 && l.Error == "recovery_request_expired_or_changed", "Publication crossed deadline then closed host"); l.Dispose();
        });
        Case(delegate {
            long now = 2000; Store s = new Store(); Window w = new Window();
            BackgroundHostLifecycle l = new BackgroundHostLifecycle(Session, s, w, delegate { return now; }); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.RecoveryAt = 1000; s.BusyWrites = 1; l.Tick();
            s.RecoveryAt = 1001; l.Tick(); Check(l.State == "error" && w.Closes == 0, "Changed timestamp renewed pending authority"); l.Dispose();
        });
        Case(delegate {
            long now = 10900; Store s = new Store(); Window w = new Window();
            BackgroundHostLifecycle l = new BackgroundHostLifecycle(Session, s, w, delegate { return now; }); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.RecoveryAt = 1000;
            int reads = 0; s.OnRecoveryRead = delegate { if (++reads == 2) now = 11001; }; l.Tick();
            Check(reads == 2 && l.State == "error" && w.Closes == 0 && l.Error == "recovery_request_expired_or_changed", "Request read crossed deadline then closed host"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window { CloseFail = true }; BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32)); l.Tick();
            s.RecoveryRequest = new string('c', 32); l.Tick(); s.RecoveryRequest = new string('d', 32); l.Tick();
            s.RecoveryRequest = new string('c', 32); l.Tick(); Check(w.Closes == 2 && l.State == "error", "Earlier request replayed after another request");
            w.CloseFail = false; s.RecoveryRequest = new string('e', 32); l.Tick(); Check(w.Closes == 3 && l.State == "draining", "New explicit request rejected after old replays"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window { CloseFail = true }; BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32)); l.Tick();
            for (int i = 0; i < BackgroundHostLifecycle.MaximumRecoveryRequests + 1; i++) { s.RecoveryRequest = i.ToString("x32"); l.Tick(); }
            Check(w.Closes == BackgroundHostLifecycle.MaximumRecoveryRequests && l.State == "error", "Seen-request bound did not fail closed"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w);
            l.Tick(); Check(l.CanPublish, "Initial publication failed"); s.BusyWrites = 1; l.Tick();
            Check(l.State == "publication_pending" && !l.CanPublish && w.Closes == 0, "Sharing conflict became fatal or left publication enabled");
            l.Tick(); Check(l.State == "ready" && l.CanPublish && l.Error == null && s.Holds == 1, "Sharing conflict did not recover in same host"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { Live = 0, BusyWrites = 1 }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w);
            l.Tick(); Check(l.State == "publication_pending" && w.Closes == 0, "Uncommitted drain closed host");
            s.Live = 1; l.Tick(); Check(l.CanPublish && w.Closes == 0, "New client ignored after uncommitted drain");
            s.Live = 0; l.Tick(); l.Tick(); Check(l.State == "draining" && w.Closes == 1, "Committed drain did not close exactly once"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store { BusyWrites = 100 }; Window w = new Window(); BackgroundHostLifecycle l = Life(s, w);
            for (int i = 0; i < BackgroundHostLifecycle.MaximumPublicationFailures; i++) l.Tick();
            Check(l.State == "error" && l.Error == "status_publication_busy_timeout" && !l.CanPublish && w.Closes == 0, "Unbounded publication retries or unsafe close");
            s.BusyWrites = 0; l.Tick(); Check(l.State == "error", "Fatal publication failure silently restarted"); l.Dispose();
        });
        Case(delegate {
            string folder = Fresh(root, "status-sharing-blocked"); string status = Path.Combine(folder, "status.json");
            FileBackgroundHostStorage s = new FileBackgroundHostStorage(folder, Session);
            s.WriteStatus(new Dictionary<string, object> { { "sequence", 1 } });
            using (FileStream reader = new FileStream(status, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            {
                Stopwatch timer = Stopwatch.StartNew();
                Throws<StatusPublicationBusyException>(delegate { s.WriteStatus(new Dictionary<string, object> { { "sequence", 2 } }); });
                Check(timer.ElapsedMilliseconds >= 35 && timer.ElapsedMilliseconds < 2000, "Status replacement retries were not bounded");
                Check(((Dictionary<string, object>)Json.DeserializeObject(File.ReadAllText(status)))["sequence"].Equals(1), "Blocked publication changed original");
            }
            Check(Directory.GetFiles(folder, "status.*.tmp").Length == 1, "Failed publication evidence not retained");
            s.WriteStatus(new Dictionary<string, object> { { "sequence", 3 } });
            Check(((Dictionary<string, object>)Json.DeserializeObject(File.ReadAllText(status)))["sequence"].Equals(3), "Status did not recover after reader released");
        });
        Case(delegate {
            string folder = Fresh(root, "status-sharing-delete"); string status = Path.Combine(folder, "status.json");
            FileBackgroundHostStorage s = new FileBackgroundHostStorage(folder, Session);
            s.WriteStatus(new Dictionary<string, object> { { "sequence", 1 } });
            using (FileStream reader = new FileStream(status, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                s.WriteStatus(new Dictionary<string, object> { { "sequence", 2 } });
            Check(((Dictionary<string, object>)Json.DeserializeObject(File.ReadAllText(status)))["sequence"].Equals(2), "Delete-sharing reader blocked atomic replacement");
            Check(Directory.GetFiles(folder, "status.*.tmp").Length == 0, "Delete-sharing reader left failed writes");
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.CountFail = true; l.Tick(); Check(l.State == "error" && w.Closes == 0, "Fixture did not fail closed");
            s.CountFail = false; l.Tick(); Check(l.State == "error" && w.Closes == 0, "Fatal failure automatically recovered");
            s.RecoveryRequest = new string('c', 32); l.Tick(); l.Tick();
            Check(l.State == "draining" && w.Closes == 1 && !l.CanPublish && (bool)s.Last["close_requested"], "Explicit failed-host recovery close failed"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.BusyWrites = 1; l.Tick();
            Check(l.State == "publication_pending" && w.Closes == 0, "Recovery close bypassed status commit"); l.Tick(); l.Tick();
            Check(w.Closes == 1 && l.State == "draining", "Pending recovery request lost or repeated"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window { CloseFail = true }; BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); l.Tick(); l.Tick();
            Check(l.State == "error" && w.Closes == 1, "Failed explicit close retried same request");
            w.CloseFail = false; s.RecoveryRequest = new string('d', 32); l.Tick(); Check(w.Closes == 2 && l.State == "draining", "New explicit request not accepted"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.RecoveryRequest = new string('c', 32); s.BusyWrites = 100;
            for (int i = 0; i < BackgroundHostLifecycle.MaximumPublicationFailures; i++) l.Tick();
            Check(l.State == "error" && w.Closes == 0, "Recovery publication did not stop at retry bound");
            s.BusyWrites = 0; l.Tick(); Check(l.State == "error" && w.Closes == 0, "Timed-out recovery silently retried old request");
            s.RecoveryRequest = new string('d', 32); l.Tick(); Check(l.State == "draining" && w.Closes == 1, "Fresh user recovery could not retry after timeout"); l.Dispose();
        });
        Case(delegate {
            Store s = new Store(); Window w = new Window(); BackgroundHostLifecycle l = Life(s, w); l.SetCallbackGeneration(new string('b', 32));
            l.Tick(); s.CountFail = true; l.Tick(); s.CountFail = false;
            l.Begin(); Thread.Sleep(600); Check(l.State == "error" && w.Closes == 0, "Failure worker did not stay passive");
            s.RecoveryRequest = new string('c', 32); Stopwatch watch = Stopwatch.StartNew();
            while ((l.State != "draining" || Volatile.Read(ref w.Closes) != 1) && watch.ElapsedMilliseconds < 2500) Thread.Sleep(10);
            Check(l.State == "draining" && w.Closes == 1, "Failed-host control worker did not process explicit request");
            l.Dispose(); watch.Restart(); while (!l.IsQuiescent && watch.ElapsedMilliseconds < 2500) Thread.Sleep(10);
            Check(l.IsQuiescent, "Recovery control worker did not quiesce");
        });
        Case(delegate {
            string folder = Fresh(root, "recovery-request-validation"); string path = Path.Combine(folder, "recovery-request.json");
            FileBackgroundHostStorage s = new FileBackgroundHostStorage(folder, Session); string callback = new string('b', 32), request = new string('c', 32);
            string valid = Json.Serialize(new Dictionary<string, object> { { "protocol", 1 }, { "session", Session }, { "request_id", request },
                { "requested_at_unix_ms", 1793525582200L }, { "action", "close_for_recovery" }, { "expected_callback_id", callback } });
            Check(s.ReadRecoveryRequest(callback, 1793525582201L) == null, "Absent request accepted");
            File.WriteAllText(path, valid); Check(s.ReadRecoveryRequest(callback, 1793525582201L).Id == request, "Valid explicit request rejected");
            Check(s.ReadRecoveryRequest(callback, 1793525592200L).Id == request, "Valid age boundary rejected");
            Check(s.ReadRecoveryRequest(callback, 1793525592201L) == null, "Expired recovery request accepted");
            Check(s.ReadRecoveryRequest(callback, 1793525582199L) == null, "Future recovery request accepted");
            Check(s.ReadRecoveryRequest(new string('d', 32), 1793525582201L) == null, "Old callback generation accepted");
            foreach (string bad in new string[] { "{}", "null", "[1]", valid.Replace(Session, new string('e', 32)), valid.Replace(request, "../"),
                valid.Replace("close_for_recovery", "kill"), valid.Replace("1793525582200", "true"), valid.Replace("1793525582200", "1793525582200.5"),
                valid.Replace("\"protocol\":1", "\"protocol\":true"), valid.Replace("}", ",\"path\":\"elsewhere\"}"),
                valid.Replace("}", ",\"protocol\":1}"), valid.Replace("}", ",\"\\u0070rotocol\":1}"), valid + "x", new string(' ', 4097) })
            {
                File.WriteAllText(path, bad); Check(s.ReadRecoveryRequest(callback, 1793525582201L) == null, "Malformed recovery request accepted: " + bad.Substring(0, Math.Min(60, bad.Length)));
            }
        });
    }
    private static void RestartDuringBlockedLifecycle(string root, int phase, int live)
    {
        string folder = Fresh(root, "blocked-lifecycle-" + phase + "-" + live); File.WriteAllText(Path.Combine(folder, "bridge-session.json"), Config(Session));
        ManualResetEvent entered = new ManualResetEvent(false), release = new ManualResetEvent(false); Store previous = new Store { Live = live }; Window previousWindow = new Window();
        Action block = delegate { entered.Set(); if (!release.WaitOne(5000)) throw new TimeoutException(); };
        if (phase == 0) previous.OnEnter = block; else if (phase == 1) previous.OnCount = block; else previous.OnWrite = block;
        BackgroundHostLifecycle lifecycle = null; Store current = null; int generations = 0;
        BackgroundBridge bridge = new BackgroundBridge(folder, delegate(string id) {
            generations++; current = generations == 1 ? previous : new Store();
            lifecycle = Life(current, generations == 1 ? previousWindow : new Window()); return lifecycle;
        }, false);
        Check(bridge.Start() == eStartStatus.Success && bridge.WaitForIdle(5000), "Lifecycle fixture start failed"); BackgroundHostLifecycle old = lifecycle;
        Thread tick = new Thread(old.Tick); tick.Start(); Check(entered.WaitOne(2000), "Lifecycle did not block"); bridge.Stop();
        Check(bridge.WaitForIdle(5000) && !old.IsQuiescent, "Blocked lifecycle declared quiescent");
        Check(bridge.Start() == eStartStatus.Failed && generations == 1, "Blocked old lifecycle allowed new generation");
        release.Set(); Check(tick.Join(3000) && old.IsQuiescent, "Old lifecycle did not quiesce");
        Check(previousWindow.Closes == 0, "Stopped lifecycle closed host after blocked IO");
        if (phase == 0) Check(previousWindow.Hides == 0, "Stopped lifecycle hid window after blocked gate");
        int oldWrites = previous.Writes; Check(bridge.Start() == eStartStatus.Success && generations == 2, "Quiescent lifecycle could not restart"); lifecycle.Tick();
        Check(lifecycle.CanPublish && (string)current.Last["state"] == "ready", "New lifecycle not ready"); old.Tick();
        Check(previous.Writes == oldWrites && lifecycle.CanPublish, "Old generation wrote over new lifecycle");
        bridge.Stop(); Check(bridge.WaitForIdle(5000), "Lifecycle fixture stop timeout");
    }
    private static Dictionary<string, object> ReadSample(string folder) { return (Dictionary<string, object>)Json.DeserializeObject(File.ReadAllText(Path.Combine(folder, "sample.json"))); }
    private static CoreTempSharedData Data()
    {
        return new CoreTempSharedData { uiCoreCnt = 2, uiCPUCnt = 1, fTemp = new float[] { 45.5f, 51.25f }, uiTjMax = new uint[] { 100 }, fVID = 1.2f, fCPUSpeed = 3900, fFSBSpeed = 100, fMultipier = 39, CPUName = "Synthetic CPU" };
    }
    private static int Probe(string mode, string path, string release)
    {
        using (FileStream stream = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite))
        {
            if (stream.Length != 1) throw new InvalidDataException("Synthetic lease must be one byte");
            try { stream.Lock(0, 1); }
            catch (IOException failure) { int code = Marshal.GetHRForException(failure) & 0xffff; Console.WriteLine(Json.Serialize(new { locked = code == 33, winerror = code })); return code == 33 ? 0 : 1; }
            Console.WriteLine("{\"locked\":false,\"acquired\":true}"); Console.Out.Flush();
            if (mode == "hold-lease") { Stopwatch timer = Stopwatch.StartNew(); while (!File.Exists(release) && timer.ElapsedMilliseconds < 15000) Thread.Sleep(20); }
            stream.Unlock(0, 1); return 0;
        }
    }
    private static int Main(string[] args)
    {
        if (args.Length >= 2 && (args[0] == "probe-lease" || args[0] == "hold-lease")) return Probe(args[0], args[1], args.Length > 2 ? args[2] : null);
        if (args.Length != 1) { Console.Error.WriteLine("Provide a new synthetic evidence directory"); return 2; }
        string root = Path.GetFullPath(args[0]); if (Directory.Exists(root)) { Console.Error.WriteLine("Refuse existing output"); return 2; } Directory.CreateDirectory(root);
        try { Run(root); Console.WriteLine(Json.Serialize(new { passed = true, cases = cases, assertions = assertions, native_window_actions = false, product_host_started = false, root = root })); return 0; }
        catch (Exception error) { Console.WriteLine(Json.Serialize(new { passed = false, cases = cases, assertions = assertions, error = error.ToString(), native_window_actions = false, product_host_started = false, root = root })); return 1; }
    }
}
