// Ponte Win32 persistente (1 processo PowerShell vivo por sessao) para listar, focar e vigiar janelas desktop/Electron/Python na VM.
import { spawn } from "node:child_process";

const PS_BRIDGE_SCRIPT = String.raw`
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;

public static class A11yWin32Bridge {
    private delegate bool EnumWindowsProc(IntPtr hwnd, IntPtr lParam);
    private const uint PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
    private const uint GW_OWNER = 4;
    private const uint GA_ROOTOWNER = 3;
    private const int SW_MAXIMIZE = 3;
    private const int SW_RESTORE = 9;

    [DllImport("user32.dll")] private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] private static extern bool IsWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowTextLengthW(IntPtr hwnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowTextW(IntPtr hwnd, StringBuilder text, int count);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassNameW(IntPtr hwnd, StringBuilder text, int count);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool ShowWindow(IntPtr hwnd, int nCmdShow);
    [DllImport("user32.dll")] private static extern bool BringWindowToTop(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] private static extern IntPtr GetWindow(IntPtr hwnd, uint cmd);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("kernel32.dll")] private static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern bool QueryFullProcessImageNameW(IntPtr proc, uint flags, StringBuilder buf, ref uint size);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr h);

    public sealed class WinItem {
        public long hwnd;
        public long pid;
        public string app_name;
        public string class_name;
        public string title;
        public bool minimized;
    }

    private static string ReadTitle(IntPtr hwnd) {
        int len = GetWindowTextLengthW(hwnd);
        if (len <= 0) return "";
        var sb = new StringBuilder(len + 2);
        GetWindowTextW(hwnd, sb, sb.Capacity);
        return sb.ToString();
    }

    private static string ReadClass(IntPtr hwnd) {
        var sb = new StringBuilder(256);
        GetClassNameW(hwnd, sb, sb.Capacity);
        return sb.ToString();
    }

    private static string ReadProcName(uint pid) {
        if (pid == 0) return "";
        IntPtr h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid);
        if (h == IntPtr.Zero) return "";
        try {
            var sb = new StringBuilder(512);
            uint sz = (uint)sb.Capacity;
            if (QueryFullProcessImageNameW(h, 0, sb, ref sz)) {
                string full = sb.ToString();
                int idx = full.LastIndexOf('\\');
                return idx >= 0 ? full.Substring(idx + 1) : full;
            }
            return "";
        } finally {
            CloseHandle(h);
        }
    }

    public static List<WinItem> ListWindows() {
        var items = new List<WinItem>();
        EnumWindows((hwnd, _) => {
            try {
                if (!IsWindowVisible(hwnd)) return true;
                string title = ReadTitle(hwnd);
                if (string.IsNullOrWhiteSpace(title)) return true;
                uint pid = 0;
                GetWindowThreadProcessId(hwnd, out pid);
                items.Add(new WinItem {
                    hwnd = hwnd.ToInt64(),
                    pid = pid,
                    app_name = ReadProcName(pid),
                    class_name = ReadClass(hwnd),
                    title = title,
                    minimized = IsIconic(hwnd),
                });
            } catch {
            }
            return true;
        }, IntPtr.Zero);
        return items;
    }

    public static Dictionary<string, object> FocusWindow(long hwndVal, bool maximize) {
        var hwnd = new IntPtr(hwndVal);
        if (!IsWindow(hwnd)) {
            return new Dictionary<string, object> {
                { "ok", false }, { "focused", false }, { "foreground_hwnd", 0L }, { "foreground_pid", 0L }, { "title", "" }
            };
        }
        if (IsIconic(hwnd)) ShowWindow(hwnd, SW_RESTORE);
        if (maximize) ShowWindow(hwnd, SW_MAXIMIZE);
        BringWindowToTop(hwnd);
        if (!SetForegroundWindow(hwnd) || GetForegroundWindow() != hwnd) {
            IntPtr fgNow = GetForegroundWindow();
            uint tmpPid;
            uint fgTid = fgNow != IntPtr.Zero ? GetWindowThreadProcessId(fgNow, out tmpPid) : 0;
            uint tgtTid = GetWindowThreadProcessId(hwnd, out tmpPid);
            uint curTid = GetCurrentThreadId();
            bool a1 = fgTid != 0 && fgTid != curTid && AttachThreadInput(curTid, fgTid, true);
            bool a2 = tgtTid != 0 && tgtTid != curTid && AttachThreadInput(curTid, tgtTid, true);
            try {
                BringWindowToTop(hwnd);
                SetForegroundWindow(hwnd);
            } finally {
                if (a2) AttachThreadInput(curTid, tgtTid, false);
                if (a1) AttachThreadInput(curTid, fgTid, false);
            }
        }
        IntPtr fg = GetForegroundWindow();
        uint fgPid = 0;
        if (fg != IntPtr.Zero) GetWindowThreadProcessId(fg, out fgPid);
        bool ok = fg == hwnd || GetWindow(fg, GW_OWNER) == hwnd || GetAncestor(fg, GA_ROOTOWNER) == hwnd;
        return new Dictionary<string, object> {
            { "ok", true },
            { "focused", ok },
            { "foreground_hwnd", fg.ToInt64() },
            { "foreground_pid", (long)fgPid },
            { "title", ReadTitle(hwnd) }
        };
    }

    public static Dictionary<string, object> CheckForeground(long hwndVal, long targetPid) {
        var hwnd = new IntPtr(hwndVal);
        bool alive = hwnd != IntPtr.Zero && IsWindow(hwnd);
        IntPtr fg = GetForegroundWindow();
        uint fgPid = 0;
        if (fg != IntPtr.Zero) GetWindowThreadProcessId(fg, out fgPid);
        bool inFg = alive && fg != IntPtr.Zero && (
            fg == hwnd ||
            GetWindow(fg, GW_OWNER) == hwnd ||
            GetAncestor(fg, GA_ROOTOWNER) == hwnd ||
            (targetPid > 0 && (long)fgPid == targetPid)
        );
        return new Dictionary<string, object> {
            { "ok", true },
            { "alive", alive },
            { "in_foreground", inFg },
            { "foreground_hwnd", fg.ToInt64() },
            { "foreground_pid", (long)fgPid },
            { "title", alive ? ReadTitle(hwnd) : "" }
        };
    }
}
"@

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
    if (-not $line.Trim()) { continue }
    try {
        $req = $line | ConvertFrom-Json
        $op = [string]$req.op
        if ($op -eq "quit") {
            [Console]::Out.WriteLine('{"ok":true}')
            [Console]::Out.Flush()
            break
        } elseif ($op -eq "list") {
            $arr = [A11yWin32Bridge]::ListWindows().ToArray()
            $payload = @{ ok = $true; windows = [object[]]$arr }
            [Console]::Out.WriteLine(($payload | ConvertTo-Json -Compress -Depth 4))
        } elseif ($op -eq "focus") {
            $res = [A11yWin32Bridge]::FocusWindow([long]$req.hwnd, [bool]$req.maximize)
            [Console]::Out.WriteLine(($res | ConvertTo-Json -Compress -Depth 4))
        } elseif ($op -eq "check") {
            $res = [A11yWin32Bridge]::CheckForeground([long]$req.hwnd, [long]$req.pid)
            [Console]::Out.WriteLine(($res | ConvertTo-Json -Compress -Depth 4))
        } else {
            $err = @{ ok = $false; erro = "operacao desconhecida: $op" }
            [Console]::Out.WriteLine(($err | ConvertTo-Json -Compress))
        }
    } catch {
        $err = @{ ok = $false; erro = $_.Exception.Message }
        [Console]::Out.WriteLine(($err | ConvertTo-Json -Compress))
    }
    [Console]::Out.Flush()
}
`;

