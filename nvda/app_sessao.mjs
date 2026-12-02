// Sessao do NVDA dentro da VM Windows para testar aplicativos desktop (Electron, Python, Win32, WPF, etc.).
// Cada passo protege o foco (guarda de janela em primeiro plano) e devolve a fala real do NVDA da VM sem interferir na maquina do usuario.
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { esperarFalaAssentar } from "./focus.mjs";
import { executarTeclaNvda, settingsDeSilencio } from "./walk.mjs";
import { criarPonteWin32 } from "./win32_bridge.mjs";

const execFileAsync = promisify(execFile);

export const LIMITE_POR_CHAMADA = 500;
export const PADRAO_POR_CHAMADA = 100;
export const REPETICOES_PARA_FIM = 2;
export const ACOES_APP = ["tab", "tecla", "ler", "esperar", "modo", "focar", "estado", "ativar", "digitar"];
export const CONSOLE_APPS = new Set([
  "conhost.exe",
  "cmd.exe",
  "powershell.exe",
  "pwsh.exe",
  "windowsterminal.exe",
  "nvda.exe",
]);

const ATALHOS_DESKTOP_NVDA = {
  "nvda+tab": "reportFocus",
  "insert+tab": "reportFocus",
  "ins+tab": "reportFocus",
  reportfocus: "reportFocus",
  "nvda+t": "reportTitle",
  "insert+t": "reportTitle",
  "ins+t": "reportTitle",
  reporttitle: "reportTitle",
  "nvda+b": "readWindow",
  "insert+b": "readWindow",
  "ins+b": "readWindow",
  readwindow: "readWindow",
};

