/**
 * Embeddable collection chat widget. No dependencies; renders in a shadow root.
 *
 *   <script src="https://host/chat/widget.js" data-api="https://host" defer></script>
 *
 * Optional `data-token`: an identity token minted by the host's backend.
 */
(() => {
  "use strict";

  const dataset = document.currentScript?.dataset ?? {};
  const config = {
    api: (dataset.api || "").replace(/\/+$/, ""),
    token: dataset.token || null,
    title: dataset.title || "Atendimento",
    accent: dataset.accent || "#1f7a5c",
    open: dataset.open === "true",
  };

  const STRINGS = {
    placeholder: "Mensagem",
    send: "Enviar",
    opening: "Conectando...",
    offline: "Não consegui conectar agora. Tente novamente em instantes.",
    rateLimited: "Muitas mensagens seguidas. Aguarde alguns segundos.",
    budgetSpent: "Você atingiu o limite diário de uso do assistente. Tente de novo amanhã.",
    expired: "Esta conversa expirou. Recarregue a página para começar outra.",
    handedOver: "Conversa transferida para uma pessoa da equipe.",
    automated: "Atendimento automático",
    today: "HOJE",
    record: "Gravar áudio",
    recording: "Gravando... solte para enviar",
    holdToRecord: "Segure o botão para gravar.",
    play: "Reproduzir áudio",
    pause: "Pausar áudio",
    audioRefused: "Não consegui ouvir esse áudio. Tente de novo ou escreva a sua mensagem.",
    noRecorder: "Gravação de áudio indisponível neste navegador. Escreva a sua mensagem.",
    micDenied: "Microfone bloqueado. Libere o acesso no navegador ou escreva a sua mensagem.",
    noMic: "Nenhum microfone encontrado. Escreva a sua mensagem.",
    micFailed: "Não consegui acessar o microfone. Escreva a sua mensagem.",
    confirmTitle: "Confirme o que entendemos",
    confirmYes: "Sim, é isso",
    confirmNo: "Não, vou corrigir",
    heard: "transcrição",
    confidence: "confiança",
    readBackRequired: "leitura de volta exigida",
    partialThread: "Não consegui carregar a conversa inteira. Pode faltar uma mensagem.",
    retryThread: "Tentar de novo",
  };

  const TICK_LABEL = {
    enviada: "Enviada",
    entregue: "Entregue",
    lida: "Lida",
    respondida: "Respondida",
  };
  const RANK = { enviada: 0, entregue: 1, lida: 2, respondida: 3 };

  // Mirrors the question in CONFIRM_PREFIX (src/collection/agents/responsive.py); keep in sync.
  const CONFIRM_MARKER = "Confirma que é isso?";
  const MAX_RECORD_MS = 110000;
  const MIN_RECORD_MS = 600;

  const STROKE = 'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"';
  const TICK_ONE = `<path d="M1 5.5L3.6 8 8.6 2.2" ${STROKE}/>`;
  const TICK_TWO = `<path d="M6.4 8l5-5.8" ${STROKE}/>`;

  const MIC_ICON = `
    <svg width="16" height="22" viewBox="0 0 16 22" fill="none" aria-hidden="true">
      <rect x="5" y="1" width="6" height="11" rx="3" fill="#fff"/>
      <path d="M2 10a6 6 0 0012 0M8 16v5" stroke="#fff" stroke-width="1.8" stroke-linecap="round"/>
    </svg>`;
  const SEND_ICON = `
    <svg width="20" height="20" viewBox="0 0 20 20" fill="none" aria-hidden="true">
      <path d="M2 10l16-7-6 15-2.5-6L2 10z" fill="#fff"/>
    </svg>`;
  const PLAY_ICON = `
    <svg width="10" height="12" viewBox="0 0 10 12" fill="none" aria-hidden="true">
      <path d="M1 1l8 5-8 5V1z" fill="#fff"/>
    </svg>`;
  const PAUSE_ICON = `
    <svg width="10" height="12" viewBox="0 0 10 12" fill="none" aria-hidden="true">
      <path d="M1 1h3v10H1zM6 1h3v10H6z" fill="#fff"/>
    </svg>`;
  const CHAT_ICON = `
    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"
      stroke-linejoin="round" aria-hidden="true">
      <path d="M4 5h16v11H9l-5 4z"/>
    </svg>`;

  const WAVE = [7, 14, 20, 11, 17, 22, 9, 15, 19, 12, 7, 16, 21, 10, 14, 8];

  const CSS = `
    :host { all: initial }
    * { box-sizing: border-box; font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif }

    .launcher {
      position: fixed; right: 20px; bottom: 20px; width: 56px; height: 56px; border-radius: 50%;
      border: 0; cursor: pointer; background: var(--accent); display: flex; align-items: center;
      justify-content: center; box-shadow: 0 2px 8px rgba(0,0,0,.2); z-index: 2147483000;
    }

    .panel {
      position: fixed; right: 20px; bottom: 88px; width: 390px; max-width: calc(100vw - 32px);
      height: 640px; max-height: calc(100vh - 120px); display: none; flex-direction: column;
      background: #efede6; color: #16201c; border-radius: 10px; overflow: hidden; z-index: 2147483000;
      box-shadow: 0 8px 28px rgba(0,0,0,.2);
    }
    .panel.open { display: flex }

    .head { background: #16423a; color: #fff; padding: 12px 16px; display: flex; align-items: center; gap: 12px; flex: none }
    .avatar {
      width: 40px; height: 40px; border-radius: 50%; background: #2e8f6e; display: flex;
      align-items: center; justify-content: center; font-size: 15px; font-weight: 600;
      letter-spacing: .5px; flex: none;
    }
    .who { flex: 1; min-width: 0 }
    .head h2 { margin: 0; font-size: 16px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis }
    .head p { margin: 2px 0 0; font-size: 12px; color: #a9cfc2 }

    .log { flex: 1; overflow-y: auto; padding: 16px 14px; display: flex; flex-direction: column; gap: 10px }
    .chip {
      align-self: center; background: #dcd8cc; color: #4a4f49; font-size: 11px; font-weight: 600;
      letter-spacing: .5px; padding: 5px 12px; border-radius: 10px;
    }

    .msg { max-width: 84%; padding: 10px 12px 7px; font-size: 14px; line-height: 1.45; white-space: pre-wrap; word-wrap: break-word }
    .msg.customer { background: #d4ede0; align-self: flex-end; border-radius: 14px 14px 4px 14px }
    .msg.agent { background: #fff; align-self: flex-start; border-radius: 14px 14px 14px 4px }
    .msg.system {
      align-self: center; background: #fdf2c7; border: 1px solid #f0d98a; font-size: 12px;
      border-radius: 10px; padding: 7px 12px; text-align: center;
    }
    .msg.system .retry {
      display: block; margin: 6px auto 0; background: #fff; color: #1f5c4b;
      border: 1px solid #cbb66a; border-radius: 8px; padding: 4px 10px; font-size: 12px;
      cursor: pointer; font-family: inherit;
    }
    .msg.system .retry[disabled] { opacity: .5; cursor: default }

    .meta {
      display: flex; align-items: center; justify-content: flex-end; gap: 4px; margin-top: 4px;
      font-size: 11px; color: #5a6b63; white-space: normal;
    }
    .tick { display: inline-flex; color: #7a8f85 }
    .tick.entregue { color: #7a8f85 }
    .tick.lida, .tick.respondida { color: #2e8f6e }
    .cite {
      display: block; margin-top: 6px; font-size: 11px; color: #4f6b5f;
      border-top: 1px solid rgba(0,0,0,.08); padding-top: 5px;
    }
    .typing { align-self: flex-start; font-size: 12px; color: #5a6b63 }
    .heard {
      align-self: flex-end; display: flex; align-items: center; gap: 6px; padding-right: 4px;
      font-size: 11px; color: #5a6b63;
    }

    .confirm {
      background: #fff8e1; border: 2px solid #b7791f; border-radius: 10px; padding: 10px 12px;
      margin: -2px -2px 8px; white-space: pre-wrap;
    }
    .confirm strong {
      display: block; font-size: 11px; letter-spacing: .6px; text-transform: uppercase;
      color: #7a4b00; margin-bottom: 4px;
    }
    .confirm .said { font-size: 15px; font-weight: 600; color: #16201c }
    .confirm .ask { display: flex; gap: 8px; margin-top: 10px }
    .confirm button {
      flex: 1; min-height: 40px; border-radius: 8px; font-size: 14px; font-weight: 600;
      cursor: pointer; border: 2px solid #1f7a5c;
    }
    .confirm button.yes { background: #1f7a5c; color: #fff }
    .confirm button.no { background: #fff; color: #1f7a5c }
    .confirm button:disabled { opacity: .5; cursor: not-allowed }

    .audio { display: flex; align-items: center; gap: 10px; min-width: 210px }
    .audio button {
      width: 32px; height: 32px; min-width: 32px; border-radius: 50%; border: 0;
      background: #1f7a5c; display: flex; align-items: center; justify-content: center; cursor: pointer;
    }
    .wave { display: flex; align-items: center; gap: 2px; flex: 1; height: 24px }
    .wave i { display: block; width: 2px; background: #9fb3a9; border-radius: 1px }
    .dur { font-size: 12px; color: #5a6b63 }

    .note { padding: 6px 14px; font-size: 12px; color: #5a4a1a; background: #fdf2c7; flex: none }
    .note[hidden] { display: none }

    form { display: flex; align-items: center; gap: 8px; padding: 8px 12px 16px; background: #efede6; flex: none }
    input {
      flex: 1; min-width: 0; padding: 11px 16px; border: 0; border-radius: 22px; font-size: 14px;
      background: #fff; color: #16201c;
    }
    input:focus-visible { outline: 2px solid #1f7a5c }
    input::placeholder { color: #5a6b63 }
    form button {
      width: 44px; height: 44px; min-width: 44px; border-radius: 50%; border: 0;
      background: #1f7a5c; display: flex; align-items: center; justify-content: center; cursor: pointer;
      touch-action: none; user-select: none; -webkit-user-select: none;
    }
    form button:focus-visible, .audio button:focus-visible { outline: 2px solid #16423a; outline-offset: 2px }
    form button[hidden] { display: none }
    form button.recording { background: #c0392b }
    button:disabled, input:disabled { opacity: .55; cursor: not-allowed }

    @media (max-width: 420px) {
      .panel { right: 8px; left: 8px; width: auto; bottom: 80px }
    }
  `;

  const host = document.createElement("div");
  host.setAttribute("data-collection-chat", "");

  const root = host.attachShadow({ mode: "open" });
  const style = document.createElement("style");
  style.textContent = CSS;
  root.appendChild(style);

  const title = escapeHtml(config.title);
  const placeholder = escapeHtml(STRINGS.placeholder);
  const wrap = document.createElement("div");
  wrap.style.setProperty("--accent", config.accent);
  wrap.innerHTML = `
    <button class="launcher" type="button" aria-label="Abrir atendimento">${CHAT_ICON}</button>
    <section class="panel" role="dialog" aria-label="${title}">
      <div class="head">
        <div class="avatar" aria-hidden="true">${escapeHtml(initials(config.title))}</div>
        <div class="who">
          <h2>${title}</h2>
          <p>${STRINGS.automated}</p>
        </div>
      </div>
      <div class="log" aria-live="polite"></div>
      <div class="note" role="status" hidden></div>
      <form>
        <input type="text" autocomplete="off" placeholder="${placeholder}" aria-label="${placeholder}"
          maxlength="1000" disabled>
        <button class="mic" type="button" aria-label="${escapeHtml(STRINGS.record)}" disabled>${MIC_ICON}</button>
        <button class="send" type="submit" aria-label="${escapeHtml(STRINGS.send)}" disabled>${SEND_ICON}</button>
      </form>
    </section>`;
  root.appendChild(wrap);

  const launcher = wrap.querySelector(".launcher");
  const panel = wrap.querySelector(".panel");
  const log = wrap.querySelector(".log");
  const note = wrap.querySelector(".note");
  const form = wrap.querySelector("form");
  const input = wrap.querySelector("input");
  const sendButton = wrap.querySelector("button.send");
  const micButton = wrap.querySelector("button.mic");

  let sessionId = null;
  let opening = false;
  let closed = false;
  let busy = false;
  let micAvailable = true;
  let dateChipShown = false;

  function escapeHtml(value) {
    const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
    return String(value).replace(/[&<>"']/g, (c) => entities[c]);
  }

  function initials(name) {
    const words = String(name).split(/\s+/).filter(Boolean);
    const first = (words[0] || "A").charAt(0);
    const second = words.length > 1 ? words[1].charAt(0) : "";
    return (first + second).toUpperCase();
  }

  const pad = (n) => String(n).padStart(2, "0");

  function clock() {
    const now = new Date();
    return `${pad(now.getHours())}:${pad(now.getMinutes())}`;
  }

  function mmss(seconds) {
    const whole = Math.max(0, Math.round(seconds));
    return `${Math.floor(whole / 60)}:${pad(whole % 60)}`;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.appendChild(document.createTextNode(text));
    return node;
  }

  function showNote(text) {
    note.textContent = text;
    note.hidden = false;
  }

  function clearNote() {
    note.hidden = true;
    note.textContent = "";
  }

  const inView = [];
  let observer = null;

  if (typeof IntersectionObserver === "function") {
    const onIntersect = (entries) => {
      for (const entry of entries) {
        const item = entry.target.__delivery;
        if (!item) continue;

        const at = inView.indexOf(item);
        if (entry.isIntersecting && at < 0) inView.push(item);
        if (!entry.isIntersecting && at >= 0) inView.splice(at, 1);
      }

      reportRead();
    };
    observer = new IntersectionObserver(onIntersect, { root: log, threshold: 0.6 });
  }

  function drawTick(item) {
    const { status, tick } = item;
    tick.className = `tick ${status}`;
    tick.setAttribute("role", "img");
    tick.setAttribute("aria-label", TICK_LABEL[status]);
    tick.setAttribute("title", TICK_LABEL[status]);

    const second = status === "enviada" ? "" : TICK_TWO;
    tick.innerHTML = `
      <svg width="15" height="10" viewBox="0 0 15 10" fill="none" aria-hidden="true">
        ${TICK_ONE}${second}
      </svg>`;
  }

  function report(item, status) {
    if (RANK[status] <= RANK[item.status] || !sessionId) return item.chain;

    // Serialised so `lida` cannot overtake `entregue`.
    item.chain = item.chain.then(async () => {
      if (RANK[status] <= RANK[item.status]) return;

      const path = `/chat/sessions/${encodeURIComponent(sessionId)}/deliveries/${encodeURIComponent(item.id)}`;
      let body;
      try {
        body = await postJson(path, { status });
      } catch {
        return;
      }

      if (body && RANK[body.status] > RANK[item.status]) {
        item.status = body.status;
        drawTick(item);
      }
    });

    return item.chain;
  }

  function reportRead() {
    if (document.visibilityState === "hidden") return;
    for (const item of inView.slice()) report(item, "lida");
  }
  document.addEventListener("visibilitychange", reportRead);

  function track(bubble, deliveryId, metaRow) {
    const item = {
      id: deliveryId,
      status: "enviada",
      tick: el("span"),
      chain: Promise.resolve(),
    };
    metaRow.appendChild(item.tick);
    drawTick(item);

    bubble.__delivery = item;
    report(item, "entregue");
    if (observer) observer.observe(bubble);
  }

  function showDateChip() {
    if (dateChipShown) return;
    dateChipShown = true;
    log.appendChild(el("div", "chip", STRINGS.today));
  }

  function appendMeta(bubble) {
    const meta = el("div", "meta");
    meta.appendChild(el("span", "", clock()));
    bubble.appendChild(meta);
    bubble.__meta = meta;
    return meta;
  }

  // Text nodes only: replies are generated and must never be parsed as HTML.
  function append(role, text, citations, deliveryId) {
    const bubble = el("div", `msg ${role}`);

    if (role === "system") {
      bubble.appendChild(document.createTextNode(text));
      push(bubble);
      return bubble;
    }

    showDateChip();

    const hasCitations = Boolean(citations && citations.length);
    // Sources also arrive as `citations`; drop the copy embedded in the text.
    if (hasCitations) text = text.replace(/\s*\n\s*Fonte:[^\n]*$/, "");

    const body = el("div", "", text);
    bubble.appendChild(body);
    bubble.__body = body;
    if (hasCitations) bubble.appendChild(el("span", "cite", `Fonte: ${citations.join(", ")}`));

    const meta = appendMeta(bubble);
    push(bubble);

    if (role === "agent" && deliveryId) track(bubble, deliveryId, meta);
    return bubble;
  }

  function push(bubble) {
    log.appendChild(bubble);
    log.scrollTop = log.scrollHeight;
  }

  function appendConfirmation(text, citations, deliveryId) {
    const cut = text.indexOf(CONFIRM_MARKER);
    const end = cut + CONFIRM_MARKER.length;
    const readBack = cut < 0 ? text : text.slice(0, end);
    const rest = cut < 0 ? "" : text.slice(end).trimStart();

    const bubble = append("agent", rest, citations, deliveryId);
    if (!rest) bubble.__body.remove();

    const card = el("div", "confirm");
    card.setAttribute("role", "group");
    card.setAttribute("aria-label", STRINGS.confirmTitle);
    card.appendChild(el("strong", "", STRINGS.confirmTitle));
    card.appendChild(el("div", "said", readBack));

    const yes = el("button", "yes", STRINGS.confirmYes);
    const no = el("button", "no", STRINGS.confirmNo);
    yes.type = "button";
    no.type = "button";

    const answer = (reply) => {
      yes.disabled = true;
      no.disabled = true;
      if (!busy && !closed) send(reply);
    };
    yes.addEventListener("click", () => answer("Sim, é isso."));
    no.addEventListener("click", () => answer("Não, não é isso."));

    const ask = el("div", "ask");
    ask.append(yes, no);
    card.appendChild(ask);

    bubble.prepend(card);
    log.scrollTop = log.scrollHeight;
    return bubble;
  }

  function appendAudio(blobUrl, seconds) {
    showDateChip();

    const play = el("button");
    play.type = "button";

    const showPlay = () => {
      play.innerHTML = PLAY_ICON;
      play.setAttribute("aria-label", STRINGS.play);
    };
    const showPause = () => {
      play.innerHTML = PAUSE_ICON;
      play.setAttribute("aria-label", STRINGS.pause);
    };
    showPlay();

    const wave = el("div", "wave");
    wave.setAttribute("aria-hidden", "true");
    for (const height of WAVE) {
      const bar = el("i");
      bar.style.height = `${height}px`;
      wave.appendChild(bar);
    }

    const row = el("div", "audio");
    row.append(play, wave, el("span", "dur", mmss(seconds)));

    const bubble = el("div", "msg customer");
    bubble.appendChild(row);
    appendMeta(bubble);

    let player = null;
    play.addEventListener("click", () => {
      if (!player) {
        player = new Audio(blobUrl);
        player.addEventListener("ended", showPlay);
      }

      if (player.paused) {
        player.play();
        showPause();
      } else {
        player.pause();
        showPlay();
      }
    });

    push(bubble);
    return bubble;
  }

  function appendHeard(body) {
    const parts = [STRINGS.heard];
    if (typeof body.transcription_confidence === "number" && body.transcript) {
      parts.push(`${STRINGS.confidence} ${body.transcription_confidence.toFixed(2)}`);
    }
    if (body.needs_confirmation) parts.push(STRINGS.readBackRequired);

    const line = el("div", "heard", parts.join(" · "));
    if (body.transcript) line.title = body.transcript;
    push(line);
  }

  function syncActions() {
    const typed = input.value.trim().length > 0;
    sendButton.hidden = micAvailable && !typed;
    micButton.hidden = !micAvailable || typed;
  }
  input.addEventListener("input", syncActions);

  function setEnabled(enabled) {
    busy = !enabled;
    input.disabled = !enabled;
    sendButton.disabled = !enabled;
    micButton.disabled = !enabled || !micAvailable;
  }

  function finish(message) {
    closed = true;
    setEnabled(false);
    if (message) append("system", message);
  }

  function httpError(message, status, retryAfter) {
    const error = new Error(message);
    error.status = status;
    // Only the daily budget sends it; the per-minute limit does not.
    error.retryAfter = retryAfter || null;
    return error;
  }

  async function request(path, options) {
    const response = await fetch(config.api + path, options);
    if (response.status === 204) return null;

    let body;
    try {
      body = await response.json();
    } catch {
      throw httpError(response.statusText, response.status);
    }

    if (!response.ok) {
      throw httpError(
        body?.detail || response.statusText,
        response.status,
        response.headers.get("Retry-After"),
      );
    }
    return body;
  }

  function postJson(path, payload) {
    return request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  const sessionPath = (suffix = "") => `/chat/sessions/${encodeURIComponent(sessionId)}${suffix}`;

  async function openSession() {
    if (sessionId || opening) return;

    opening = true;
    append("system", STRINGS.opening);

    try {
      const body = await postJson("/chat/sessions", { token: config.token });
      sessionId = body.session_id;
      await loadThread(body);
      setEnabled(true);
      input.focus();
    } catch {
      log.innerHTML = "";
      append("system", STRINGS.offline);
    }

    opening = false;
  }

  // open() already drained the mailbox, so a failed fetch must be visible and retryable.
  async function loadThread(opened) {
    let thread;
    try {
      thread = await request(sessionPath(), { method: "GET" });
    } catch {
      render([{ role: "agent", text: opened.greeting, delivery_id: opened.delivery_id }]);

      const notice = append("system", STRINGS.partialThread);
      const retry = el("button", "retry", STRINGS.retryThread);
      retry.type = "button";
      retry.addEventListener("click", async () => {
        retry.disabled = true;
        await loadThread(opened);
        input.focus();
      });
      notice.appendChild(retry);
      return;
    }

    render(thread?.turns ?? []);
  }

  function render(turns) {
    log.innerHTML = "";
    dateChipShown = false;
    inView.length = 0;

    for (const turn of turns) {
      if (turn.role !== "agent" && turn.role !== "customer") continue;
      append(turn.role, turn.text, null, turn.delivery_id);
    }
  }

  function showTyping() {
    const typing = el("div", "typing", "...");
    push(typing);
    return typing;
  }

  function showReply(body) {
    if (body.needs_confirmation) {
      appendConfirmation(body.text, body.citations, body.delivery_id);
    } else {
      append("agent", body.text, body.citations, body.delivery_id);
    }

    if (body.escalated) finish(STRINGS.handedOver);
    else if (body.opted_out) finish(null);
    else setEnabled(true);

    input.focus();
  }

  function showFailure(error, refused) {
    switch (error.status) {
      case 409:
        finish(STRINGS.handedOver);
        return;
      case 404:
        finish(STRINGS.expired);
        return;
      case 429:
        append("system", error.retryAfter ? STRINGS.budgetSpent : STRINGS.rateLimited);
        break;
      case 422:
        append("system", refused || STRINGS.offline);
        break;
      default:
        append("system", STRINGS.offline);
    }

    setEnabled(true);
  }

  async function send(text) {
    append("customer", text);
    setEnabled(false);
    const typing = showTyping();

    try {
      const body = await postJson(sessionPath("/messages"), { text });
      typing.remove();
      showReply(body);
    } catch (error) {
      typing.remove();
      showFailure(error);
    }
  }

  async function sendAudio(blob, seconds, extension) {
    appendAudio(URL.createObjectURL(blob), seconds);
    setEnabled(false);
    const typing = showTyping();

    const data = new FormData();
    data.append("file", blob, `voz.${extension}`);

    try {
      const body = await request(sessionPath("/audio"), { method: "POST", body: data });
      typing.remove();
      appendHeard(body);
      showReply(body);
    } catch (error) {
      typing.remove();
      showFailure(error, STRINGS.audioRefused);
    }
  }

  function disableMic(reason) {
    micAvailable = false;
    syncActions();
    showNote(reason);
  }

  function pickMime() {
    const candidates = [
      ["audio/ogg;codecs=opus", "ogg"],
      ["audio/webm;codecs=opus", "webm"],
      ["audio/webm", "webm"],
      ["audio/mp4", "m4a"],
    ];

    if (typeof MediaRecorder.isTypeSupported === "function") {
      const supported = candidates.find(([mime]) => MediaRecorder.isTypeSupported(mime));
      if (supported) return supported;
    }

    return ["", "webm"];
  }

  let recording = null;
  let starting = false;
  let releasedEarly = false;

  function stopTracks(stream) {
    for (const track of stream.getTracks()) track.stop();
  }

  function micErrorMessage(error) {
    const name = error?.name || "";
    if (name === "NotAllowedError" || name === "SecurityError") return STRINGS.micDenied;
    if (name === "NotFoundError" || name === "OverconstrainedError") return STRINGS.noMic;
    return STRINGS.micFailed;
  }

  async function startRecording() {
    if (!micAvailable || busy || closed || recording || starting || !sessionId) return;

    starting = true;
    releasedEarly = false;
    clearNote();

    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (error) {
      starting = false;
      disableMic(micErrorMessage(error));
      return;
    }

    starting = false;
    if (releasedEarly) {
      stopTracks(stream);
      return;
    }

    const [mimeType, extension] = pickMime();
    let recorder;
    try {
      recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    } catch {
      stopTracks(stream);
      disableMic(STRINGS.micFailed);
      return;
    }

    const state = { recorder, chunks: [], startedAt: Date.now(), timer: null };
    recording = state;

    recorder.addEventListener("dataavailable", (event) => {
      if (event.data && event.data.size) state.chunks.push(event.data);
    });

    recorder.addEventListener("stop", () => {
      stopTracks(stream);

      const elapsed = Date.now() - state.startedAt;
      if (elapsed < MIN_RECORD_MS || !state.chunks.length) {
        showNote(STRINGS.holdToRecord);
        return;
      }

      const type = recorder.mimeType || mimeType || "audio/webm";
      sendAudio(new Blob(state.chunks, { type }), elapsed / 1000, extension);
    });

    recorder.start();
    state.timer = setTimeout(stopRecording, MAX_RECORD_MS);

    micButton.classList.add("recording");
    input.placeholder = STRINGS.recording;
    input.disabled = true;
  }

  function stopRecording() {
    releasedEarly = true;
    const state = recording;
    if (!state) return;

    recording = null;
    clearTimeout(state.timer);

    micButton.classList.remove("recording");
    input.placeholder = STRINGS.placeholder;
    if (!busy) input.disabled = false;

    if (state.recorder.state !== "inactive") state.recorder.stop();
  }

  const isHoldKey = (event) => event.key === " " || event.key === "Enter";

  function setupMic() {
    const supported =
      typeof window.MediaRecorder === "function" &&
      typeof navigator.mediaDevices?.getUserMedia === "function";
    if (!supported) {
      disableMic(STRINGS.noRecorder);
      return;
    }

    micButton.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      try {
        micButton.setPointerCapture?.(event.pointerId);
      } catch {
        // Some pointers cannot be captured; recording still works without it.
      }
      startRecording();
    });
    micButton.addEventListener("pointerup", stopRecording);
    micButton.addEventListener("pointercancel", stopRecording);
    micButton.addEventListener("contextmenu", (event) => event.preventDefault());

    micButton.addEventListener("keydown", (event) => {
      if (!isHoldKey(event) || event.repeat) return;
      event.preventDefault();
      startRecording();
    });
    micButton.addEventListener("keyup", (event) => {
      if (isHoldKey(event)) stopRecording();
    });
    micButton.addEventListener("blur", stopRecording);
  }

  setupMic();
  syncActions();

  launcher.addEventListener("click", () => {
    const isOpen = panel.classList.toggle("open");
    if (isOpen && !closed) openSession();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();

    const text = input.value.trim();
    if (!text || !sessionId || closed) return;

    input.value = "";
    syncActions();
    send(text);
  });

  function mount() {
    document.body.appendChild(host);
    if (config.open) {
      panel.classList.add("open");
      openSession();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }

  window.collectionChat = {
    open() {
      panel.classList.add("open");
      if (!closed) openSession();
    },
    close() {
      panel.classList.remove("open");
    },
  };
})();
