"""Sessao de navegador persistente: os "olhos e maos" para testar como usuario.

Divisao de papeis (regra do projeto): o MODELO julga (o que e cada elemento, onde o usuario
travou, o que melhorar); este modulo so (a) executa acoes e (b) devolve FATOS observados.
O harness impoe o que e PERMITIDO por persona - ex.: um usuario de teclado nao tem mouse,
independente do que o modelo "pretende".

Seguranca: so http/https (demais esquemas abortados), downloads recusados, dialogos JS
dispensados e registrados, popups fechados e registrados, uma sessao por vez, expira por
inatividade, nenhum JavaScript arbitrario exposto ao cliente.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

from PIL import Image

from . import audit, color_science, findings
from . import page_scripts as js
from .audit import _launch, validate_url
from .patience import PATIENCE_FACTOR, patient
from .provisioning import check_browser_name, provisioner_for

IDLE_MIN_S = 600  # so o piso; o limite real cresce com o ritmo da conversa (10x o maior intervalo visto)
LONG_LIVED_TYPES = ('eventsource', 'websocket', 'ping', 'beacon')  # nunca terminam por natureza: nao contam como 'trabalhando'
LONG_POLL_FLOOR_S = 30.0  # requisicao em voo por mais que isso E muito mais que as ja concluidas: tratada como long-poll
QUIET_FLOOR_S = 2.0  # quietude minima antes de desistir de esperar um elemento
READY_SLICE_MS = 1000
ACTION_TIMEOUT_MS = 10_000  # so a 1a espera de uma acao; se estourar, repete com 3x e depois 9x
SETTLE_QUIET_MS = 200  # silencio do DOM que caracteriza "assentou"
SETTLE_CAP_MS = 3_000  # so o PISO da espera de mutacoes; requisicoes em andamento sempre sao esperadas
_ID_RE = re.compile(r"e\d+")
_SAFE_CSS_PROP = re.compile(r"^[a-z-]+$")
_ALLOWED_SCHEMES = ("http:", "https:", "data:", "blob:", "about:")
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
_MUTATION_MODES = ("auto", "ask", "allow", "block")
_FORM_GUARD_JS = """(() => {
    if (window.__a11yFormGuardInstalled) return;
    window.__a11yFormGuardInstalled = true;
    const nativeSubmit = HTMLFormElement.prototype.submit;
    window.__a11yFormCounter = 0;
    HTMLFormElement.prototype.submit = function() {
        if (window.__a11yProgrammaticSubmitOnce) {
            window.__a11yProgrammaticSubmitOnce = false;
            return nativeSubmit.call(this);
        }
        const form = this;
        const method = String(form.method || "get").toUpperCase();
        if (["GET", "HEAD", "OPTIONS"].includes(method) || window.__a11yMutationPolicy === "allow") {
            return nativeSubmit.call(form);
        }
        const formId = String(++window.__a11yFormCounter);
        form.dataset.a11yFormId = formId;
        const fields = [...new FormData(form).entries()].map(([name, value]) => ({
            name: String(name),
            length: String(value).length
        }));
        window.__a11yHoldFormSubmit({
            method,
            url: form.action || location.href,
            fields,
            form_id: formId
        });
    };
    document.addEventListener("submit", event => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement)) return;
        const submitter = event.submitter;
        const method = String(submitter?.getAttribute("formmethod") || form.method || "get").toUpperCase();
        if (["GET", "HEAD", "OPTIONS"].includes(method)) return;
        if (window.__a11yMutationPolicy === "allow") return;
        if (window.__a11ySubmitOnce) {
            window.__a11ySubmitOnce = false;
            return;
        }
        event.preventDefault();
        // A pagina so pode tratar o envio quando ele for realmente liberado.
        // Caso contrario um handler pode desabilitar o botao antes do replay.
        event.stopImmediatePropagation();
        const fields = [...new FormData(form).entries()].map(([name, value]) => ({
            name: String(name),
            length: String(value).length
        }));
        if (submitter?.name) {
            fields.push({name: submitter.name, length: String(submitter.value || "").length});
        }
        window.__a11yHoldFormSubmit({
            method,
            url: (submitter?.getAttribute("formaction") && new URL(submitter.getAttribute("formaction"), document.baseURI).href)
                || form.action || location.href,
            fields
        });
    }, true);
})();"""

# Personas: emulacao de navegador + o que o harness PERMITE fazer.
PERSONAS: dict[str, dict[str, Any]] = {
    "default": {"about": "usuario com mouse e visao, sem restricoes"},
    "keyboard": {
        "about": "so teclado: sem mouse; chega aos elementos com Tab/setas (a11y_reach ou a11y_act press)",
        "no_pointer": True,
    },
    "screen_reader": {
        "about": "leitor de tela: sem mouse e sem ver a tela; percebe so a arvore de acessibilidade e o que e anunciado",
        "no_pointer": True,
        "no_visual": True,
    },
    "low_vision": {
        "about": "zoom de 400% (equivale a 320 px CSS de largura): testa reflow e legibilidade",
        "viewport": {"width": 320, "height": 256},
    },
    "mobile_touch": {
        "about": "celular com toque",
        "viewport": {"width": 390, "height": 844},
        "is_mobile": True,
        "has_touch": True,
    },
    "reduced_motion": {"about": "prefere menos movimento", "reduced_motion": "reduce"},
    "forced_colors": {"about": "modo de alto contraste do sistema", "forced_colors": "active"},
}
_POINTER_ACTIONS = {"click", "hover", "focus", "select"}
_KEYBOARD_ACTIONS = {"press", "type", "wait"}


@dataclass
class Coverage:
    """O que ESTA sessao ja viu e provou (fatos de cobertura, sem opiniao)."""

    described: set[str] = field(default_factory=set)  # ids listados pelo dossie
    probed: set[str] = field(default_factory=set)  # ids sobre os quais se agiu / que se mediu
    discovered_total: int = 0
    page_map: bool = False
    frames_mapped: int = 0
    design_measured: bool = False
    stress_kinds: set[str] = field(default_factory=set)
    probes: set[str] = field(default_factory=set)  # sondas de comportamento ja executadas (tab_walk, dialog, tabs...)
    urls: set[str] = field(default_factory=set)
    actions: int = 0
    delegated: list[dict[str, Any]] = field(default_factory=list)  # acoes que a pagina trata em ancestrais (alvo real desconhecido)


LABEL_LIMIT = 100


def shorten_label(text: str, limit: int = LABEL_LIMIT) -> str:
    """Rotulo curto de um elemento sem nome proprio (paragrafo, por exemplo): texto ate o limite, cortado na ultima palavra inteira e marcado com reticencias."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if not text[limit].isspace():
        cut = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return cut.rstrip(" ,;:(-") + "…"