const MODIFICADORES_BLOQUEADOS = new Set(["win", "windows", "meta", "super", "cmd"]);
const SHELL_META_RE = /[&|;<>\r\n\0`$]/;

export function validarTeclaApp(tecla) {
  const limpa = typeof tecla === "string" ? tecla.trim() : "";
  if (!limpa || limpa.length > 40) throw new Error("tecla deve ser um texto de 1 a 40 caracteres");
  const partes = limpa.split("+").map((p) => p.trim().toLowerCase()).filter(Boolean);
  if (partes.length === 0) throw new Error(`tecla invalida: ${tecla}`);
  const mods = partes.slice(0, -1);
  const base = partes[partes.length - 1];
  for (const m of mods) {
    if (MODIFICADORES_BLOQUEADOS.has(m)) {
      throw new Error(`teclas Win/Meta sao bloqueadas por seguranca: ${tecla}`);
    }
  }
  const modSet = new Set(mods.map((m) => (m === "ctrl" ? "control" : m)));
  if (modSet.size === 1 && modSet.has("alt") && ["f4", "tab", "escape", "esc"].includes(base)) {
    throw new Error(`atalho de sistema bloqueado por seguranca: ${tecla}`);
  }
  if (modSet.size === 2 && modSet.has("control") && modSet.has("alt") && ["delete", "del"].includes(base)) {
    throw new Error("atalho de sistema bloqueado por seguranca");
  }
  if (
    ((modSet.size === 1 && modSet.has("control")) || (modSet.size === 2 && modSet.has("control") && modSet.has("shift"))) &&
    ["escape", "esc"].includes(base)
  ) {
    throw new Error(`atalho de sistema bloqueado por seguranca: ${tecla}`);
  }
  return limpa;
}

export function validarPedidoAbrirApp(entrada, silencioPadrao = "volume") {
  if (!entrada || typeof entrada !== "object" || Array.isArray(entrada)) {
    throw new Error("pedido para abrir aplicativo deve ser um objeto");
  }
  const window_title = typeof entrada.window_title === "string" ? entrada.window_title.trim() : "";
  const app_name = typeof entrada.app_name === "string" ? entrada.app_name.trim() : "";
  const hwnd = entrada.hwnd === undefined || entrada.hwnd === null || entrada.hwnd === 0 ? 0 : Number(entrada.hwnd);
  if (hwnd !== 0 && (!Number.isInteger(hwnd) || hwnd < 0)) {
    throw new Error("hwnd deve ser um inteiro positivo");
  }
  if (window_title.length > 200 || app_name.length > 200) {
    throw new Error("window_title e app_name devem ter no maximo 200 caracteres");
  }

  const command = typeof entrada.command === "string" ? entrada.command.trim() : "";
  let args = [];
  let cwd = "";
  if (command) {
    if (command.length > 300 || SHELL_META_RE.test(command)) {
      throw new Error("command invalido (max 300 caracteres, sem metacaracteres de shell ou quebras de linha)");
    }
    if (entrada.args !== undefined && entrada.args !== null) {
      if (!Array.isArray(entrada.args) || entrada.args.length > 30) {
        throw new Error("args deve ser uma lista com ate 30 strings");
      }
      args = entrada.args.map((item) => {
        if (typeof item !== "string" || item.length > 500 || /[\r\n\0]/.test(item)) {
          throw new Error("cada argumento em args deve ser texto de ate 500 caracteres sem quebras de linha");
        }
        return item;
      });
    }
    if (entrada.cwd !== undefined && entrada.cwd !== null) {
      cwd = String(entrada.cwd).trim();
      if (cwd.length > 400 || /[\r\n\0]/.test(cwd)) {
        throw new Error("cwd invalido (max 400 caracteres, sem quebras de linha)");
      }
    }
  } else if (!window_title && !app_name && !hwnd) {
    throw new Error("informe window_title, app_name, hwnd ou command para abrir o aplicativo na VM");
  }

  const silencio = entrada.silencio === undefined ? silencioPadrao : entrada.silencio;
  settingsDeSilencio(silencio);
  return { window_title, app_name, hwnd, command, args, cwd, silencio };
}

export function validarComandoApp(c) {
  if (!c || typeof c !== "object" || Array.isArray(c)) throw new Error("comando deve ser um objeto");
  if (!ACOES_APP.includes(c.acao)) throw new Error(`acao invalida para app: use ${ACOES_APP.join(", ")}`);
  const comando = { acao: c.acao };
  if (c.acao === "tab") comando.reverso = Boolean(c.reverso);
  if (c.acao === "tab" || c.acao === "tecla") {
    comando.repetir = c.repetir ?? 1;
    if (!Number.isInteger(comando.repetir) || comando.repetir < 1 || comando.repetir > LIMITE_POR_CHAMADA) {
      throw new Error(`repetir deve ser um inteiro de 1 a ${LIMITE_POR_CHAMADA}`);
    }
    comando.ate_fim = Boolean(c.ate_fim);
    if (comando.ate_fim) {
      comando.maximo = c.maximo ?? PADRAO_POR_CHAMADA;
      if (!Number.isInteger(comando.maximo) || comando.maximo < 1 || comando.maximo > LIMITE_POR_CHAMADA) {
        throw new Error(`maximo deve ser um inteiro de 1 a ${LIMITE_POR_CHAMADA}`);
      }
    }
  }
  if (c.acao === "tecla") {
    comando.tecla = validarTeclaApp(c.tecla);
  }
  if (c.acao === "esperar") {
    comando.tempo_ms = c.tempo_ms ?? 1000;
    if (!Number.isInteger(comando.tempo_ms) || comando.tempo_ms < 50 || comando.tempo_ms > 30000) {
      throw new Error("tempo_ms deve ser um inteiro de 50 a 30000");
    }
  }
  if (c.acao === "modo") {
    const modoBruto = String(c.modo ?? "alternar").trim().toLowerCase();
    const mapa = {
      navegacao: "navegacao",
      "navegação": "navegacao",
      browse: "navegacao",
      foco: "foco",
      focus: "foco",
      alternar: "alternar",
      toggle: "alternar",
    };
    if (!mapa[modoBruto]) throw new Error('modo invalido: use "navegacao", "foco" ou "alternar"');
    comando.modo = mapa[modoBruto];
  }
  if (c.acao === "ativar" || c.acao === "digitar") {
    if (c.autorizado !== true) {
      throw new Error(`${c.acao} altera o estado do aplicativo e exige autorizado=true (pergunte antes a quem pediu o teste)`);
    }
    comando.autorizado = true;
  }
  if (c.acao === "digitar") {
    if (typeof c.texto !== "string" || !c.texto || c.texto.length > 200) {
      throw new Error("texto deve ter de 1 a 200 caracteres");
    }
    comando.texto = c.texto;
  }
  return comando;
}

export async function executarTeclaApp(nvda, tecla) {
  const limpa = String(tecla).trim().toLowerCase();
  const cmdDesktop = ATALHOS_DESKTOP_NVDA[limpa];
  if (cmdDesktop && nvda.keyboardCommands?.[cmdDesktop] && typeof nvda.perform === "function") {
    await nvda.perform(nvda.keyboardCommands[cmdDesktop]);
    return;
  }
  await executarTeclaNvda(nvda, tecla);
}

function resumirJanela(w) {
  return { hwnd: w.hwnd, app_name: w.app_name, title: w.title, pid: w.pid, minimized: Boolean(w.minimized) };
}

export function encontrarJanelaApp(janelas, { window_title = "", app_name = "", hwnd = 0, ignorarHwnds = null } = {}) {
  const uteis = (janelas ?? []).filter(
    (w) =>
      w &&
      w.title &&
      String(w.title).trim() &&
      String(w.app_name ?? "").toLowerCase() !== "nvda.exe" &&
      (!ignorarHwnds || !ignorarHwnds.has(w.hwnd)),
  );
  if (hwnd > 0) {
    const achada = uteis.find((w) => Number(w.hwnd) === Number(hwnd));
    if (!achada) {
      throw new Error(`Janela hwnd=${hwnd} nao encontrada na VM. Disponiveis: ${JSON.stringify(uteis.slice(0, 15).map(resumirJanela))}`);
    }
    return achada;
  }

  const titleQ = window_title.trim().toLowerCase();
  const appQ = app_name.trim().toLowerCase();
  if (!titleQ && !appQ) {
    if (uteis.length === 1) return uteis[0];
    throw new Error(
      `Informe window_title, app_name ou hwnd para escolher o aplicativo na VM. Janelas visiveis: ${JSON.stringify(uteis.slice(0, 15).map(resumirJanela))}`,
    );
  }

  const matches = uteis.filter((w) => {
    const an = String(w.app_name ?? "").toLowerCase();
    const stem = an.endsWith(".exe") ? an.slice(0, -4) : an;
    const appOk = !appQ || an.includes(appQ) || stem === appQ;
    const titleOk = !titleQ || String(w.title).toLowerCase().includes(titleQ);
    return appOk && titleOk;
  });

  if (matches.length === 0) {
    throw new Error(
      `Nenhuma janela encontrada na VM para window_title=${JSON.stringify(window_title)}, app_name=${JSON.stringify(app_name)}. ` +
        `Disponiveis: ${JSON.stringify(uteis.slice(0, 15).map(resumirJanela))}`,
    );
  }
  if (matches.length > 1 && titleQ) {
    const exatas = matches.filter((w) => String(w.title).trim().toLowerCase() === titleQ);
    if (exatas.length === 1) return exatas[0];
  }
  if (matches.length > 1) {
    throw new Error(
      `Mais de uma janela corresponde ao filtro na VM (${matches.length} opcoes); informe hwnd ou um window_title mais especifico: ` +
        JSON.stringify(matches.slice(0, 15).map(resumirJanela)),
    );
  }
  return matches[0];
}

async function resolverComandoWindows(command) {
  if (process.platform !== "win32" || command.includes("\\") || command.includes("/")) {
    return command;
  }
  try {
    const { stdout } = await execFileAsync("where.exe", [command], { timeout: 3000, windowsHide: true });
    const linhas = stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const exe = linhas.find((p) => p.toLowerCase().endsWith(".exe"));
    if (exe) return exe;
    return linhas[0] ?? command;
  } catch {
    return command;
  }
}

async function spawnPadrao(command, args, cwd) {
  const resolvido = await resolverComandoWindows(command);
  const ehScriptCmd = /\.(cmd|bat)$/i.test(resolvido);
  if (ehScriptCmd) {
    for (const a of args) {
      if (SHELL_META_RE.test(a)) throw new Error("argumento com metacaracteres nao permitido para .cmd/.bat");
    }
    return spawn("cmd.exe", ["/d", "/s", "/c", resolvido, ...args], {
      cwd: cwd || undefined,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: false,
    });
  }
  return spawn(resolvido, args, {
    cwd: cwd || undefined,
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: false,
  });
}

async function encerrarArvorePadrao(pid) {
  if (!pid) return;
  if (process.platform === "win32") {
    await execFileAsync("taskkill", ["/PID", String(pid), "/T", "/F"], { timeout: 5000, windowsHide: true }).catch(() => {});
  } else {
    try {
      process.kill(pid);
    } catch {
      /* ja encerrou */
    }
  }
}

export async function lancarAplicativo(pedido, win32, deps = {}) {
  const spawnApp = deps.spawnApp ?? spawnPadrao;
  const pause = deps.pause ?? ((ms) => new Promise((r) => setTimeout(r, ms)));
  const startupTimeoutMs = deps.startupTimeoutMs ?? 45_000;

  const antes = await win32.listWindows();
  const antesHwnds = new Set(antes.map((w) => Number(w.hwnd)));

  const proc = await spawnApp(pedido.command, pedido.args, pedido.cwd);
  let stderr = "";
  proc.stderr?.on?.("data", (d) => {
    if (stderr.length < 1000) stderr += String(d);
  });
  let saiuAntes = false;
  let exitInfo = "";
  proc.on?.("exit", (code, sig) => {
    saiuAntes = true;
    exitInfo = `codigo=${code ?? "null"} sinal=${sig ?? "null"}`;
  });
  proc.on?.("error", (err) => {
    saiuAntes = true;
    exitInfo = err.message;
  });

  const inicio = Date.now();
  while (Date.now() - inicio < startupTimeoutMs) {
    await pause(200);
    const agora = await win32.listWindows();
    const novas = agora.filter(
      (w) =>
        !antesHwnds.has(Number(w.hwnd)) &&
        w.title &&
        String(w.title).trim() &&
        !CONSOLE_APPS.has(String(w.app_name ?? "").toLowerCase()),
    );
    const filtradas = novas.filter((w) => {
      const tOk = !pedido.window_title || String(w.title).toLowerCase().includes(pedido.window_title.toLowerCase());
      const aOk = !pedido.app_name || String(w.app_name ?? "").toLowerCase().includes(pedido.app_name.toLowerCase());
      return tOk && aOk;
    });
    if (filtradas.length === 1) {
      return { proc, janela: filtradas[0] };
    }
    if (filtradas.length > 1) {
      const porPid = proc.pid ? filtradas.find((w) => Number(w.pid) === Number(proc.pid)) : null;
      return { proc, janela: porPid ?? filtradas[0] };
    }
    if (saiuAntes) {
      throw new Error(
        `O comando '${pedido.command}' encerrou antes de abrir janela na VM (${exitInfo}).${stderr ? " stderr: " + stderr.trim() : ""}`,
      );
    }
  }
  await (deps.encerrarProcesso ?? encerrarArvorePadrao)(proc.pid);
  throw new Error(`Tempo esgotado aguardando '${pedido.command}' abrir uma janela visivel na VM.`);
}

async function falasDoPasso(nvda, pause) {
  await esperarFalaAssentar(nvda, pause);
  const frases = await nvda.spokenPhraseLog();
  await nvda.clearSpokenPhraseLog();
  return frases.filter(Boolean);
}

export async function abrirSessaoApp(pedidoBruto = {}, deps = {}) {
  const pedido = validarPedidoAbrirApp(pedidoBruto, deps.silencioPadrao ?? "volume");
  const settings = settingsDeSilencio(pedido.silencio);
  const { nvda, pause } = deps;
  const win32 = deps.win32 ?? criarPonteWin32();
  const encapsulada = !deps.win32;
  const encerrarProcesso = deps.encerrarProcesso ?? encerrarArvorePadrao;

  let procLancado = null;
  let nvdaLigado = false;

  try {
    let alvo;
    if (pedido.command) {
      const lancamento = await lancarAplicativo(pedido, win32, deps);
      procLancado = lancamento.proc;
      alvo = lancamento.janela;
    } else {
      const janelas = await win32.listWindows();
      alvo = encontrarJanelaApp(janelas, pedido);
    }

    await nvda.start({ capture: true, ...(settings ? { settings } : {}) });
    nvdaLigado = true;
    await pause(1500);
    await nvda.clearSpokenPhraseLog();

    const focoRes = await win32.focusWindow(alvo.hwnd, { maximize: false });
    if (!focoRes.focused) {
      throw new Error(`Nao foi possivel colocar '${alvo.title}' (${alvo.app_name}) em primeiro plano na VM.`);
    }
    const falasIniciais = await falasDoPasso(nvda, pause);

    const exigirFoco = async () => {
      const st = await win32.checkForeground(alvo.hwnd, alvo.pid);
      if (!st.alive) {
        throw new Error(`A janela '${alvo.title}' foi fechada na VM durante o teste.`);
      }
      if (!st.in_foreground) {
        throw new Error(
          `O foco saiu da janela '${alvo.title}' na VM; comando interrompido para nao enviar teclas a outro aplicativo.`,
        );
      }
      return st;
    };

    const repetir = async (comando, aoAvancar, enviar) => {
      const total = comando.ate_fim ? comando.maximo : comando.repetir;
      const passos = [];
      let anterior = null;
      let iguais = 0;
      let parouPor = "quantidade";
      for (let i = 1; i <= total; i++) {
        await exigirFoco();
        await enviar();
        const linhas = await falasDoPasso(nvda, pause);
        await exigirFoco();
        const fala = linhas.join(" | ") || "(nada falado)";
        iguais = anterior !== null && fala === anterior ? iguais + 1 : 0;
        const repetiu = iguais >= REPETICOES_PARA_FIM;
        passos.push({ passo: i, fala, linhas });
        aoAvancar(1);
        if (comando.ate_fim && repetiu) {
          parouPor = "repetiu";
          break;
        }
        anterior = fala;
        if (i === total) parouPor = comando.ate_fim ? "maximo" : "quantidade";
      }
      return {
        passos,
        parou_por: parouPor,
        continua: parouPor === "maximo",
        janela_alvo: alvo.title,
        app_name: alvo.app_name,
        hwnd: alvo.hwnd,
      };
    };

    const baseInfo = () => ({
      janela_alvo: alvo.title,
      app_name: alvo.app_name,
      hwnd: alvo.hwnd,
      pid: alvo.pid,
      lancado: Boolean(procLancado),
    });

    return {
      info: {
        ...baseInfo(),
        falas_iniciais: falasIniciais,
        fala: falasIniciais.join(" | ") || "(sem anuncio ao focar a janela)",
      },
      async executar(entrada, aoAvancar = () => {}) {
        const c = validarComandoApp(entrada);
        if (c.acao === "estado") {
          const st = await win32.checkForeground(alvo.hwnd, alvo.pid);
          return {
            aberta: true,
            ...baseInfo(),
            janela_viva: Boolean(st.alive),
            em_primeiro_plano: Boolean(st.in_foreground),
            titulo_atual: st.title || alvo.title,
          };
        }
        if (c.acao === "focar") {
          await nvda.clearSpokenPhraseLog();
          const res = await win32.focusWindow(alvo.hwnd, { maximize: false });
          if (!res.focused) throw new Error(`Nao foi possivel refocar '${alvo.title}' na VM.`);
          const linhas = await falasDoPasso(nvda, pause);
          return {
            ok: true,
            ...baseInfo(),
            falas: linhas,
            fala: linhas.join(" | ") || "(sem novo anuncio ao refocar)",
          };
        }
        if (c.acao === "ler") {
          const raw = await nvda.spokenPhraseLog();
          await nvda.clearSpokenPhraseLog();
          const linhas = raw.filter(Boolean);
          return {
            ...baseInfo(),
            falas: linhas,
            fala: linhas.join(" | ") || "(nada novo falado)",
          };
        }
        if (c.acao === "esperar") {
          await pause(c.tempo_ms);
          const linhas = await falasDoPasso(nvda, pause);
          return {
            ...baseInfo(),
            tempo_esperado_ms: c.tempo_ms,
            falas: linhas,
            fala: linhas.join(" | ") || "(nada falado)",
          };
        }
        if (c.acao === "tab") {
          return repetir(c, aoAvancar, () => nvda.press(c.reverso ? "Shift+Tab" : "Tab"));
        }
        if (c.acao === "tecla") {
          return repetir(c, aoAvancar, () => executarTeclaApp(nvda, c.tecla));
        }
        if (c.acao === "modo") {
          await exigirFoco();
          if (c.modo === "navegacao" && nvda.keyboardCommands?.exitFocusMode && typeof nvda.perform === "function") {
            await nvda.perform(nvda.keyboardCommands.exitFocusMode);
          } else if (nvda.keyboardCommands?.toggleBetweenBrowseAndFocusMode && typeof nvda.perform === "function") {
            await nvda.perform(nvda.keyboardCommands.toggleBetweenBrowseAndFocusMode);
          } else {
            await nvda.press(c.modo === "navegacao" ? "Escape" : "Enter");
          }
          const linhas = await falasDoPasso(nvda, pause);
          await exigirFoco();
          return { ...baseInfo(), modo: c.modo, falas: linhas, fala: linhas.join(" | ") || "(nada falado)" };
        }
        if (c.acao === "ativar") {
          await exigirFoco();
          await nvda.act();
          const linhas = await falasDoPasso(nvda, pause);
          return { ...baseInfo(), falas: linhas, fala: linhas.join(" | ") || "(nada falado)" };
        }
        if (c.acao === "digitar") {
          await exigirFoco();
          await nvda.type(c.texto);
          const linhas = await falasDoPasso(nvda, pause);
          return { ...baseInfo(), falas: linhas, fala: linhas.join(" | ") || "(nada falado)" };
        }
        throw new Error(`acao nao tratada: ${c.acao}`);
      },
      async fechar() {
        let erro = null;
        if (nvdaLigado) {
          try {
            await nvda.stop();
          } catch (e) {
            erro = String(e?.message ?? e);
          }
          nvdaLigado = false;
        }
        const encerrouApp = Boolean(procLancado?.pid);
        if (procLancado?.pid) {
          await encerrarProcesso(procLancado.pid);
          procLancado = null;
        }
        if (encapsulada) {
          await win32.fechar();
        }
        return { fechada: true, aplicativo_encerrado: encerrouApp, erroAoParar: erro };
      },
    };
  } catch (e) {
    if (nvdaLigado) {
      try {
        await nvda.stop();
      } catch {
        /* melhor esforco */
      }
    }
    if (procLancado?.pid) {
      await encerrarProcesso(procLancado.pid);
    }
    if (encapsulada) {
      await win32.fechar();
    }
    throw e;
  }
}