export function criarPonteWin32({ spawnFn = spawn, timeoutMs = 15000 } = {}) {
  if (process.platform !== "win32") {
    throw new Error("A ponte Win32 do agente de aplicativos so funciona no Windows (dentro da VM).");
  }

  let proc = null;
  let buffer = "";
  const waiters = [];
  let pronta = null;
  let fechada = false;

  const rejeitarTodos = (erro) => {
    while (waiters.length > 0) {
      const w = waiters.shift();
      clearTimeout(w.timer);
      w.reject(erro);
    }
  };

  const garantirAtiva = async () => {
    if (fechada) throw new Error("Ponte Win32 ja foi encerrada.");
    if (pronta) return pronta;
    pronta = new Promise((resolve, reject) => {
      const child = spawnFn(
        "powershell.exe",
        ["-NoProfile", "-NonInteractive", "-Command", "-"],
        { stdio: ["pipe", "pipe", "pipe"], windowsHide: true },
      );
      proc = child;
      let errText = "";
      let settled = false;
      const bootTimer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error(`Ponte Win32 nao respondeu ao iniciar.${errText ? " " + errText.slice(0, 300) : ""}`));
        }
      }, timeoutMs);
      bootTimer.unref?.();

      child.stderr.on("data", (chunk) => {
        errText += chunk.toString("utf8");
      });

      child.stdout.on("data", (chunk) => {
        buffer += chunk.toString("utf8");
        while (true) {
          const nl = buffer.indexOf("\n");
          if (nl === -1) break;
          const line = buffer.slice(0, nl).trim();
          buffer = buffer.slice(nl + 1);
          if (!line) continue;
          let parsed;
          try {
            parsed = JSON.parse(line);
          } catch (e) {
            if (!settled) {
              settled = true;
              clearTimeout(bootTimer);
              reject(new Error(`Resposta invalida da ponte Win32: ${e.message}`));
            } else if (waiters.length > 0) {
              const w = waiters.shift();
              clearTimeout(w.timer);
              w.reject(new Error(`Resposta invalida da ponte Win32: ${e.message}`));
            }
            continue;
          }
          if (!settled) {
            settled = true;
            clearTimeout(bootTimer);
            resolve();
            continue;
          }
          const w = waiters.shift();
          if (w) {
            clearTimeout(w.timer);
            w.resolve(parsed);
          }
        }
      });

      child.on("error", (err) => {
        if (!settled) {
          settled = true;
          clearTimeout(bootTimer);
          reject(err);
        }
        rejeitarTodos(err);
      });

      child.on("exit", (code) => {
        proc = null;
        pronta = null;
        const msg = `Ponte Win32 encerrou (codigo ${code ?? "desconhecido"}).${errText ? " " + errText.slice(0, 300) : ""}`;
        const err = new Error(msg);
        if (!settled) {
          settled = true;
          clearTimeout(bootTimer);
          reject(err);
        }
        rejeitarTodos(err);
      });

      child.stdin.write(PS_BRIDGE_SCRIPT + "\n", "utf8");
    });
    return pronta;
  };

  let fila = Promise.resolve();
  const chamar = (payload) => {
    const run = async () => {
      await garantirAtiva();
      if (!proc || !proc.stdin.writable) throw new Error("Canal da ponte Win32 indisponivel.");
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          const idx = waiters.indexOf(waiter);
          if (idx >= 0) waiters.splice(idx, 1);
          reject(new Error(`Timeout na ponte Win32 para operacao '${payload.op}'.`));
        }, timeoutMs);
        timer.unref?.();
        const waiter = { resolve, reject, timer };
        waiters.push(waiter);
        proc.stdin.write(JSON.stringify(payload) + "\n", "utf8");
      });
    };
    const next = fila.then(run, run);
    fila = next.catch(() => {});
    return next;
  };

  return {
    async listWindows() {
      const r = await chamar({ op: "list" });
      if (!r?.ok) throw new Error(r?.erro ?? "Falha ao listar janelas na VM.");
      return Array.isArray(r.windows) ? r.windows : [];
    },
    async focusWindow(hwnd, { maximize = false } = {}) {
      const r = await chamar({ op: "focus", hwnd: Number(hwnd), maximize: Boolean(maximize) });
      if (!r?.ok) throw new Error(r?.erro ?? "Nao foi possivel focar a janela na VM.");
      return r;
    },
    async checkForeground(hwnd, pid = 0) {
      const r = await chamar({ op: "check", hwnd: Number(hwnd), pid: Number(pid || 0) });
      if (!r?.ok) throw new Error(r?.erro ?? "Falha ao verificar primeiro plano na VM.");
      return r;
    },
    async fechar() {
      fechada = true;
      const current = proc;
      proc = null;
      pronta = null;
      if (!current) return;
      try {
        if (current.stdin.writable) current.stdin.write('{"op":"quit"}\n', "utf8");
        current.stdin.end();
      } catch {
        /* melhor esforco */
      }
      setTimeout(() => {
        try {
          if (current.exitCode === null) current.kill();
        } catch {
          /* ja encerrou */
        }
      }, 250).unref?.();
    },
  };
}
