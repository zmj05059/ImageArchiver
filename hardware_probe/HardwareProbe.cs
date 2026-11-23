using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Management;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;
using LibreHardwareMonitor.Hardware;

internal sealed class UpdateVisitor : IVisitor
{
    public void VisitComputer(IComputer computer) { computer.Traverse(this); }
    public void VisitHardware(IHardware hardware)
    {
        hardware.Update();
        foreach (IHardware child in hardware.SubHardware)
            child.Accept(this);
    }
    public void VisitSensor(ISensor sensor) { }
    public void VisitParameter(IParameter parameter) { }
}

internal sealed class SensorRecord
{
    public string Hardware { get; set; }
    public string HardwareType { get; set; }
    public string Sensor { get; set; }
    public string SensorType { get; set; }
    public string Identifier { get; set; }
    public float? Value { get; set; }
    public string Provider { get; set; }
}

internal static class HardwareProbe
{
    private static readonly Dictionary<string, DateTime> RetryAfter = new Dictionary<string, DateTime>();
    private static Computer computer;
    private static bool opened;
    private static readonly bool PawnInstalled = HasPawnIO();

    private static string HardwareFamily(string hardwareType)
    {
        string type = hardwareType.ToLowerInvariant();
        if (type.StartsWith("cpu")) type = "cpu";
        else if (type.StartsWith("gpu")) type = "gpu";
        else if (type == "hdd") type = "storage";
        return type;
    }

    private static string SensorFamily(SensorRecord record)
    {
        return HardwareFamily(record.HardwareType) + ":" + record.SensorType;
    }

    private static void AppendMissingSensors(List<SensorRecord> records, List<SensorRecord> candidates)
    {
        HashSet<string> existing = new HashSet<string>();
        foreach (SensorRecord record in records) existing.Add(SensorFamily(record));
        foreach (SensorRecord record in candidates)
            if (!existing.Contains(SensorFamily(record))) records.Add(record);
    }

