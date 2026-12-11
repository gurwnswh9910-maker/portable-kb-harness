using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Runtime.InteropServices;

// A console executable is required by the Windows desktop CLI path override.
// Standard handles are inherited; this launcher never reads or logs model data.
public class BridgeLauncher {
    [StructLayout(LayoutKind.Sequential)] struct BasicLimit {
        public long PerProcessUserTime,PerJobUserTime;public uint Flags;
        public UIntPtr MinWorkingSet,MaxWorkingSet;public uint ActiveProcesses;
        public UIntPtr Affinity;public uint PriorityClass,SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)] struct IoCounters {public ulong a,b,c,d,e,f;}
    [StructLayout(LayoutKind.Sequential)] struct ExtendedLimit {
        public BasicLimit Basic;public IoCounters Io;
        public UIntPtr ProcessMemory,JobMemory,PeakProcessMemory,PeakJobMemory;
    }
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr attrs,string name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job,int kind,IntPtr data,uint size);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    static Thread Pump(Stream input,Stream output,bool closeOutput) {
        var t=new Thread(()=>{try{byte[] b=new byte[8192];int n;while((n=input.Read(b,0,b.Length))>0){output.Write(b,0,n);output.Flush();}}catch(IOException){}finally{if(closeOutput)try{output.Close();}catch{}}});
        t.IsBackground=true;t.Start();return t;
    }
    static string Quote(string arg) {
        StringBuilder b=new StringBuilder("\"");int slashes=0;
        foreach(char c in arg) {
            if(c=='\\'){slashes++;continue;}
            if(c=='\"'){b.Append('\\',slashes*2+1);b.Append(c);slashes=0;continue;}
            b.Append('\\',slashes);slashes=0;b.Append(c);
        }
        b.Append('\\',slashes*2);b.Append('"');return b.ToString();
    }
    public static int Main(string[] args) {
        try {
            string folder=AppDomain.CurrentDomain.BaseDirectory;
            string config=File.ReadAllText(Path.Combine(folder,"launcher-runtime.json"));
            // Installer writes this minimal JSON with ASCII-safe escaped paths.
            var match=Regex.Match(config,"\"python\"\\s*:\\s*\"((?:\\\\.|[^\"])*)\"");
            if(!match.Success)throw new Exception("Missing local Python runtime");
            string python=Regex.Unescape(match.Groups[1].Value);
            StringBuilder command=new StringBuilder("-u "+Quote(Path.Combine(folder,"steering_bridge.py")));
            foreach(string arg in args)command.Append(" "+Quote(arg));
            var info=new ProcessStartInfo(python,command.ToString());
            info.UseShellExecute=false;info.CreateNoWindow=true;
            info.RedirectStandardInput=true;info.RedirectStandardOutput=true;info.RedirectStandardError=true;
            IntPtr job=CreateJobObject(IntPtr.Zero,null);
            ExtendedLimit limits=new ExtendedLimit();limits.Basic.Flags=0x2000;
            int size=Marshal.SizeOf(typeof(ExtendedLimit));IntPtr data=Marshal.AllocHGlobal(size);
            try {
                Marshal.StructureToPtr(limits,data,false);
                if(job==IntPtr.Zero||!SetInformationJobObject(job,9,data,(uint)size))throw new Exception("Cannot create bounded bridge process lifetime");
                using(var child=Process.Start(info)) {
                    if(!AssignProcessToJobObject(job,child.Handle)){child.Kill();throw new Exception("Cannot attach bridge process lifetime");}
                    Pump(Console.OpenStandardInput(),child.StandardInput.BaseStream,true);
                    var stdout=Pump(child.StandardOutput.BaseStream,Console.OpenStandardOutput(),false);
                    var stderr=Pump(child.StandardError.BaseStream,Console.OpenStandardError(),false);
                    child.WaitForExit();stdout.Join(2000);stderr.Join(2000);return child.ExitCode;
                }
            } finally {Marshal.FreeHGlobal(data);if(job!=IntPtr.Zero)CloseHandle(job);}
        } catch(Exception e){Console.Error.WriteLine("KB steering launcher: "+e.Message);return 1;}
    }
}