def is_local_dev(url: str | None) -> bool:
    """Site de desenvolvimento local (localhost, 127.0.0.1, ::1, *.localhost, *.test) ou HTML passado direto."""
    if not url:
        return True
    host = (urlparse(url.strip()).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith((".localhost", ".test"))


def effective_policy(mode: str, url: str | None) -> str:
    """auto: site local = allow (aprovacao desligada); site real = ask (aprovacao ligada: pede antes)."""
    if mode == "auto":
        return "allow" if is_local_dev(url) else "ask"
    return mode


def _form_guard_script(policy: str) -> str:
    return f"window.__a11yMutationPolicy = {json.dumps(policy)};\n{_FORM_GUARD_JS}"


def payload_summary(method: str, url: str, post_data: str | None, content_type: str, navigation: bool) -> dict[str, Any]:
    """O QUE a requisicao mudaria, sem vazar valores: nomes dos campos e tamanhos, nunca o conteudo (pode ter senha)."""
    fields: list[str] = []
    ctype = (content_type or "").lower()
    if post_data:
        if "json" in ctype:
            try:
                data = json.loads(post_data)
                fields = [f"{k} ({len(str(v))} caracteres)" for k, v in (data.items() if isinstance(data, dict) else [])]
            except ValueError:
                fields = [f"corpo JSON ilegivel ({len(post_data)} caracteres)"]
        elif "x-www-form-urlencoded" in ctype:
            fields = [f"{k} ({len(v[0]) if v else 0} caracteres)" for k, v in parse_qs(post_data, keep_blank_values=True).items()]
        else:
            fields = [f"corpo de {len(post_data)} caracteres"]
    return {"method": method.upper(), "url": url[:120], "kind": "envio de formulario" if navigation else "chamada da pagina", "fields": fields[:20]}


class SessionError(Exception):
    """Erro esperado de uso da sessao (mensagem para o cliente)."""


def _key_of(lines: list[str]) -> Counter[str]:
    return Counter(line.rstrip() for line in lines)


def tree_diff(before: list[str], after: list[str], cap: int = 0) -> dict[str, list[str]]:
    """Linhas da arvore de acessibilidade que sumiram/apareceram (fato objetivo)."""
    b, a = _key_of(before), _key_of(after)
    removed = list((b - a).elements())
    added = list((a - b).elements())
    if cap > 0:
        removed, added = removed[:cap], added[:cap]
    return {"removed": removed, "added": added}


class Session:
    def __init__(self) -> None:
        self.pw: Any = None
        self.browser: Any = None
        self.context: Any = None
        self.page: Any = None
        self.persona = "default"
        self.cdp: Any = None  # so no Chromium; Firefox/WebKit usam a descoberta por DOM + aria snapshot
        self.browser_name = "chromium"
        self.coverage = Coverage()
        self.mutation_policy = "allow"  # allow | ask | block (resolvido no open)
        self.mutation_mode = "auto"
        self.blocked: list[str] = []
        self.pending: dict[str, dict[str, Any]] = {}  # pedidos de aprovacao retidos
        self._approval_seq = 0
        self._allow_once: set[tuple[str, str]] = set()  # (metodo, url) aprovados: passam UMA vez
        self._last: dict[str, Any] = {}  # ultima acao da pessoa (para refazer apos aprovar uma navegacao)
        self.stop_requested = False  # pedido de cancelamento de uma operacao longa em andamento (a11y_close)
        self._inflight: set[Any] = set()  # requisicoes em andamento (sinal de que a pagina ainda esta reagindo)
        self._req_t0: dict[Any, float] = {}
        self._req_durations: list[float] = []  # quanto o site demorou para responder: adapta as esperas
        self._req_count = 0
        self._max_gap = 0.0  # maior intervalo entre chamadas da conversa
        self._frame_of: dict[str, int] = {}  # id do dossie -> indice do frame que o contem (Playwright)
        self._ids: dict[int, str] = {}  # backendNodeId -> id estavel (eN) entre chamadas do dossie
        self.last_used = time.monotonic()
        self.lock = asyncio.Lock()
        self.dialogs: list[str] = []
        self.popups: list[str] = []
        self.console_errors: list[str] = []
        self.trace: list[dict[str, Any]] = []  # rastro ordenado do que foi feito e do que aconteceu (evidencia dos achados)
        self.findings: list[dict[str, Any]] = []  # achados registrados por quem opera a sessao (a11y_finding)
        self.elements_seen: dict[str, dict[str, Any]] = {}  # id do dossie -> {descriptor, brief}
        self._live_seen = 0
        self._console_seen = 0
        self._watchdog: asyncio.Task[None] | None = None
        self.patches: list[dict[str, Any]] = []  # correcoes de arquivo (JS/CSS) aplicadas SO nesta sessao, para testar uma sugestao antes de recomenda-la
        self.last_annotation: dict[str, Any] | None = None
        self._attached_cdp = False

    @property
    def allow_mutations(self) -> bool:
        return self.mutation_policy == "allow"

    async def _attach_cdp(
        self,
        cdp_url: str,
        target_filter: str,
        persona: str,
        color_scheme: str | None,
        allow_mutations: str,
    ) -> dict[str, Any]:
        try:
            cdp_clean = audit.validate_cdp_url(cdp_url)
        except ValueError as e:
            raise SessionError(str(e)) from e
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            await provisioner_for("chromium").ensure()
            from playwright.async_api import async_playwright

        await self.close()
        self.stop_requested = False
        notes: list[str] = [
            (
                "sessao conectada por CDP a um aplicativo Chromium/Electron ja em execucao: "
                "a11y_close apenas desconecta sem fechar o aplicativo; requisicoes internas/IPC nao sao interceptadas"
            )
        ]
        needle = target_filter.strip().lower()
        try:
            self.pw = await async_playwright().start()
            self.browser = await self.pw.chromium.connect_over_cdp(cdp_clean)
            self._attached_cdp = True

            candidates: list[tuple[Any, Any, str]] = []
            for ctx in self.browser.contexts:
                for p in ctx.pages:
                    u = p.url or ""
                    try:
                        title = await p.title()
                    except Exception:  # noqa: BLE001 - aba em transicao
                        title = ""
                    if not needle and u.startswith(("devtools://", "chrome-extension://")):
                        continue
                    candidates.append((ctx, p, title))

            if not candidates:
                raise SessionError("nenhuma pagina de aplicativo encontrada no endpoint CDP")

            available_pages = [{"url": p.url, "title": t} for _, p, t in candidates]
            if needle:
                matched = [
                    (ctx, p, t)
                    for ctx, p, t in candidates
                    if needle in (p.url or "").lower() or needle in t.lower()
                ]
                if not matched:
                    raise SessionError(
                        f"nenhuma pagina encontrada para target_filter={target_filter!r}; disponiveis: {available_pages}"
                    )
                self.context, self.page, _ = matched[0]
            else:
                self.context, self.page, _ = candidates[0]

            self.cdp = await self.context.new_cdp_session(self.page)
            await self.cdp.send("DOM.enable")
            await self.cdp.send("Accessibility.enable")
            try:
                await self.cdp.send("Page.setBypassCSP", {"enabled": True})
            except Exception:  # noqa: BLE001, S110
                pass

            cfg = PERSONAS[persona]
            media_opts: dict[str, Any] = {}
            if color_scheme:
                media_opts["color_scheme"] = color_scheme
            if "reduced_motion" in cfg:
                media_opts["reduced_motion"] = cfg["reduced_motion"]
            if "forced_colors" in cfg:
                media_opts["forced_colors"] = cfg["forced_colors"]
            if media_opts:
                try:
                    await self.page.emulate_media(**media_opts)
                except Exception:  # noqa: BLE001
                    notes.append("emulacao de midia parcial na sessao CDP conectada")

            self.page.set_default_timeout(ACTION_TIMEOUT_MS)
            self.context.on("request", self._request_started)
            self.context.on("requestfinished", self._request_done)
            self.context.on("requestfailed", self._request_done)
            self.page.on("dialog", self._on_dialog)
            self.page.on("console", self._on_console)

            for helper_js in (js.LIVE_OBSERVER_JS, js.ACTIVITY_JS):
                try:
                    await self.page.evaluate(helper_js)
                except Exception:  # noqa: BLE001, S110
                    pass
                try:
                    await self.context.add_init_script(helper_js)
                except Exception:  # noqa: BLE001, S110
                    pass

            self.persona = persona
            self.browser_name = "chromium"
            self._req_durations, self._req_t0, self._req_count = [], {}, 0
            self.mutation_mode = allow_mutations
            self.mutation_policy = "allow"
            self.blocked = []
            self.coverage = Coverage()
            self.coverage.urls.add(self.page.url)
            self.dialogs, self.popups, self.console_errors = [], [], []
            self.trace, self.findings, self.elements_seen = [], [], {}
            self._live_seen = self._console_seen = 0
            self.last_annotation = None
            self.last_used = time.monotonic()
            self._watchdog = asyncio.create_task(self._idle_watchdog())
            return {
                "opened": self.page.url,
                "attached_cdp": True,
                "cdp_url": cdp_clean,
                "available_pages": available_pages,
                "persona": persona,
                "browser": "chromium",
                "about": cfg["about"],
                "title": await self.page.title(),
                "limits": notes,
                "mutations": "permitidas (aplicativo local conectado por CDP; IPC e requisicoes internas nao sao interceptados)",
            }
        except Exception:
            await self.close()
            raise

    # ----------------------------------------------------------- ciclo de vida
    async def open(
        self, url: str | None = None, html: str | None = None, persona: str = "default", color_scheme: str | None = None,
        browser: str = "chromium",
        allow_mutations: str = "auto",
        cdp_url: str | None = None,
        target_filter: str = "",
    ) -> dict[str, Any]:
        sources = sum(bool(x) for x in (url, html, cdp_url))
        if sources != 1:
            raise SessionError("informe exatamente um entre url, html ou cdp_url")
        if persona not in PERSONAS:
            raise SessionError(f"persona invalida: {persona}. Opcoes: {sorted(PERSONAS)}")
        if color_scheme not in (None, "light", "dark"):
            raise SessionError("color_scheme deve ser light ou dark")
        if allow_mutations not in _MUTATION_MODES:
            raise SessionError(f"allow_mutations deve ser um de: {', '.join(_MUTATION_MODES)}")
        try:
            check_browser_name(browser)
        except Exception as e:
            raise SessionError(str(e)) from e
        if cdp_url:
            if browser != "chromium":
                raise SessionError("cdp_url so funciona com browser='chromium' (Electron/Chromium/Edge)")
            return await self._attach_cdp(cdp_url, target_filter, persona, color_scheme, allow_mutations)
        if url:
            validate_url(url)
        await provisioner_for(browser).ensure()  # instala Playwright/navegador sozinho se faltar
        await self.close()
        self.stop_requested = False
        from playwright.async_api import async_playwright

        cfg = PERSONAS[persona]
        opts: dict[str, Any] = {"accept_downloads": False, "bypass_csp": True}
        notes: list[str] = []
        for key in ("viewport", "is_mobile", "has_touch", "reduced_motion", "forced_colors"):
            if key in cfg:
                if key == "is_mobile" and browser == "firefox":
                    notes.append("Firefox nao emula is_mobile: o celular usa so viewport e toque")
                    continue
                opts[key] = cfg[key]
        if color_scheme:
            opts["color_scheme"] = color_scheme

        async def attempt(timeout_s: float) -> None:
            """Uma tentativa inteira (navegador, contexto, pagina, navegacao) com um tempo de navegacao. Se a
            pagina/o site for lento e estourar, patient() refaz esta MESMA tentativa com mais tempo, num
            navegador novo - nunca desiste so porque um site real demora para carregar."""
            nav_ms = int(timeout_s * 1000)
            self.pw = await async_playwright().start()
            try:
                self.browser = await _launch(self.pw, browser)
                self.context = await self.browser.new_context(**opts)
                self.mutation_mode = allow_mutations
                self.mutation_policy = effective_policy(allow_mutations, url)
                self.blocked = []
                self.pending = {}
                await self.context.route("**/*", self._route)
                await self.context.add_init_script(js.LIVE_OBSERVER_JS)
                await self.context.add_init_script(js.LISTENER_HOOK_JS)
                await self.context.add_init_script(js.ACTIVITY_JS)
                if url:
                    await self.context.add_init_script(_form_guard_script(self.mutation_policy))
                self.context.on("page", self._on_popup)
                self.context.on("request", self._request_started)
                self.context.on("requestfinished", self._request_done)
                self.context.on("requestfailed", self._request_done)
                self.page = await self.context.new_page()
                await self.page.expose_binding("__a11yHoldFormSubmit", self._hold_form_submit)
                if browser == "chromium":
                    self.cdp = await self.context.new_cdp_session(self.page)
                    await self.cdp.send("DOM.enable")
                    await self.cdp.send("Accessibility.enable")
                self.page.set_default_timeout(nav_ms)
                self.page.on("dialog", self._on_dialog)
                self.page.on("console", self._on_console)
                if url:
                    await self.page.goto(url.strip(), wait_until="load", timeout=nav_ms)
                else:
                    await self.page.set_content(html or "", wait_until="load", timeout=nav_ms)
                    await self.page.evaluate(_form_guard_script(self.mutation_policy))
                    await self.context.add_init_script(_form_guard_script(self.mutation_policy))
            except Exception:
                await self.close()  # descarta o que esta tentativa criou antes da proxima (com mais tempo)
                raise

        await patient(attempt, ACTION_TIMEOUT_MS / 1000)
        if browser != "chromium":
            notes.append(
                f"{browser}: sem CDP. O dossie usa o tabIndex do navegador (focavel) e cursor:pointer (sinal mais fraco) e o papel/nome "
                "vem do aria snapshot do Playwright; nao detecta clicavel por addEventListener; a11y_focus_style foca de verdade (dispara eventos)"
            )
        self.persona = persona
        self.browser_name = browser
        self._req_durations, self._req_t0, self._req_count = [], {}, 0  # o ritmo aprendido e' DESTE site, nao do anterior
        self.mutation_mode = allow_mutations
        self.mutation_policy = effective_policy(allow_mutations, url)
        self.blocked = []
        self.coverage = Coverage()
        self.coverage.urls.add(self.page.url)
        self.dialogs, self.popups, self.console_errors = [], [], []
        self.trace, self.findings, self.elements_seen = [], [], {}
        self._live_seen = self._console_seen = 0
        self.last_annotation = None
        self.last_used = time.monotonic()
        self._watchdog = asyncio.create_task(self._idle_watchdog())
        return {
            "opened": self.page.url, "persona": persona, "browser": browser, "about": cfg["about"],
            "title": await self.page.title(), "limits": notes,
            "mutations": {
                "allow": "permitidas",
                "ask": "COM APROVACAO: POST/PUT/PATCH/DELETE e envio de formulario ficam retidos ate a pessoa aprovar (a11y_approve)",
                "block": "BLOQUEADAS: POST/PUT/PATCH/DELETE e envio de formulario nao sao enviados (modo estrito)",
            }[self.mutation_policy],
        }

    async def close(self) -> bool:
        was_open = self.page is not None
        for item in list(self.pending.values()):
            fut = item.get("future")
            if fut is not None and not fut.done():
                fut.set_result("deny")  # nada fica preso; sem aprovacao nao foi enviado
        if self._watchdog and self._watchdog is not asyncio.current_task():
            self._watchdog.cancel()
        self._watchdog = None
        if self.cdp is not None:
            try:
                await self.cdp.detach()
            except Exception:  # noqa: BLE001, S110 - desconectando CDP
                pass
        for obj, method in ((self.browser, "close"), (self.pw, "stop")):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:  # noqa: BLE001, S110 - fechando: ja pode ter caido
                    pass
        self.pw = self.browser = self.context = self.page = self.cdp = None
        self._attached_cdp = False
        self._ids = {}
        self._frame_of = {}
        self._inflight = set()
        self._req_t0 = {}
        self.last_annotation = None
        return was_open

    def idle_limit_s(self) -> float:
        """Sessao parada so e' fechada (liberar recurso, nao encerrar trabalho) depois de um tempo que cresce com o ritmo de quem conversa."""
        return max(IDLE_MIN_S, 10 * self._max_gap)

    async def _idle_watchdog(self) -> None:
        while self.page is not None:
            await asyncio.sleep(30)
            if time.monotonic() - self.last_used > self.idle_limit_s():
                await self.close()
                return

    # ------------------------------------------------- guardas de seguranca
    async def _route(self, route: Any) -> None:
        req = route.request
        if not req.url.lower().startswith(_ALLOWED_SCHEMES):
            await route.abort()
            return
        if self.patches and req.method.upper() == "GET" and await self._serve_patched(route):
            return
        key = (req.method.upper(), req.url)
        if key in self._allow_once:  # aprovado pela pessoa: passa uma vez
            self._allow_once.discard(key)
            await route.continue_()
            return
        if req.method.upper() in _SAFE_METHODS or self.mutation_policy == "allow":
            await route.continue_()
            return
        navigation = req.is_navigation_request()
        if self.mutation_policy == "ask":
            self._approval_seq += 1
            aid = f"a{self._approval_seq}"
            item: dict[str, Any] = {
                "id": aid, **payload_summary(req.method, req.url, req.post_data, req.headers.get("content-type", ""), navigation),
                "replay": dict(self._last), "navigation": navigation, "full_url": req.url,
            }
            self.pending[aid] = item
            self._inflight.discard(req)
            if navigation:
                # Reter uma NAVEGACAO deixaria a pagina "navegando" (qualquer leitura travaria). A pagina fica onde esta e, se a pessoa
                # aprovar, a acao dela e refeita UMA vez com esta requisicao liberada.
                await route.abort("blockedbyclient")
                return
            item["future"] = asyncio.get_running_loop().create_future()
            decision = await item["future"]  # chamada da pagina (fetch/XHR): retida ate a pessoa decidir, sem relogio
            self.pending.pop(aid, None)
            if decision == "allow":
                await route.continue_()
                return
            self.blocked.append(f"{req.method} {req.url[:100]} (nao aprovada)")
            await route.abort()
            return
        self.blocked.append(f"{req.method} {req.url[:100]}")  # block: modo estrito escolhido pela pessoa
        if navigation:
            await route.abort("blockedbyclient")
        else:
            await route.abort()

    async def _serve_patched(self, route: Any) -> bool:
        """Entrega o arquivo com as trocas pedidas (so nesta sessao; o site nao e' alterado)."""
        url = route.request.url
        todo = [p for p in self.patches if p["asset"] in url]
        if not todo:
            return False
        try:
            response = await route.fetch()
            text = await response.text()
        except Exception:  # noqa: BLE001 - nao deu para buscar o arquivo: segue sem troca
            return False
        for patch in todo:
            hits = text.count(patch["old"])
            patch["hits"] = hits
            if hits:
                text = text.replace(patch["old"], patch["new"])
        await route.fulfill(response=response, body=text)
        return True

    async def try_patch(self, asset: str, old: str, new: str, reload: bool = True) -> dict[str, Any]:
        """Troca `old` por `new` no arquivo cujo endereco contem `asset`, SO nesta sessao, e recarrega a pagina. Serve para medir uma correcao
        (foco, nome acessivel, regioes vivas) antes de recomenda-la. Nao escreve em nenhum arquivo do site."""
        page = self._need()
        if not asset.strip() or not old:
            raise SessionError("informe asset (parte do endereco do arquivo) e o trecho exato a trocar (old)")
        self.patches.append({"asset": asset.strip(), "old": old, "new": new, "hits": None})
        if reload:
            await page.reload(wait_until="load")
            await self._settle()
        hits = self.patches[-1]["hits"]
        out: dict[str, Any] = {"asset": asset, "hits": hits, "active_patches": len(self.patches), "reloaded": reload}
        if hits == 0:
            self.patches.pop()
            out["problem"] = "o trecho old nao existe nesse arquivo (confira com a11y_verify_code); a troca nao foi mantida"
        elif hits is None:
            out["problem"] = "nenhum arquivo com esse endereco foi pedido pela pagina depois da troca"
        return out

    def clear_patches(self) -> int:
        count = len(self.patches)
        self.patches.clear()
        return count

    async def _hold_form_submit(self, _source: Any, details: dict[str, Any]) -> None:
        """Retem o submit antes da navegacao, sem levar valores dos campos ao processo MCP."""
        method = str(details.get("method", "")).upper()
        url = str(details.get("url", ""))
        if method in _SAFE_METHODS or self.mutation_policy == "allow":
            return
        fields = details.get("fields", [])
        summary = {
            "method": method,
            "url": url[:120],
            "kind": "envio de formulario",
            "fields": [
                f"{field.get('name', 'campo')!s} ({max(0, int(field.get('length', 0)))} caracteres)"
                for field in fields[:20]
                if isinstance(field, dict)
            ],
        }
        if self.mutation_policy == "block":
            self.blocked.append(f"{method} {url[:100]}")
            return
        self._approval_seq += 1
        aid = f"a{self._approval_seq}"
        self.pending[aid] = {
            "id": aid,
            **summary,
            "replay": {**self._last, "form_submit": True, "form_id": details.get("form_id")},
            "navigation": True,
            "form_submit": True,
            "full_url": url,
        }

    @staticmethod
    def _full_url(item: dict[str, Any]) -> str:
        return str(item.get("full_url") or item["url"])

    async def _replay(self, last: dict[str, Any]) -> None:
        page = self._need()
        action, target, value = last.get("action"), last.get("target"), last.get("value") or ""
        if last.get("form_submit"):
            if last.get("form_id"):
                await page.evaluate("() => { window.__a11yProgrammaticSubmitOnce = true; }")
            else:
                await page.evaluate("() => { window.__a11ySubmitOnce = true; }")
        if action == "click" and target:
            await self._locator(target).click(timeout=ACTION_TIMEOUT_MS * PATIENCE_FACTOR, no_wait_after=True)
        elif action == "press":
            await page.keyboard.press(value)

    def pending_approvals(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in p.items() if k not in ("future", "replay", "full_url")} for p in self.pending.values()]

    async def decide(self, decision: str, ids: list[str] | None = None) -> dict[str, Any]:
        """Aprovacao da pessoa: allow (esses pedidos) | deny | allow_all (aprovacao desligada para o resto da sessao)."""
        if decision not in ("allow", "deny", "allow_all"):
            raise SessionError("decision deve ser allow, deny ou allow_all")
        page = self._need()
        before = await self._state()
        if decision == "allow_all":
            self.mutation_policy = "allow"
            await page.evaluate("() => { window.__a11yMutationPolicy = 'allow'; }")
        targets = list(self.pending) if (decision == "allow_all" or not ids) else [i for i in ids if i in self.pending]
        if ids and not targets:
            raise SessionError(f"nenhum pedido pendente com esses ids: {', '.join(ids)}")
        decided = []
        replays: list[dict[str, Any]] = []
        for aid in targets:
            item = self.pending.get(aid)
            if not item:
                continue
            allow = decision in ("allow", "allow_all")
            if item.get("navigation"):
                self.pending.pop(aid, None)
                if allow:
                    self._allow_once.add((item["method"], self._full_url(item)))
                    replays.append(item["replay"])
                else:
                    self.blocked.append(f"{item['method']} {item['url'][:100]} (nao aprovada)")
                decided.append({"id": aid, "method": item["method"], "url": item["url"], "decision": "allow" if allow else "deny"})
            elif not item["future"].done():
                item["future"].set_result("allow" if allow else "deny")
                decided.append({"id": aid, "method": item["method"], "url": item["url"], "decision": "allow" if allow else "deny"})
        for last in replays:  # refaz a acao da pessoa UMA vez, agora com a requisicao liberada
            await self._replay(last)
        await self._settle()
        after = await self._state()
        diff = tree_diff(before["tree"], after["tree"])
        return {
            "decided": decided, "policy_now": self.mutation_policy,
            "url_changed": None if before["url"] == after["url"] else {"from": before["url"], "to": after["url"]},
            "tree_added": diff["added"], "tree_removed": diff["removed"], "announcements": await self._live_new(),
            "still_pending": self.pending_approvals(),
        }

    async def _on_dialog(self, dialog: Any) -> None:
        self.dialogs.append(f"{dialog.type}: {dialog.message[:200]}")
        await dialog.dismiss()

    def _on_popup(self, page: Any) -> None:
        if self.page is not None and page is not self.page:
            self.popups.append(page.url or "(sem url)")
            asyncio.ensure_future(page.close())

    def _request_started(self, request: Any) -> None:
        self._req_count += 1
        if request.resource_type not in LONG_LIVED_TYPES:
            self._inflight.add(request)
            self._req_t0[request] = time.monotonic()

    def _request_done(self, request: Any) -> None:
        self._req_count += 1
        t0 = self._req_t0.pop(request, None)
        if t0 is not None and request in self._inflight:
            self._req_durations.append(time.monotonic() - t0)
            del self._req_durations[:-50]
        self._inflight.discard(request)

    def _on_console(self, msg: Any) -> None:
        if msg.type == "error":
            self.console_errors.append(msg.text[:200])

    def _need(self) -> Any:
        if self.page is None:
            raise SessionError("nenhuma sessao aberta: chame a11y_open primeiro")
        now = time.monotonic()
        self._max_gap = max(self._max_gap, min(now - self.last_used, 6 * 3600))
        self.last_used = now
        return self.page

    def _locator(self, target: str, *, behavior: bool = False) -> Any:
        """behavior=True so quando o elemento e' EXERCITADO (acao, Tab ate ele, sonda); ler (announce, captura, estilo) nao conta como sondar."""
        page = self._need()
        t = (target or "").strip()
        if _ID_RE.fullmatch(t):
            if behavior:
                self.coverage.probed.add(t)
            frames = page.frames
            idx = self._frame_of.get(t, 0)
            scope = frames[idx] if idx < len(frames) else page
            loc = scope.locator(f'[data-a11y-id="{t}"]')  # o seletor do Playwright atravessa Shadow DOM aberto
        elif t.startswith("css:") and 0 < len(t) <= 300:
            loc = page.locator(t[4:])
        else:
            raise SessionError("target deve ser um id do dossie (ex.: e12) ou 'css:<seletor>'")
        return loc.first

    def _guard(self, action: str) -> None:
        cfg = PERSONAS[self.persona]
        if cfg.get("no_pointer") and action in _POINTER_ACTIONS:
            raise SessionError(
                f"persona '{self.persona}' nao tem mouse: '{action}' nao esta disponivel. "
                "Navegue com a11y_reach / a11y_act press (Tab, setas, Enter, Espaco, Escape)."
            )

    # ------------------------------------------------------------- observacao
    async def _focus_probe(self, with_identity: bool = False) -> dict[str, Any] | None:
        """Quem tem o foco AGORA, atravessando Shadow DOM aberto e iframes (o foco pode estar dentro de um frame).

        with_identity acrescenta `_ident` (indice do frame, numero do no): o no real, para comparar paradas sem
        confundir dois elementos que tem a mesma descricao."""
        page = self._need()
        f = await page.evaluate(js.FOCUS_JS)
        frame_index = 0
        if f and f.get("tag") in ("iframe", "frame"):
            for i, fr in enumerate(page.frames):
                if i == 0:
                    continue
                try:
                    inner = await fr.evaluate(js.FOCUS_JS)
                except Exception:  # noqa: BLE001, S112 - frame fechado
                    continue
                if inner:
                    inner["in_frame"] = fr.url[:60]
                    f, frame_index = inner, i
                    break
        if not f:
            return None
        out = dict(f)
        node = out.pop("node", None)  # so a identidade sai daqui, o resto do formato nao muda
        if with_identity:
            out["_ident"] = (frame_index, node)
        return out

    async def _tree_lines(self) -> list[str]:
        page = self._need()
        try:
            snap = str(await page.locator("body").aria_snapshot())
        except Exception:  # noqa: BLE001 - pagina em transicao
            return []
        return snap.splitlines()

    async def _live_new(self) -> list[dict[str, str]]:
        page = self._need()
        items = await page.evaluate("() => window.__a11yLive || []")
        new = items[self._live_seen :]
        self._live_seen = len(items)
        return new

    async def _state(self) -> dict[str, Any]:
        page = self._need()
        return {
            "url": page.url,
            "title": await page.title(),
            "focus": await self._focus_probe(),
            "tree": await self._tree_lines(),
        }

    async def observe(self) -> dict[str, Any]:
        st = await self._state()
        return {
            "url": st["url"], "title": st["title"], "focus": st["focus"], "persona": self.persona,
            "accessibility_tree": st["tree"], "recent_announcements": await self._live_new(),
            "js_dialogs": self.dialogs[-5:], "popups_blocked": self.popups[-5:],
            "console_errors": self.console_errors[-5:], "mutations_blocked": self.blocked[-5:],
            "approvals_pending": self.pending_approvals(),
        }

    async def _discover(self, limit: int = 600) -> tuple[list[dict[str, Any]], int]:
        """O NAVEGADOR aponta o que e focavel (arvore de acessibilidade) ou clicavel (DOMSnapshot.isClickable,
        que inclui quem so tem addEventListener), em TODOS os documentos: pagina, Shadow DOM aberto/fechado e iframes.
        Nenhuma lista de tags nem heuristica de cursor."""
        cdp = self.cdp
        if cdp is None:
            return await self._discover_dom(limit)
        await cdp.send("DOM.getDocument", {"depth": 0})
        snap = await cdp.send("DOMSnapshot.captureSnapshot", {"computedStyles": [], "includeDOMRects": True})
        strings = snap["strings"]
        found: list[dict[str, Any]] = []
        for di, doc in enumerate(snap["documents"]):
            nodes = doc["nodes"]
            clickable = set(nodes.get("isClickable", {}).get("index", []))
            layout = doc["layout"]
            rendered = {i for i, b in zip(layout["nodeIndex"], layout["bounds"], strict=False) if b[2] > 0 and b[3] > 0}
            frame_id = strings[doc["frameId"]] if doc.get("frameId", -1) >= 0 else None
            try:
                params = {"frameId": frame_id} if di > 0 and frame_id else {}
                ax_nodes = (await cdp.send("Accessibility.getFullAXTree", params))["nodes"]
            except Exception:  # noqa: BLE001 - frame sem arvore acessivel: segue so com o clicavel
                ax_nodes = []
            ax_by: dict[int, dict[str, Any]] = {}
            for n in ax_nodes:
                bid = n.get("backendDOMNodeId")
                if bid is None:
                    continue
                props = {p["name"]: p["value"].get("value") for p in n.get("properties", [])}
                ax_by[bid] = {
                    "role": (n.get("role") or {}).get("value"), "name": (n.get("name") or {}).get("value") or "",
                    "description": (n.get("description") or {}).get("value") or None,
                    "ignored": bool(n.get("ignored")), "properties": props,
                }
            for idx, bid in enumerate(nodes["backendNodeId"]):
                if nodes["nodeType"][idx] != 1 or idx not in rendered or strings[nodes["nodeName"][idx]] in ("HTML", "BODY"):
                    continue
                ax = ax_by.get(bid)
                focusable = bool(ax and not ax["ignored"] and ax["properties"].get("focusable"))
                is_clickable = idx in clickable
                if focusable or is_clickable:
                    found.append({"backend": bid, "focusable": focusable, "clickable": is_clickable, "ax": ax, "document": di})
        total = len(found)
        if limit > 0:
            found = found[:limit]
        pushed = await cdp.send("DOM.pushNodesByBackendIdsToFrontend", {"backendNodeIds": [f["backend"] for f in found]})

        async def tag(item: dict[str, Any], node_id: int) -> None:
            eid = self._ids.setdefault(item["backend"], f"e{len(self._ids) + 1}")
            item["id"] = eid
            if node_id:
                await cdp.send("DOM.setAttributeValue", {"nodeId": node_id, "name": "data-a11y-id", "value": eid})

        for item, node_id in zip(found, pushed["nodeIds"], strict=False):
            await tag(item, node_id)
        await self._map_ids_to_frames()
        return found, total

    async def _map_ids_to_frames(self) -> None:
        """Descobre em qual frame do Playwright cada id esta (o seletor atravessa Shadow DOM aberto)."""
        page = self._need()
        self._frame_of = {}
        for fi, fr in enumerate(page.frames):
            try:
                ids = await fr.locator("[data-a11y-id]").evaluate_all("els => els.map(e => e.getAttribute('data-a11y-id'))")
            except Exception:  # noqa: BLE001, S112 - frame fechado durante a leitura
                continue
            for i in ids:
                self._frame_of[i] = fi

    async def _discover_dom(self, limit: int) -> tuple[list[dict[str, Any]], int]:
        """Firefox/WebKit (sem CDP): focavel = tabIndex do navegador; clicavel = listener registrado (gancho) ou propriedade on*;
        cursor:pointer entra como sinal MAIS FRACO. Percorre Shadow DOM aberto e cada iframe."""
        page = self._need()
        found: list[dict[str, Any]] = []
        total = 0
        counter = 0
        for fi, fr in enumerate(page.frames):
            try:
                res = await fr.evaluate(js.DISCOVER_JS, {"start": counter, "limit": max(0, limit - len(found)) if limit > 0 else -1})
            except Exception:  # noqa: BLE001, S112 - frame fechado/inacessivel
                continue
            counter = int(res["next"])
            total += int(res["total"])
            for f in res["found"]:
                found.append({
                    "id": f["id"], "focusable": f["focusable"], "clickable": True if f["listener"] else None,
                    "pointer_cursor": f["pointer_cursor"], "ax": None, "frame": fi,
                })
                self._frame_of[f["id"]] = fi
        return found, total

    @staticmethod
    def parse_snapshot_head(snapshot: str) -> dict[str, Any] | None:
        """Le a 1a linha do aria snapshot do Playwright: `- role "nome" [estado] [estado=v]` (estrutura, nao semantica)."""
        line = next((ln.strip() for ln in snapshot.splitlines() if ln.strip().startswith("- ")), "")
        if not line:
            return None
        body = line[2:].rstrip(":")
        role, _, rest = body.partition(" ")
        name = ""
        if rest.startswith('"'):
            end = rest.find('"', 1)
            while end != -1 and rest[end - 1] == "\\":
                end = rest.find('"', end + 1)
            name = rest[1:end] if end != -1 else rest[1:]
            rest = rest[end + 1 :] if end != -1 else ""
        attrs = [a.strip("[]") for a in rest.split() if a.startswith("[") and a.endswith("]")]
        return {"role": role.rstrip(":"), "name": name, "description": None, "ignored": False,
                "properties": {"attrs": attrs}, "source": "playwright-aria-snapshot"}

    async def _facts_of(self, item: dict[str, Any], scope: str | None) -> dict[str, Any] | None:
        """Fatos de UM elemento, na propria raiz dele (Shadow DOM aberto/fechado, iframe)."""
        if self.cdp is not None and "backend" in item:
            cdp = self.cdp
            oid = (await cdp.send("DOM.resolveNode", {"backendNodeId": item["backend"]}))["object"]["objectId"]
            try:
                r = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": oid, "functionDeclaration": js.DOSSIER_ITEM_JS, "arguments": [{"value": scope}], "returnByValue": True,
                })
            finally:
                await cdp.send("Runtime.releaseObject", {"objectId": oid})
            val = r.get("result", {}).get("value")
            return dict(val) if val else None
        loc = self._locator_raw(item["id"])
        val = await loc.evaluate(f"(el, scope) => ({js.DOSSIER_ITEM_JS}).call(el, scope)", scope)
        return dict(val) if val else None

    def _locator_raw(self, eid: str) -> Any:
        page = self._need()
        frames = page.frames
        idx = self._frame_of.get(eid, 0)
        return (frames[idx] if idx < len(frames) else page).locator(f'[data-a11y-id="{eid}"]').first

    async def dossier(self, scope: str = "", max_elements: int = 0) -> dict[str, Any]:
        """FATOS dos elementos que o navegador aponta como focaveis/clicaveis (pagina, Shadow DOM, iframes), com papel e
        nome COMPUTADOS por ele quando ha CDP (Chromium)."""
        page = self._need()
        limit = max(0, int(max_elements))
        found, total = await self._discover(0)
        found = [f for f in found if "id" in f]
        elements: list[dict[str, Any]] = []
        outside_scope = 0
        over_limit = 0
        for chunk_start in range(0, len(found), 40):
            chunk = found[chunk_start : chunk_start + 40]
            facts = await asyncio.gather(*(self._facts_of(f, scope or None) for f in chunk), return_exceptions=True)
            for f, fact in zip(chunk, facts, strict=False):
                if isinstance(fact, BaseException) or fact is None:
                    outside_scope += 1
                    continue
                if limit > 0 and len(elements) >= limit:
                    over_limit += 1
                    continue
                fact["focusable"], fact["clickable"] = f["focusable"], f["clickable"]
                if self.cdp is None:
                    fact["pointer_cursor"] = f.get("pointer_cursor")
                    snap = await self._locator_raw(f["id"]).aria_snapshot()
                    f["ax"] = self.parse_snapshot_head(str(snap))
                fact["computed"] = f["ax"]  # papel, nome, descricao e propriedades como o navegador os expoe (None = fora da arvore)
                fact["actionable"] = f["id"] in self._frame_of  # False: Shadow DOM fechado (medido, mas o Playwright nao consegue agir)
                elements.append(fact)
        result: dict[str, Any] = {
            "url": page.url, "title": await page.title(), "elements": elements, "browser": self.browser_name,
            "discovered_total": total, "discovery_truncated": total > len(found), "not_in_scope_or_gone": outside_scope,
            "not_listed_over_limit": over_limit, "frames": len(page.frames),
        }
        self.coverage.described |= {e["id"] for e in elements}
        for e in elements:
            self.elements_seen[e["id"]] = findings.seen_entry(e)
        self.coverage.discovered_total = total
        result["note"] = "ids sao atributos data-a11y-id colocados na pagina; cobre a pagina, Shadow DOM e iframes"
        if scope and not elements:
            result["scope_note"] = f"nenhum elemento interativo dentro de {scope!r} (o seletor e' aplicado na raiz de cada elemento)"
        limits: list[str] = []
        if self.cdp is None:
            limits.append("sem CDP: clickable so por listener registrado/propriedade on* (nao ve delegacao a ancestrais); papel/nome pelo aria snapshot do Playwright")
        if any(not e["actionable"] for e in elements):
            limits.append("elementos em Shadow DOM fechado foram medidos mas nao podem receber acoes (actionable=false)")
        delegated = await page.evaluate("() => window.__a11yDelegated || []")
        attributed = [d for d in delegated if d.get("source")]
        self.coverage.delegated = attributed
        if attributed:  # fato do gancho: um script da pagina trata acoes em document/window/raiz, nao no elemento
            result["delegated_listeners"] = delegated
            limits.append(
                "a pagina trata acoes em ancestrais (document/window): elementos clicaveis por delegacao nao aparecem "
                "nesta lista porque o alvo real e desconhecido; confira pelo mapa da pagina, pela captura de tela e agindo"
            )
        if limits:
            result["limits"] = limits
        return result

    async def page_map(self, scope: str = "") -> dict[str, Any]:
        """FATOS de todo o conteudo da pagina (nao so o interativo), inclusive Shadow DOM aberto e cada iframe."""
        page = self._need()
        main = dict(await page.evaluate(js.PAGE_MAP_JS, scope or None))
        if "error" in main:
            return main
        frames: list[dict[str, Any]] = []
        for i, fr in enumerate(page.frames[1:], start=1):
            try:
                fm = dict(await fr.evaluate(js.PAGE_MAP_JS, None))
                frames.append({"frame": i, "url": fr.url[:100], "map": fm})
            except Exception as e:  # noqa: BLE001 - frame fechado/inacessivel: registra e segue
                frames.append({"frame": i, "url": fr.url[:100], "error": f"{type(e).__name__}: {str(e)[:80]}"})
        delegated = await page.evaluate("() => window.__a11yDelegated || []")
        self.coverage.delegated = [d for d in delegated if d.get("source")]
        self.coverage.page_map = True
        self.coverage.frames_mapped = len([f for f in frames if "map" in f]) + 1
        return {
            "main": main, "frames": frames, "browser": self.browser_name, "delegated_listeners": delegated,
            "note": "Shadow DOM fechado nao e visivel a JavaScript; fatos sao aritmetica sobre DOM/CSS, sem julgamento. "
                    "delegated_listeners: acoes tratadas por document/window/raiz (o alvo real nao e conhecido); source e o "
                    "endereco do script que registrou, e null quando o codigo nao tem endereco (avaliado, como o do proprio "
                    "Playwright ao agir na pagina, ou HTML passado direto no Chromium): nesse caso nao se sabe se e da pagina",
        }

    def coverage_report(self) -> dict[str, Any]:
        """Fatos sobre o que foi coberto NESTA sessao e o que ficou de fora (para o relatorio dizer a verdade)."""
        page = self._need()
        c = self.coverage
        never_probed = sorted(c.described - c.probed, key=lambda x: int(x[1:]) if x[1:].isdigit() else 0)
        not_listed = max(0, c.discovered_total - len(c.described))
        gaps: list[str] = []
        if not c.described:
            gaps.append("o dossie nao foi consultado: nenhum elemento interativo foi listado")
        if not_listed:
            gaps.append(f"{not_listed} elemento(s) interativo(s) descoberto(s) nao foram listados (limite por chamada; use scope ou max_elements)")
        if never_probed:
            gaps.append(f"{len(never_probed)} elemento(s) listado(s) nunca foram sondados por comportamento")
        if not c.page_map:
            gaps.append("o mapa da pagina nao foi consultado: titulos, imagens, links, formularios, tabelas, midia e ordem de leitura sem fatos")
        elif c.frames_mapped < len(page.frames):
            gaps.append(f"{len(page.frames) - c.frames_mapped} iframe(s) sem mapa")
        if not c.design_measured:
            gaps.append("a linguagem de design nao foi medida")
        for kind in ("reflow_320", "text_spacing"):
            if kind not in c.stress_kinds:
                gaps.append(f"estresse '{kind}' nao rodou")
        if c.delegated:
            gaps.append(
                "a pagina trata acoes em ancestrais (document/window): elementos clicaveis por delegacao podem faltar no "
                "dossie (alvo real desconhecido); nao ha fato de quais sao, entao confira pela captura de tela e agindo"
            )
        if c.actions == 0 and not c.probes:
            gaps.append("nenhuma acao, sonda ou alcance por Tab foi executado: nada foi provado por comportamento")
        if "tab_walk" not in c.probes:
            gaps.append("a varredura de Tab (sonda tab_walk) nao rodou: armadilha de teclado, foco coberto e ordem de foco sem fatos")
        if self.blocked:
            gaps.append(f"{len(self.blocked)} requisicao(oes) que alterariam dados nao foram enviadas (bloqueadas ou nao aprovadas): o resultado dessas acoes nao foi observado")
        if self.pending:
            gaps.append(f"{len(self.pending)} pedido(s) de aprovacao ainda pendente(s): a pessoa precisa decidir (a11y_approve)")
        return {
            "browser": self.browser_name, "persona": self.persona,
            "interactive": {"discovered": c.discovered_total, "listed": len(c.described), "probed_by_behavior": len(c.described & c.probed),
                            "listed_never_probed": never_probed},
            "page_map": c.page_map, "frames": {"total": len(page.frames), "mapped": c.frames_mapped},
            "design_measured": c.design_measured, "stress_run": sorted(c.stress_kinds), "probes_run": sorted(c.probes),
            "actions_taken": c.actions, "pages_visited": sorted(c.urls), "gaps": gaps,
        }

    async def design_tokens(self) -> dict[str, Any]:
        self.coverage.design_measured = True
        return dict(await self._need().evaluate(js.DESIGN_JS))

    def log_trace(self, kind: str, target: str | None, value: str | None, facts: dict[str, Any]) -> int:
        """Acrescenta ao rastro e devolve o numero do passo (1, 2, 3...). E' a evidencia a que os achados se referem."""
        self.trace.append({"n": len(self.trace) + 1, "kind": kind, "target": target, "value": value, "url": self.page.url if self.page else None, "facts": facts})
        return len(self.trace)

    # ------------------------------------------------------------------ acoes
    async def act(self, action: str, target: str = "", value: str = "") -> dict[str, Any]:
        page = self._need()
        if action not in _POINTER_ACTIONS | _KEYBOARD_ACTIONS:
            raise SessionError(f"acao invalida: {action}. Opcoes: {sorted(_POINTER_ACTIONS | _KEYBOARD_ACTIONS)}")
        self._guard(action)
        before = await self._state()
        d0, p0, c0, m0 = len(self.dialogs), len(self.popups), len(self.console_errors), len(self.blocked)
        await self._live_new()  # descarta o que ja foi anunciado antes da acao
        free = not PERSONAS[self.persona].get("no_pointer")
        self._last = {"action": action, "target": target or None, "value": value}
        if action in _POINTER_ACTIONS:
            loc = self._locator(target, behavior=True)
            # A espera paciente vale so para o elemento ficar pronto (mais tempo a cada tentativa). A ACAO roda UMA vez:
            # repetir um clique com efeito (enviar, comprar) por causa de um estouro de tempo seria perigoso.
            await self._wait_ready(loc)
            once = ACTION_TIMEOUT_MS * PATIENCE_FACTOR
            if action == "click":
                await loc.click(timeout=once, no_wait_after=True)  # nao espera a navegacao: _settle espera a pagina assentar
            elif action == "hover":
                await loc.hover(timeout=once)
            elif action == "focus":
                await loc.focus(timeout=once)
            else:
                await loc.select_option(value, timeout=once)
        elif action == "press":
            if target and free:
                await self._locator(target, behavior=True).focus()
            await page.keyboard.press(value)
        elif action == "type":
            if target and free:
                await self._locator(target, behavior=True).click()
            await page.keyboard.type(value, delay=20)
        elif action == "wait":
            await page.wait_for_timeout(max(0, min(int(value or 500), 3000)))
        await self._settle()
        after = await self._state()
        self.coverage.actions += 1
        self.coverage.urls.add(after["url"])
        diff = tree_diff(before["tree"], after["tree"])
        announcements = await self._live_new()
        self.log_trace("act:" + action, target or None, value if action != "type" else None, {
            "focus_before": before["focus"] and f"{before['focus']['tag']} {before['focus']['name']!r}", "focus_after": after["focus"] and f"{after['focus']['tag']} {after['focus']['name']!r}",
            "url_changed": after["url"] if before["url"] != after["url"] else None, "tree_added": diff["added"][:6], "tree_removed": diff["removed"][:4],
            "announced": [a["text"][:60] for a in announcements][:3],
        })
        return {
            "action": action, "target": target or None, "value": value if action != "type" else f"({len(value)} caracteres)",
            "persona": self.persona,
            "url_changed": None if before["url"] == after["url"] else {"from": before["url"], "to": after["url"]},
            "focus_before": before["focus"], "focus_after": after["focus"],
            "tree_removed": diff["removed"], "tree_added": diff["added"],
            "announcements": announcements,
            "js_dialogs": self.dialogs[d0:], "popups_blocked": self.popups[p0:],
            "console_errors": self.console_errors[c0:], "mutations_blocked": self.blocked[m0:],
            "approvals_pending": self.pending_approvals(),
        }

    def _long_poll_age_s(self) -> float:
        """Requisicao em voo por mais que isso, e muito mais do que o site costuma levar, e' tratada como long-poll (nao e' trabalho)."""
        done = sorted(self._req_durations)
        p95 = done[int(0.95 * (len(done) - 1))] if done else 0.0
        return max(LONG_POLL_FLOOR_S, 8 * p95)

    def _working_requests(self) -> int:
        now, limit = time.monotonic(), self._long_poll_age_s()
        return sum(1 for r in self._inflight if now - self._req_t0.get(r, now) < limit)

    async def _settle(self) -> None:
        """Espera adaptativa: navegacao terminou, nao ha requisicao REALMENTE em andamento e o DOM ficou quieto.
        Nao ha relogio fixo: enquanto ha trabalho na rede a espera continua (o tempo que for); so a agitacao continua do DOM sem
        rede (animacao, relogio na tela) e' limitada, e esse limite acompanha a lentidao que o proprio site ja mostrou."""
        page = self._need()
        done = sorted(self._req_durations)
        slow = done[int(0.95 * (len(done) - 1))] if done else 0.0
        dom_cap = max(SETTLE_CAP_MS / 1000, 4 * slow)
        try:
            await page.wait_for_load_state("load", timeout=max(SETTLE_CAP_MS, int(dom_cap * 1000)))
            while True:
                started = time.monotonic()
                await page.evaluate(js.SETTLE_JS, {"quiet": SETTLE_QUIET_MS, "cap": int(dom_cap * 1000) + 1})
                if not self._working_requests():
                    return
                while self._working_requests():  # rede trabalhando: espera terminar, sem teto
                    await asyncio.sleep(0.05)
                if time.monotonic() - started < 0.001:
                    return
        except Exception:  # noqa: BLE001 - pagina navegando/fechando: o estado seguinte mostra o que houver
            return

    async def _activity_signature(self) -> tuple[Any, ...]:
        page = self._need()
        try:
            muts = await asyncio.wait_for(page.evaluate("() => window.__a11yMutations || 0"), 2)
        except Exception:  # noqa: BLE001 - pagina em transicao: conta como agitacao
            muts = -1
        return (page.url, muts, self._req_count)

    async def _wait_ready(self, loc: Any) -> None:
        """Espera um elemento ficar pronto pelo tempo que a pagina continuar PROGREDINDO (rede ou DOM mudando); so desiste quando ela
        para de mudar por um tempo proporcional ao que ja esperou. Nao ha prazo fixo."""
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        start = last_change = time.monotonic()
        sig = await self._activity_signature()
        while True:
            try:
                await loc.wait_for(state="visible", timeout=min(ACTION_TIMEOUT_MS, READY_SLICE_MS))
                return
            except PlaywrightTimeout:
                now = time.monotonic()
                new = await self._activity_signature()
                if new != sig:
                    sig, last_change = new, now
                quiet = now - last_change
                worked = last_change - start
                if quiet > max(QUIET_FLOOR_S, 0.5 * worked):
                    raise

    async def reach(self, target: str, max_tabs: int = 0) -> dict[str, Any]:
        """Quantas vezes o usuario de teclado aperta Tab, do inicio da pagina, para chegar ao alvo."""
        result = await self._reach(target, max_tabs)
        self.coverage.probes.add("reach")
        self.log_trace("reach", target, None, {"reached": result["reached"], "tab_presses": result["tab_presses"], "reason": result.get("reason")})
        return result

    async def _reach(self, target: str, max_tabs: int = 0) -> dict[str, Any]:
        page = self._need()
        loc = self._locator(target, behavior=True)
        if await loc.count() == 0:
            raise SessionError("elemento nao encontrado (rode a11y_dossier de novo depois de navegar)")
        want = await loc.get_attribute("data-a11y-id")
        await page.evaluate(
            "() => { const b = document.body; b.setAttribute('tabindex', '-1'); b.focus(); b.removeAttribute('tabindex'); }"
        )
        path: list[dict[str, Any]] = []
        first: tuple[int, int] | None = None
        previous: tuple[int, int] | None = None
        for i in range(1, max_tabs + 1) if max_tabs > 0 else itertools.count(1):
            if self.stop_requested:
                break
            await page.keyboard.press("Tab")
            f = await self._focus_probe(with_identity=True)
            if f is None:
                return {"reached": False, "tab_presses": i, "reason": "o foco saiu da pagina", "path": path[-15:]}
            ident = f.pop("_ident")  # o no real: links com o mesmo texto e sem id nao sao "o mesmo elemento"
            if first is None:
                first = ident
            elif ident == first:
                return {"reached": False, "tab_presses": i, "reason": "o foco deu a volta sem passar pelo alvo", "path": path[-15:]}
            if ident == previous:
                return {"reached": False, "tab_presses": i, "reason": "o foco parou de mover (fim da pagina) sem passar pelo alvo", "path": path[-15:]}
            previous = ident
            path.append({"stop": i, "tag": f["tag"], "role": f["role"], "name": f["name"], "focus_style": f["focus_style"]})
            if (want and f["id"] == want) or (not want and await loc.evaluate("el => el.getRootNode().activeElement === el")):
                return {"reached": True, "tab_presses": i, "path": path[-15:]}
        return {"reached": False, "tab_presses": max_tabs, "reason": "limite de Tab atingido", "path": path[-15:]}

    @staticmethod
    def _pixel_diff_stats(before_png: bytes, after_png: bytes, box: dict[str, Any]) -> dict[str, Any]:
        """Compara pixels RGB antes e depois do foco sem julgar: contagem de pixels, area relativa 2.4.13 e maior contraste."""
        with Image.open(io.BytesIO(before_png)) as im1, Image.open(io.BytesIO(after_png)) as im2:
            rgb1_img = im1.convert("RGB")
            rgb2_img = im2.convert("RGB")
            w = min(rgb1_img.width, rgb2_img.width)
            h = min(rgb1_img.height, rgb2_img.height)
            if w <= 0 or h <= 0:
                return {"measured": False, "reason": "captura vazia para comparacao"}
            if (rgb1_img.width, rgb1_img.height) != (w, h):
                rgb1_img = rgb1_img.crop((0, 0, w, h))
            if (rgb2_img.width, rgb2_img.height) != (w, h):
                rgb2_img = rgb2_img.crop((0, 0, w, h))
            raw1 = rgb1_img.tobytes()
            raw2 = rgb2_img.tobytes()
        changed: list[tuple[tuple[int, int, int], tuple[int, int, int]]] = [
            ((raw1[i], raw1[i + 1], raw1[i + 2]), (raw2[i], raw2[i + 1], raw2[i + 2]))
            for i in range(0, min(len(raw1), len(raw2)), 3)
            if max(abs(raw1[i] - raw2[i]), abs(raw1[i + 1] - raw2[i + 1]), abs(raw1[i + 2] - raw2[i + 2])) > 8
        ]
        n_changed = len(changed)
        max_ratio = 1.0
        ge3_count = 0
        if n_changed > 0:
            step = max(1, n_changed // 4000)
            sampled = changed[::step][:4000]
            ratios = [color_science.wcag_contrast_ratio(c1, c2) for c1, c2 in sampled]
            max_ratio = round(max(ratios), 2)
            ge3_sample = sum(1 for r in ratios if r >= 3.0)
            ge3_count = round(ge3_sample * (n_changed / len(ratios))) if len(ratios) < n_changed else ge3_sample
        perimeter = round(2.0 * (float(box["width"]) + float(box["height"])), 1)
        min_2413 = round(2.0 * perimeter, 1)
        return {
            "measured": True,
            "changed_pixels": n_changed,
            "clip_pixels": w * h,
            "perimeter_px": perimeter,
            "wcag_2413_min_area_px": min_2413,
            "area_vs_2413_min": round(n_changed / min_2413, 2) if min_2413 > 0 else 0.0,
            "max_pixel_contrast_ratio": max_ratio,
            "pixels_with_contrast_ge_3": ge3_count,
        }

    async def _focus_clip(self, loc: Any) -> tuple[dict[str, float] | None, dict[str, Any] | None]:
        """Calcula o retangulo de captura ao redor do elemento (margem de 12 px limitada ao viewport)."""
        try:
            await loc.evaluate("el => el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})")
            box = await loc.bounding_box()
        except Exception:  # noqa: BLE001
            return None, None
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return None, box
        page = self._need()
        vp = page.viewport_size
        if vp is None:
            vp = await page.evaluate("() => ({width: window.innerWidth, height: window.innerHeight})")
        pad = 12.0
        x = max(0.0, float(box["x"]) - pad)
        y = max(0.0, float(box["y"]) - pad)
        right = min(float(vp["width"]), float(box["x"]) + float(box["width"]) + pad)
        bottom = min(float(vp["height"]), float(box["y"]) + float(box["height"]) + pad)
        if right - x < 1.0 or bottom - y < 1.0:
            return None, box
        return {"x": x, "y": y, "width": right - x, "height": bottom - y}, box

    async def cdp_node(self, loc: Any) -> int:
        """nodeId do CDP do elemento do localizador, ou 0 quando so da para achar pelo navegador (Shadow DOM sem id do dossie).

        Elemento ja numerado pelo dossie: resolvido pelo id interno do navegador, o que atravessa iframes e Shadow DOM. Alvo "css:" ainda sem
        numero: o elemento recebe uma marca so durante a busca."""
        cdp = self.cdp
        eid = await loc.get_attribute("data-a11y-id")
        backend = next((b for b, i in self._ids.items() if i == eid), None)
        if backend is not None:
            await cdp.send("DOM.getDocument", {"depth": 0})
            return int((await cdp.send("DOM.pushNodesByBackendIdsToFrontend", {"backendNodeIds": [backend]}))["nodeIds"][0])
        marked = eid is None
        if marked:
            eid = "cdp-node-probe"
            await loc.evaluate("(el, v) => el.setAttribute('data-a11y-id', v)", eid)
        root = (await cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
        node = (await cdp.send("DOM.querySelector", {"nodeId": root, "selector": f'[data-a11y-id="{eid}"]'}))["nodeId"]
        if marked:
            await loc.evaluate("(el) => el.removeAttribute('data-a11y-id')")
        return int(node)

    async def describe_element(self, target: str) -> dict[str, Any] | None:
        """Quem e o elemento do alvo, para qualquer elemento da pagina (o dossie so lista os interativos): etiqueta, papel e nome que o
        navegador calcula (CDP no Chromium), texto, atributos de identidade e caixa. None quando o alvo nao existe na pagina."""
        loc = self._locator(target)
        if await loc.count() == 0:
            return None
        first = loc.first
        info = await first.evaluate(
            """el => { const r = el.getBoundingClientRect(); const keep = ['id', 'class', 'href', 'src', 'type', 'aria-label', 'data-testid'];
                return {tag: el.tagName.toLowerCase(), role_attr: el.getAttribute('role'), text: (el.innerText || el.textContent || '').trim().slice(0, 400),
                    attrs: Object.fromEntries(keep.filter(a => el.hasAttribute(a)).map(a => [a, el.getAttribute(a)])),
                    rect: {x: r.x, y: r.y, w: r.width, h: r.height}}; }"""
        )
        role = name = None
        if self.cdp is not None:
            node = await self.cdp_node(first)
            if node:
                got = await self.cdp.send("Accessibility.getPartialAXTree", {"nodeId": node, "fetchRelatives": False})
                ax = got["nodes"][0] if got.get("nodes") else {}
                role, name = ax.get("role", {}).get("value"), ax.get("name", {}).get("value")
        t = target.strip()
        return findings.seen_entry({
            "tag": info["tag"], "role_attr": info["role_attr"], "text": shorten_label(info["text"]), "attrs": info["attrs"], "rect": info["rect"],
            "css": t[4:] if t.startswith("css:") else None, "computed": {"role": role, "name": name},
        })

    async def focus_style(self, target: str, check_pixels: bool = True) -> dict[str, Any]:
        """Mudanca de estilo que o :focus provoca no elemento, medida pelo Chromium (pseudo-estado forcado, sem
        disparar eventos de foco/blur). Sao FATOS: se aquilo e um indicador de foco visivel e suficiente e do modelo."""
        if PERSONAS[self.persona].get("no_visual"):
            raise SessionError("persona 'screen_reader' nao ve a tela: estilo de foco indisponivel.")
        page = self._need()
        loc = self._locator(target)
        if await loc.count() == 0:
            raise SessionError("elemento nao encontrado (rode a11y_dossier de novo depois de navegar)")
        if self.cdp is None:
            return await self._focus_style_by_focusing(target, loc, check_pixels)
        node = await self.cdp_node(loc)
        if not node:  # elemento dentro de Shadow DOM: sem como achar pelo seletor, mede focando de verdade
            return await self._focus_style_by_focusing(target, loc, check_pixels)
        cdp = self.cdp
        await cdp.send("CSS.enable")

        async def computed() -> dict[str, str]:
            got = await cdp.send("CSS.getComputedStyleForNode", {"nodeId": node})
            return {p["name"]: p["value"] for p in got["computedStyle"]}

        clip: dict[str, float] | None = None
        box: dict[str, Any] | None = None
        before_png: bytes | None = None
        after_png: bytes | None = None
        if check_pixels:
            clip, box = await self._focus_clip(loc)
            if clip is not None:
                before_png = await page.screenshot(type="png", clip=clip)

        before = await computed()
        try:
            await cdp.send("CSS.forcePseudoState", {"nodeId": node, "forcedPseudoClasses": ["focus", "focus-visible"]})
            after = await computed()
            if check_pixels and clip is not None:
                after_png = await page.screenshot(type="png", clip=clip)
        finally:
            await cdp.send("CSS.forcePseudoState", {"nodeId": node, "forcedPseudoClasses": []})
        changed = {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
        out: dict[str, Any] = {
            "target": target, "changed_on_focus": dict(list(changed.items())[:25]), "properties_changed": len(changed),
            "outline_when_focused": " ".join(after.get(k, "") for k in ("outline-style", "outline-width", "outline-color", "outline-offset")),
            "box_shadow_when_focused": after.get("box-shadow"),
            "note": "fatos do :focus; se e visivel e com contraste suficiente para a pessoa e julgamento (veja screenshot)",
        }
        if check_pixels:
            if before_png is not None and after_png is not None and box is not None:
                out["pixel_diff"] = self._pixel_diff_stats(before_png, after_png, box)
            else:
                out["pixel_diff"] = {"measured": False, "reason": "elemento sem caixa visivel na viewport"}
        return out

    async def _focus_style_by_focusing(self, target: str, loc: Any, check_pixels: bool = True) -> dict[str, Any]:
        """Sem CDP nao ha pseudo-estado forcado: foca DE VERDADE (dispara focus/blur), mede e desfoca."""
        page = self._need()
        clip: dict[str, float] | None = None
        box: dict[str, Any] | None = None
        before_png: bytes | None = None
        after_png: bytes | None = None
        if check_pixels:
            clip, box = await self._focus_clip(loc)
            if clip is not None:
                before_png = await page.screenshot(type="png", clip=clip)
        snap_js = """el => { const cs = getComputedStyle(el); const o = {}; for (const p of cs) o[p] = cs.getPropertyValue(p); return o; }"""
        before: dict[str, str] = await loc.evaluate(snap_js)
        try:
            await loc.evaluate("el => el.focus({preventScroll: true})")
            after: dict[str, str] = await loc.evaluate(snap_js)
            if check_pixels and clip is not None:
                after_png = await page.screenshot(type="png", clip=clip)
        finally:
            await loc.evaluate("el => el.blur()")
        changed = {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
        out: dict[str, Any] = {
            "target": target, "changed_on_focus": dict(list(changed.items())[:25]), "properties_changed": len(changed),
            "outline_when_focused": " ".join(after.get(k, "") for k in ("outline-style", "outline-width", "outline-color", "outline-offset")),
            "box_shadow_when_focused": after.get("box-shadow"),
            "method": f"{self.browser_name}: foco real (dispara eventos de foco/blur; :focus-visible pode diferir de foco por teclado)",
            "note": "fatos do :focus; se e visivel e com contraste suficiente para a pessoa e julgamento (veja screenshot)",
        }
        if check_pixels:
            if before_png is not None and after_png is not None and box is not None:
                out["pixel_diff"] = self._pixel_diff_stats(before_png, after_png, box)
            else:
                out["pixel_diff"] = {"measured": False, "reason": "elemento sem caixa visivel na viewport"}
        return out

    async def announce(self, target: str) -> dict[str, Any]:
        """O que um leitor de tela receberia para o elemento (arvore de acessibilidade dele)."""
        loc = self._locator(target)
        if await loc.count() == 0:
            raise SessionError("elemento nao encontrado (rode a11y_dossier de novo depois de navegar)")
        return {"target": target, "accessibility_tree": str(await loc.aria_snapshot())}

    async def screenshot(self, target: str = "", full_page: bool = False, annotate: bool = False) -> bytes:
        if PERSONAS[self.persona].get("no_visual"):
            raise SessionError(
                "persona 'screen_reader' nao ve a tela: captura indisponivel. "
                "Abra outra sessao com persona 'default' para avaliar o visual."
            )
        page = self._need()
        if not annotate:
            if target:
                return bytes(await self._locator(target).screenshot(type="jpeg", quality=70))
            return bytes(await page.screenshot(type="jpeg", quality=70, full_page=full_page))

        await audit._inject_axe(page, audit.AXE_PATH.read_text(encoding="utf-8"), cdp=self.cdp)
        raw = await page.evaluate(
            "tags => axe.run(document, {runOnly: {type: 'tag', values: tags}})",
            audit._LEVEL_TAGS["AA"],
        )
        items: list[dict[str, Any]] = []
        skipped_complex = 0
        total_nodes = 0
        for v in raw.get("violations", []):
            for node in v.get("nodes", []):
                total_nodes += 1
                node_target = node.get("target") or []
                if len(node_target) == 1 and isinstance(node_target[0], (str, list)):
                    items.append({
                        "index": len(items) + 1,
                        "id": v.get("id") or "axe",
                        "impact": v.get("impact") or "minor",
                        "selector": node_target[0],
                    })
                else:
                    skipped_complex += 1
        overlay_stats: dict[str, Any] = {"marked": [], "skipped": 0}
        try:
            overlay_stats = dict(await page.evaluate(js.ANNOTATE_JS, {"items": items, "fullPage": full_page}))
            if target:
                data: bytes = await self._locator(target).screenshot(type="jpeg", quality=70)
            else:
                data = await page.screenshot(type="jpeg", quality=70, full_page=full_page)
        finally:
            await page.evaluate("() => { const o = document.getElementById('__a11y_annotate_overlay__'); if (o) o.remove(); }")
        self.last_annotation = {
            "violations": len(raw.get("violations", [])),
            "nodes_total": total_nodes,
            "marked": overlay_stats.get("marked", []),
            "skipped": int(overlay_stats.get("skipped", 0)) + skipped_complex,
        }
        self.log_trace("screenshot:annotated", target or None, None, self.last_annotation)
        return bytes(data)

    # ---------------------------------------------------------------- estresse
    async def stress(self, kind: str) -> dict[str, Any]:
        page = self._need()
        self.coverage.stress_kinds.add(kind)
        if kind == "reflow_320":
            if page.viewport_size is None and self.cdp is not None:
                await self.cdp.send(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 320, "height": 256, "deviceScaleFactor": 0, "mobile": False},
                )
                try:
                    return {"kind": kind, **dict(await page.evaluate(js.REFLOW_JS, 320))}
                finally:
                    await self.cdp.send("Emulation.clearDeviceMetricsOverride")
            orig = page.viewport_size or {"width": 1280, "height": 800}
            await page.set_viewport_size({"width": 320, "height": 256})
            try:
                return {"kind": kind, **dict(await page.evaluate(js.REFLOW_JS, 320))}
            finally:
                await page.set_viewport_size(orig)
        if kind == "text_spacing":
            if self.cdp is not None:
                try:
                    await self.cdp.send("Page.setBypassCSP", {"enabled": True})
                except Exception:  # noqa: BLE001, S110
                    pass
            before = await page.evaluate(js.CLIPPED_JS)
            ov_before = await page.evaluate(js.TEXT_OVERLAP_JS)
            css = (
                "* { line-height: 1.5 !important; letter-spacing: 0.12em !important; word-spacing: 0.16em !important; }"
                " p { margin-bottom: 2em !important; }"
            )
            handle: Any = None
            adopted = False
            try:
                handle = await page.add_style_tag(content=css)
            except Exception:  # noqa: BLE001 - fallback se pagina CDP/CSP bloquear style tag
                await page.evaluate(
                    "(css) => { const s = new CSSStyleSheet(); s.replaceSync(css); "
                    "window.__a11yStressSheet = s; document.adoptedStyleSheets = [...document.adoptedStyleSheets, s]; }",
                    css,
                )
                adopted = True
            try:
                after = await page.evaluate(js.CLIPPED_JS)
                ov_after = await page.evaluate(js.TEXT_OVERLAP_JS)
            finally:
                if handle is not None:
                    await page.evaluate("(el) => el.remove()", handle)
                elif adopted:
                    await page.evaluate(
                        "() => { const s = window.__a11yStressSheet; "
                        "if (s) { document.adoptedStyleSheets = document.adoptedStyleSheets.filter(x => x !== s); "
                        "delete window.__a11yStressSheet; } }"
                    )
            seen = {(c["tag"], c["text"]) for c in before}
            ov_seen = {(o["first_tag"], o["first_text"], o["second_tag"], o["second_text"]) for o in ov_before}
            new_overlaps = [
                o for o in ov_after
                if (o["first_tag"], o["first_text"], o["second_tag"], o["second_text"]) not in ov_seen
            ]
            return {
                "kind": kind, "clipped_before": len(before),
                "newly_clipped_with_user_spacing": [c for c in after if (c["tag"], c["text"]) not in seen][:15],
                "overlaps_before": len(ov_before),
                "newly_overlapping_with_user_spacing": new_overlaps[:15],
            }
        raise SessionError("kind deve ser reflow_320 ou text_spacing")

    async def preview_css(self, target: str, css: str, revert: bool = False) -> dict[str, Any]:
        """Aplica CSS TEMPORARIO (so nesta sessao) para testar uma proposta de design sem tocar no site."""
        loc = self._locator(target)
        if await loc.count() == 0:
            raise SessionError("elemento nao encontrado (rode a11y_dossier de novo depois de navegar)")
        if revert:
            await loc.evaluate("el => { if (el.dataset.a11yOrigStyle !== undefined) { el.setAttribute('style', el.dataset.a11yOrigStyle); } }")
            return {"reverted": True}
        decls: dict[str, str] = {}
        for part in css.split(";"):
            if not part.strip():
                continue
            prop, sep, val = part.partition(":")
            prop, val = prop.strip().lower(), val.strip()
            if not sep or not _SAFE_CSS_PROP.match(prop) or re.search(r"url\(|@|<|expression|javascript", val, re.IGNORECASE):
                raise SessionError(f"declaracao CSS nao permitida: {part.strip()[:60]!r} (sem url(), @ ou HTML)")
            decls[prop] = val
        if not decls:
            raise SessionError("css vazio")
        result: dict[str, Any] = await loc.evaluate(
            """(el, decls) => {
              if (el.dataset.a11yOrigStyle === undefined) el.dataset.a11yOrigStyle = el.getAttribute('style') || '';
              const get = () => { const cs = getComputedStyle(el); const o = {}; for (const p of Object.keys(decls)) o[p] = cs.getPropertyValue(p); return o; };
              const before = get();
              for (const [p, v] of Object.entries(decls)) el.style.setProperty(p, v, 'important');
              const r = el.getBoundingClientRect();
              return {before, after: get(), size_after: {w: Math.round(r.width), h: Math.round(r.height)}};
            }""",
            decls,
        )
        return {"applied": decls, **result, "note": "temporario: vale so nesta sessao; use revert=true para desfazer"}


SESSION = Session()