    private static bool HasPawnIO()
    {
        try
        {
            using (RegistryKey key = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO"))
                return key != null && key.GetValue("DisplayVersion") != null;
        }
        catch { return false; }
    }

    private static void Collect(IHardware hardware, List<SensorRecord> records)
    {
        foreach (ISensor sensor in hardware.Sensors)
        {
            if (sensor.Value.HasValue && (sensor.SensorType == SensorType.Temperature || sensor.SensorType == SensorType.Voltage))
            {
                records.Add(new SensorRecord
                {
                    Hardware = hardware.Name,
                    HardwareType = hardware.HardwareType.ToString(),
                    Sensor = sensor.Name,
                    SensorType = sensor.SensorType.ToString(),
                    Identifier = sensor.Identifier.ToString(),
                    Value = sensor.Value,
                    Provider = "LibreHardwareMonitor 0.9.6"
                });
            }
        }
        foreach (IHardware child in hardware.SubHardware)
            Collect(child, records);
    }

    private static List<Dictionary<string, object>> Query(string scope, string query, List<string> diagnostics)
    {
        string key = scope + query;
        DateTime next;
        if (RetryAfter.TryGetValue(key, out next) && DateTime.UtcNow < next)
            return new List<Dictionary<string, object>>();
        try
        {
            EnumerationOptions options = new EnumerationOptions { Timeout = TimeSpan.FromSeconds(1), ReturnImmediately = false };
            using (ManagementObjectSearcher searcher = new ManagementObjectSearcher(scope, query, options))
            using (ManagementObjectCollection items = searcher.Get())
            {
                List<Dictionary<string, object>> result = new List<Dictionary<string, object>>();
                foreach (ManagementObject item in items)
                using (item)
                {
                    Dictionary<string, object> row = new Dictionary<string, object>();
                    foreach (PropertyData property in item.Properties)
                        row[property.Name] = property.Value;
                    result.Add(row);
                    if (result.Count >= 1024) break;
                }
                // Missing namespaces and empty providers are rechecked infrequently.
                if (result.Count == 0) RetryAfter[key] = DateTime.UtcNow.AddMinutes(5);
                return result;
            }
        }
        catch (Exception exception)
        {
            RetryAfter[key] = DateTime.UtcNow.AddMinutes(5);
            diagnostics.Add(scope + ": " + exception.GetType().Name);
            return new List<Dictionary<string, object>>();
        }
    }

    private static string Text(Dictionary<string, object> row, string key)
    {
        object value;
        return row.TryGetValue(key, out value) ? Convert.ToString(value, CultureInfo.InvariantCulture) : "";
    }

    private static void ExistingMonitor(string scope, List<SensorRecord> records, List<string> diagnostics)
    {
        List<Dictionary<string, object>> sensors = Query(scope, "SELECT * FROM Sensor WHERE SensorType='Temperature' OR SensorType='Voltage'", diagnostics);
        if (sensors.Count == 0) return;
        Dictionary<string, Dictionary<string, object>> hardware = new Dictionary<string, Dictionary<string, object>>();
        foreach (Dictionary<string, object> row in Query(scope, "SELECT Identifier, Name, HardwareType FROM Hardware", diagnostics))
            hardware[Text(row, "Identifier")] = row;
        foreach (Dictionary<string, object> row in sensors)
        {
            float value;
            if (!float.TryParse(Text(row, "Value"), NumberStyles.Float, CultureInfo.InvariantCulture, out value)) continue;
            string parent = Text(row, "Parent");
            Dictionary<string, object> device;
            string type = "";
            string name = parent;
            if (hardware.TryGetValue(parent, out device))
            {
                type = Text(device, "HardwareType");
                name = Text(device, "Name");
            }
            // OHM implementations can omit HardwareType; stable identifiers still classify the device.
            if (type.Length == 0)
            {
                string id = parent.ToLowerInvariant();
                if (id.Contains("cpu")) type = "Cpu";
                else if (id.Contains("gpu")) type = "Gpu";
                else if (id.Contains("hdd") || id.Contains("storage")) type = "Storage";
            }
            records.Add(new SensorRecord { Hardware = name, HardwareType = type, Sensor = Text(row, "Name"),
                SensorType = Text(row, "SensorType"), Identifier = Text(row, "Identifier"), Value = value, Provider = "WMI " + scope });
        }
    }

    private static void NativeStorage(List<SensorRecord> records, List<string> diagnostics)
    {
        foreach (Dictionary<string, object> row in Query(@"root\Microsoft\Windows\Storage", "SELECT DeviceId, Temperature FROM MSFT_StorageReliabilityCounter", diagnostics))
        {
            float value;
            if (float.TryParse(Text(row, "Temperature"), NumberStyles.Float, CultureInfo.InvariantCulture, out value) && value > 0 && value < 150)
            {
                string name = "Disk " + Text(row, "DeviceId");
                records.Add(new SensorRecord { Hardware = name, HardwareType = "Storage", Sensor = "Temperature", SensorType = "Temperature",
                    Identifier = "storage/" + Text(row, "DeviceId"), Value = value, Provider = "Windows Storage WMI" });
            }
        }
    }

    private static bool Has(List<SensorRecord> records, string type)
    {
        return records.Exists(delegate(SensorRecord record) { return record.HardwareType.StartsWith(type, StringComparison.OrdinalIgnoreCase)
            && record.SensorType == "Temperature"; });
    }

    private static object Sample()
    {
        List<SensorRecord> records = new List<SensorRecord>();
        List<string> diagnostics = new List<string>();
        List<Dictionary<string, object>> statuses = new List<Dictionary<string, object>>();
        // Core Temp is sampled by the application through its documented,
        // bounded read-only mapping. This helper never opens the retired provider.
        if (!(Has(records, "Cpu") && Has(records, "Gpu") && Has(records, "Storage")))
        {
            List<SensorRecord> existing = new List<SensorRecord>();
            ExistingMonitor(@"root\LibreHardwareMonitor", existing, diagnostics);
            AppendMissingSensors(records, existing);
            existing.Clear();
            ExistingMonitor(@"root\OpenHardwareMonitor", existing, diagnostics);
            AppendMissingSensors(records, existing);
        }
        if (!PawnInstalled && !Has(records, "Cpu")) diagnostics.Add("未发现可用的 CPU 共享传感器或 PawnIO；内置 CPU 温度/电压读取不可用，管理员身份本身不能补齐依赖");
        if (!(Has(records, "Cpu") && Has(records, "Gpu") && (Has(records, "Storage") || Has(records, "HDD"))))
        {
            try
            {
                if (!opened)
                {
                    opened = true;
                    computer = new Computer { IsCpuEnabled = PawnInstalled, IsGpuEnabled = true, IsStorageEnabled = true,
                        IsMemoryEnabled = false, IsMotherboardEnabled = false, IsControllerEnabled = false,
                        IsNetworkEnabled = false, IsPowerMonitorEnabled = false };
                    computer.Open();
                }
                foreach (IHardware hardware in computer.Hardware)
                {
                    try
                    {
                        bool needed = !records.Exists(delegate(SensorRecord record) {
                            return HardwareFamily(record.HardwareType) == HardwareFamily(hardware.HardwareType.ToString())
                                && record.SensorType == "Temperature"; });
                        if (!needed) continue;
                        hardware.Accept(new UpdateVisitor());
                        List<SensorRecord> native = new List<SensorRecord>();
                        Collect(hardware, native);
                        AppendMissingSensors(records, native);
                    }
                    catch (Exception exception) { diagnostics.Add(hardware.Name + ": " + exception.GetType().Name); }
                }
            }
            catch (Exception exception) { diagnostics.Add("LibreHardwareMonitor: " + exception.GetType().Name + ": " + exception.Message); }
        }
        if (PawnInstalled && !Has(records, "Cpu")) diagnostics.Add("PawnIO 已登记，但当前驱动访问或硬件未返回 CPU 温度；请查阅可用监控源状态");
        if (!(Has(records, "Storage") || Has(records, "HDD"))) NativeStorage(records, diagnostics);
        if (!(Has(records, "Storage") || Has(records, "HDD"))) diagnostics.Add("当前权限与存储驱动未提供磁盘温度");
        return new { ok = true, protocol = 1, sampled_utc = DateTime.UtcNow.ToString("o"), sensors = records, diagnostics = diagnostics,
            provider_status = statuses,
            pawnio_installed = PawnInstalled,
            elevated = new WindowsPrincipal(WindowsIdentity.GetCurrent()).IsInRole(WindowsBuiltInRole.Administrator) };
    }

    public static int Main(string[] args)
    {
        Console.OutputEncoding = new UTF8Encoding(false);
        try { Process.GetCurrentProcess().PriorityClass = ProcessPriorityClass.BelowNormal; } catch { }
        bool serve = Array.IndexOf(args, "--serve") >= 0;
        int parentIndex = Array.IndexOf(args, "--parent");
        if (parentIndex >= 0 && parentIndex + 1 < args.Length)
        {
            int parentId;
            if (!int.TryParse(args[parentIndex + 1], out parentId)) return 2;
            Thread lifeline = new Thread(delegate()
            {
                try { using (Process parent = Process.GetProcessById(parentId)) parent.WaitForExit(); } catch { }
                Environment.Exit(0);
            });
            lifeline.IsBackground = true;
            lifeline.Start();
        }
        JavaScriptSerializer serializer = new JavaScriptSerializer();
        try
        {
            do
            {
                if (serve)
                {
                    string command = Console.ReadLine();
                    if (command == null || command == "quit") break;
                    if (command != "sample") continue;
                }
                try { Console.WriteLine(serializer.Serialize(Sample())); }
                catch (Exception exception) { Console.WriteLine(serializer.Serialize(new { ok = false, protocol = 1,
                    error = exception.GetType().Name + ": " + exception.Message, sensors = new SensorRecord[0] })); }
                Console.Out.Flush();
            } while (serve);
            return 0;
        }
        finally { if (computer != null) try { computer.Close(); } catch { } }
    }
}
