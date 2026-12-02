// Agente com um NVDA SIMULADO, so para o teste automatico provar o contrato entre o MCP (Python) e o agente (Node).
// Nao liga o NVDA, nao abre navegador. Imprime "PORTA <n>" quando pronto.
import { validarComandoApp, validarPedidoAbrirApp } from "../app_sessao.mjs";
import { validarComando } from "../sessao.mjs";
import { ATALHOS_NAVEGACAO } from "../walk.mjs";
import { criarServidor } from "./agent.mjs";

const token = process.env.NVDA_AGENT_TOKEN;
const JANELAS_SIMULADAS = [
  { hwnd: 5001, pid: 7100, app_name: "LuminaAI.exe", class_name: "Chrome_WidgetWin_1", title: "Lumina AI", minimized: false },
  { hwnd: 5002, pid: 7200, app_name: "python.exe", class_name: "TkTopLevel", title: "Meu App Python", minimized: false },
];

const servidor = criarServidor({
  token,
  validarComando,
  validarComandoApp,
  listarJanelasApp: async () => JANELAS_SIMULADAS,
  abrirSessaoApp: async (pedidoBruto) => {
    const p = validarPedidoAbrirApp(pedidoBruto);
    const alvo = p.command
      ? { hwnd: 5099, pid: 7900, app_name: "python.exe", title: p.window_title || "App Lancado", lancado: true }
      : (JANELAS_SIMULADAS.find((w) => w.hwnd === p.hwnd || (p.window_title && w.title.toLowerCase().includes(p.window_title.toLowerCase())) || (p.app_name && w.app_name.toLowerCase().includes(p.app_name.toLowerCase())))
          ?? JANELAS_SIMULADAS[0]);
    let passo = 0;
    return {
      info: {
        janela_alvo: alvo.title,
        app_name: alvo.app_name,
        hwnd: alvo.hwnd,
        pid: alvo.pid,
        lancado: Boolean(p.command),
        falas_iniciais: [`${alvo.title} janela`],
        fala: `${alvo.title} janela`,
      },
      executar: async (entrada, aoAvancar) => {
        const c = validarComandoApp(entrada);
        const base = { janela_alvo: alvo.title, app_name: alvo.app_name, hwnd: alvo.hwnd };
        if (c.acao === "estado") {
          return { aberta: true, ...base, pid: alvo.pid, lancado: Boolean(p.command), janela_viva: true, em_primeiro_plano: true, titulo_atual: alvo.title };
        }
        if (c.acao === "focar") return { ok: true, ...base, falas: [`${alvo.title} focado`], fala: `${alvo.title} focado` };
        if (c.acao === "ler") return { ...base, falas: [`leitura atual em ${alvo.title}`], fala: `leitura atual em ${alvo.title}` };
        if (c.acao === "esperar") return { ...base, tempo_esperado_ms: c.tempo_ms, falas: ["aviso do app na VM"], fala: "aviso do app na VM" };
        if (c.acao === "modo") return { ...base, modo: c.modo, falas: [`modo ${c.modo}`], fala: `modo ${c.modo}` };
        if (c.acao === "ativar") return { ...base, falas: ["acao confirmada"], fala: "acao confirmada" };
        if (c.acao === "digitar") return { ...base, falas: [`digitado ${c.texto}`], fala: `digitado ${c.texto}` };
        const passos = [];
        let parou = "quantidade";
        const total = c.ate_fim ? c.maximo : c.repetir;
        for (let i = 1; i <= total; i++) {
          passo += 1;
          const prefixo = c.acao === "tab" ? (c.reverso ? "Shift+Tab" : "Tab") : c.tecla;
          const fala = passo > 4 ? `${prefixo} fim` : `${prefixo} item ${passo}`;
          passos.push({ passo: i, fala, linhas: [fala] });
          aoAvancar(1);
          if (c.ate_fim && passo > 6) { parou = "repetiu"; break; }
          if (i === total) parou = c.ate_fim ? "maximo" : "quantidade";
        }
        return { ...base, passos, parou_por: parou, continua: parou === "maximo" };
      },
      fechar: async () => ({ fechada: true, aplicativo_encerrado: Boolean(p.command), erroAoParar: null }),
    };
  },
  // pagina simulada com 7 titulos: o comando "tecla H ate_fim" anda por eles e depois "sem proximo titulo"
  abrirSessao: async ({ url }) => {
    let titulo = 0;
    return {
      info: { janela: null, titulo: "simulada" },
      executar: async (entrada, aoAvancar) => {
        const c = validarComando(entrada);
        if (c.acao === "esperar") return { fala: "conteudo dinamico carregado", tempo_esperado_ms: c.tempo_ms, url };
        if (c.acao === "modo") return { fala: `modo alternado para ${c.modo}`, modo: c.modo, url };
        if (c.acao !== "tecla") return { ok: true, url };
        const passos = [];
        let parou = "quantidade";
        const total = c.ate_fim ? c.maximo : c.repetir;
        for (let i = 1; i <= total; i++) {
          titulo += 1;
          const fala = titulo > 7 ? "sem proximo titulo" : `titulo ${titulo}`;
          passos.push({ passo: i, fala });
          aoAvancar(1);
          if (c.ate_fim && titulo > 9) { parou = "repetiu"; break; }
          if (i === total) parou = c.ate_fim ? "maximo" : "quantidade";
        }
        return { passos, parou_por: parou, continua: parou === "maximo", url };
      },
      fechar: async () => ({ fechada: true }),
    };
  },
  executar: async (pedido, aoAvancar) => {
    const resultado = { url: pedido.url, silencio: pedido.silencio, tab: [], leitura: [], atalhos: {}, teclas: [], erro: null };
    let passos = 0;
    for (let i = 1; i <= pedido.tabs; i++) {
      resultado.tab.push({ passo: i, fala: `Tab ${i} em ${new URL(pedido.url).hostname}` });
      passos += 1;
      aoAvancar(passos);
      await new Promise((r) => setTimeout(r, 30));
    }
    for (let i = 1; i <= pedido.leituras; i++) resultado.leitura.push({ passo: i, fala: `item ${i}` });
    for (const [cat, qtd] of Object.entries(pedido.atalhos ?? {})) {
      const tecla = ATALHOS_NAVEGACAO[cat]?.tecla ?? cat;
      resultado.atalhos[cat] = [];
      for (let i = 1; i <= qtd; i++) resultado.atalhos[cat].push({ passo: i, tecla, fala: `${cat} ${i}` });
    }
    for (let i = 0; i < (pedido.teclas ?? []).length; i++) resultado.teclas.push({ passo: i + 1, tecla: pedido.teclas[i], fala: `tecla ${pedido.teclas[i]}` });
    return resultado;
  },
});
servidor.listen(0, "127.0.0.1", () => console.log(`PORTA ${servidor.address().port}`));