/**
 * Webhook de Telegram para "Superchollazos y sorteos".
 *
 * Telegram entrega aquí, al instante, cada update del bot (webhook). El
 * Worker:
 *   1. Guarda el update en D1 (tabla `updates`), que hace de cola: es lo
 *      que antes devolvía getUpdates. Con el webhook activo, getUpdates
 *      deja de funcionar, así que GitHub Actions lee de aquí (GET /queue).
 *   2. Si es una publicación del canal de ofertas, arranca al momento el
 *      workflow "revisa.yml" (workflow_dispatch). Si llegan varias
 *      seguidas, GitHub deja como mucho una ejecución en espera
 *      (concurrency), y esa ejecución recoge todo lo que haya en la cola.
 *   3. /start o /revisar en el chat privado -> botón "Revisar ofertas
 *      ahora", que también arranca el workflow.
 *
 * Secrets (wrangler secret put ...):
 *   - TELEGRAM_BOT_TOKEN
 *   - GITHUB_PAT  (fine-grained, solo este repo, permiso Actions: write)
 *   - TELEGRAM_WEBHOOK_SECRET (el secret_token usado en setWebhook)
 * La cola se protege con una clave derivada del token del bot
 * (sha256("queue:" + token)), que GitHub Actions ya conoce por su propio
 * secret TELEGRAM_BOT_TOKEN: no hace falta ningún secret nuevo allí.
 */

async function sendTelegram(method, token, body) {
  const resp = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  return resp.json();
}

async function triggerGithubWorkflow(env) {
  const url =
    `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}` +
    `/actions/workflows/${env.GITHUB_WORKFLOW_FILE}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_PAT}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "superchollazos-telegram-webhook",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  return resp.status;
}

async function sha256Hex(text) {
  const data = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function sourceChannelMatches(chat, env) {
  if (!chat) return false;
  const wanted = String(env.SOURCE_CHANNEL || "").replace(/^@/, "").toLowerCase();
  return (
    (chat.username && chat.username.toLowerCase() === wanted) ||
    String(chat.id) === wanted
  );
}

async function handleQueue(request, env, url) {
  const expected = await sha256Hex(`queue:${env.TELEGRAM_BOT_TOKEN}`);
  if (request.headers.get("X-Queue-Key") !== expected) {
    return new Response("forbidden", { status: 403 });
  }
  const offset = parseInt(url.searchParams.get("offset") || "0", 10) || 0;
  // Limpieza: lo de más de 3 días ya no hace falta.
  await env.DB.prepare("DELETE FROM updates WHERE received_at < ?")
    .bind(Date.now() - 3 * 24 * 3600 * 1000)
    .run();
  const { results } = await env.DB.prepare(
    "SELECT body FROM updates WHERE update_id >= ? ORDER BY update_id LIMIT 500"
  )
    .bind(offset)
    .all();
  const updates = results.map((r) => JSON.parse(r.body));
  return new Response(JSON.stringify({ ok: true, result: updates }), {
    headers: { "content-type": "application/json" },
  });
}

// --- Bot "Control revisa" (bot aparte, solo para pedir revisiones) ---
// Su webhook apunta a /control. Secrets: CONTROL_BOT_TOKEN y
// CONTROL_WEBHOOK_SECRET. No mete nada en la cola de ofertas: solo
// arranca la revisión y, al terminar, GitHub Actions le pasa el
// resultado por /notify para contestar.

// GET /amazon-image?asin=XXXX&tag=yyy-21 -> {"image": url} con la API
// oficial de Amazon Afiliados (Creators API). Las claves son secretos
// del Worker (AMAZON_CREDENTIAL_ID / AMAZON_CREDENTIAL_SECRET).
let amazonToken = null; // {token, until, endpoint}
const AMAZON_TOKEN_ENDPOINTS = [
  "https://api.amazon.co.uk/auth/o2/token", // 3.2 Europa (España)
  "https://api.amazon.com/auth/o2/token",   // 3.1 Norteamérica
  "https://api.amazon.co.jp/auth/o2/token", // 3.3 Lejano Oriente
];
async function getAmazonToken(env) {
  if (amazonToken && Date.now() < amazonToken.until) return amazonToken.token;
  let lastError = "";
  const order = amazonToken ? [amazonToken.endpoint, ...AMAZON_TOKEN_ENDPOINTS] : AMAZON_TOKEN_ENDPOINTS;
  for (const endpoint of order) {
    const resp = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        grant_type: "client_credentials",
        client_id: env.AMAZON_CREDENTIAL_ID,
        client_secret: env.AMAZON_CREDENTIAL_SECRET,
        scope: "creatorsapi::default",
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.access_token) {
      amazonToken = { token: data.access_token, until: Date.now() + ((data.expires_in || 3600) - 300) * 1000, endpoint };
      return amazonToken.token;
    }
    lastError = data.error || String(resp.status);
  }
  throw new Error("token: " + lastError);
}
async function handleAmazonImage(request, env, url) {
  const expected = await sha256Hex(`queue:${env.TELEGRAM_BOT_TOKEN}`);
  if (request.headers.get("X-Queue-Key") !== expected) return new Response("forbidden", { status: 403 });
  const asin = (url.searchParams.get("asin") || "").toUpperCase();
  const tag = url.searchParams.get("tag") || env.AMAZON_PARTNER_TAG || "";
  if (!/^[A-Z0-9]{10}$/.test(asin) || !tag) return Response.json({ error: "params" }, { status: 400 });
  if (!env.AMAZON_CREDENTIAL_ID || !env.AMAZON_CREDENTIAL_SECRET) return Response.json({ error: "nokeys" }, { status: 503 });
  let token;
  try { token = await getAmazonToken(env); } catch (e) { return Response.json({ error: String(e.message || e) }, { status: 502 }); }
  const ask = (resources) => fetch("https://creatorsapi.amazon/catalog/v1/getItems", {
    method: "POST",
    headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json", "x-marketplace": "www.amazon.es" },
    body: JSON.stringify({ itemIds: [asin], itemIdType: "ASIN", marketplace: "www.amazon.es", partnerTag: tag, resources }),
  });
  // La API solo admite large/medium (máx. 500 px); hiRes da error.
  const resp = await ask(["images.primary.large", "images.primary.medium"]);
  const data = await resp.json().catch(() => ({}));
  const items = (data.itemsResult || data.itemResults || {}).items || [];
  const item = items.find((i) => (i.asin || "").toUpperCase() === asin) || items[0];
  const primary = item && item.images && item.images.primary;
  const img = primary && ((primary.hiRes && primary.hiRes.url) || (primary.large && primary.large.url) || (primary.medium && primary.medium.url));
  if (!img) return Response.json({ error: "noimage", status: resp.status, detail: JSON.stringify(data.errors || data).slice(0, 300) });
  return Response.json({ image: img });
}

async function handleControlBot(request, env) {
  if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.CONTROL_WEBHOOK_SECRET) {
    return new Response("forbidden", { status: 403 });
  }
  const update = await request.json().catch(() => null);
  if (!update) return new Response("ok", { status: 200 });
  const token = env.CONTROL_BOT_TOKEN;

  const message = update.message;
  if (message && typeof message.text === "string") {
    const text = message.text.trim();
    if (text === "/start" || text === "/revisar" || text.toLowerCase() === "revisa") {
      await sendTelegram("sendMessage", token, {
        chat_id: message.chat.id,
        text: "Hola 👋 Pulsa el botón para revisar el canal de ofertas ahora mismo.",
        reply_markup: {
          inline_keyboard: [[{ text: "🔍 Revisar ofertas ahora", callback_data: "revisar" }]],
        },
      });
    }
    return new Response("ok", { status: 200 });
  }

  const callback = update.callback_query;
  if (callback && callback.data === "revisar") {
    await sendTelegram("answerCallbackQuery", token, {
      callback_query_id: callback.id,
      text: "Revisando...",
    });
    const chatId = callback.message.chat.id;
    await env.DB.prepare(
      "INSERT OR REPLACE INTO pending_notify (chat_id, requested_at) VALUES (?, ?)"
    )
      .bind(chatId, Date.now())
      .run();
    const status = await triggerGithubWorkflow(env);
    await sendTelegram("sendMessage", token, {
      chat_id: chatId,
      text:
        status === 204
          ? "🔄 Revisando el canal de ofertas... te aviso al terminar (1-2 min)."
          : `⚠️ No se pudo arrancar la revisión (GitHub respondió ${status}).`,
    });
  }
  return new Response("ok", { status: 200 });
}

// GitHub Actions llama aquí al terminar cada revisión con el resumen; se
// reenvía (con el bot Control revisa) a quien lo estuviera esperando.
async function handleNotify(request, env) {
  const expected = await sha256Hex(`queue:${env.TELEGRAM_BOT_TOKEN}`);
  if (request.method !== "POST" || request.headers.get("X-Queue-Key") !== expected) {
    return new Response("forbidden", { status: 403 });
  }
  const body = await request.json().catch(() => ({}));
  const text = String(body.text || "").slice(0, 1000);
  const { results } = await env.DB.prepare("SELECT chat_id FROM pending_notify").all();
  let sent = 0;
  if (text && env.CONTROL_BOT_TOKEN) {
    for (const r of results) {
      await sendTelegram("sendMessage", env.CONTROL_BOT_TOKEN, { chat_id: r.chat_id, text });
      sent++;
    }
    await env.DB.prepare("DELETE FROM pending_notify").run();
  }
  return new Response(JSON.stringify({ ok: true, sent }), {
    headers: { "content-type": "application/json" },
  });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/queue") {
      return handleQueue(request, env, url);
    }
    if (request.method === "GET" && url.pathname === "/amazon-image") {
      return handleAmazonImage(request, env, url);
    }
    if (request.method !== "POST") {
      return new Response("ok", { status: 200 });
    }

    if (url.pathname === "/control") {
      return handleControlBot(request, env);
    }
    if (url.pathname === "/notify") {
      return handleNotify(request, env);
    }

    // Verifica que la petición viene realmente de Telegram.
    const secretHeader = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
    if (secretHeader !== env.TELEGRAM_WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    const update = await request.json().catch(() => null);
    if (!update || typeof update.update_id !== "number") {
      return new Response("ok", { status: 200 });
    }

    // 1. Guardar en la cola (idempotente: Telegram puede reenviar).
    await env.DB.prepare(
      "INSERT OR IGNORE INTO updates (update_id, body, received_at) VALUES (?, ?, ?)"
    )
      .bind(update.update_id, JSON.stringify(update), Date.now())
      .run();

    const token = env.TELEGRAM_BOT_TOKEN;

    // 2. Publicación nueva en el canal de ofertas -> revisar ya.
    const post = update.channel_post || update.message;
    if (post && sourceChannelMatches(post.chat, env)) {
      ctx.waitUntil(triggerGithubWorkflow(env));
      return new Response("ok", { status: 200 });
    }

    // 3. Respuesta a una oferta en el chat privado = corrección.
    const message = update.message;
    if (message && message.chat && message.chat.type === "private" && message.reply_to_message) {
      await sendTelegram("sendMessage", token, {
        chat_id: message.chat.id,
        reply_to_message_id: message.message_id,
        text: "✏️ Recibido, la corrijo y te la cambio en 1-2 min.",
      });
      ctx.waitUntil(triggerGithubWorkflow(env));
      return new Response("ok", { status: 200 });
    }

    // 3b. Mensaje suelto (sin responder) en el chat privado = corrección
    //     de la última oferta enviada.
    if (
      message && message.chat && message.chat.type === "private" && !message.reply_to_message &&
      ((typeof message.text === "string" && message.text.trim() && !message.text.trim().startsWith("/")) || message.photo)
    ) {
      await sendTelegram("sendMessage", token, {
        chat_id: message.chat.id,
        reply_to_message_id: message.message_id,
        text: "✏️ Recibido. Lo aplico a la última oferta que te mandé (si era otra, respóndeme directamente a esa oferta). En 1-2 min te la cambio.",
      });
      ctx.waitUntil(triggerGithubWorkflow(env));
      return new Response("ok", { status: 200 });
    }

    // 4. /start, /revisar o /ayuda en el chat privado.
    if (message && typeof message.text === "string" && /^\/(ayuda|help)$/.test(message.text.trim())) {
      await sendTelegram("sendMessage", token, {
        chat_id: message.chat.id,
        text:
          "Bajo cada oferta tienes 🔄 Rehacer y 🗑 Quitar del canal.\n\n" +
          "Para corregirla, respóndeme a su mensaje con líneas como:\n" +
          "• título: …\n• etiqueta: 2x1 / 3x2 / PROMO / sin etiqueta\n• descuento: 50\n" +
          "• precio: 9,99€ · antes: 19,99€\n• enlace: https://…\n" +
          "• es reseña personal / es reseña de clienta / no es reseña\n" +
          "O respóndele con una foto para usarla como foto del producto.",
      });
      return new Response("ok", { status: 200 });
    }
    if (message && typeof message.text === "string") {
      const text = message.text.trim();
      if (text === "/start" || text === "/revisar") {
        await sendTelegram("sendMessage", token, {
          chat_id: message.chat.id,
          text: "Hola 👋 Pulsa el botón para revisar el canal de ofertas ahora mismo.",
          reply_markup: {
            inline_keyboard: [[{ text: "🔍 Revisar ofertas ahora", callback_data: "revisar" }]],
          },
        });
      }
      return new Response("ok", { status: 200 });
    }

    const callback = update.callback_query;
    const fotoMatch = callback && /^foto:(\d+)$/.exec(callback.data || "");
    if (fotoMatch) {
      await sendTelegram("answerCallbackQuery", token, { callback_query_id: callback.id });
      const title = ((callback.message && callback.message.caption) || "").split("\n")[0].slice(0, 80);
      await sendTelegram("sendMessage", token, {
        chat_id: callback.message.chat.id,
        reply_to_message_id: callback.message.message_id,
        text: `📷 Mándame la foto${title ? ` para «${title}»` : ""} respondiendo a este mensaje.\n(oferta n.º ${fotoMatch[1]})`,
        reply_markup: { force_reply: true, input_field_placeholder: "Adjunta la foto del producto" },
      });
      return new Response("ok", { status: 200 });
    }
    if (callback && /^(rehacer|quitar):\d+$|^titulo:\d+:\d+$/.test(callback.data || "")) {
      const quitar = callback.data.startsWith("quitar");
      await sendTelegram("answerCallbackQuery", token, {
        callback_query_id: callback.id,
        text: quitar ? "Quitándola del canal… (1-2 min)" : "Rehaciéndola… (1-2 min)",
      });
      ctx.waitUntil(triggerGithubWorkflow(env));
      return new Response("ok", { status: 200 });
    }
    if (callback && callback.data === "revisar") {
      await sendTelegram("answerCallbackQuery", token, {
        callback_query_id: callback.id,
        text: "Revisando...",
      });
      const status = await triggerGithubWorkflow(env);
      await sendTelegram("sendMessage", token, {
        chat_id: callback.message.chat.id,
        text:
          status === 204
            ? "🔄 Revisando el canal de ofertas... te aviso al terminar (1-2 min)."
            : `⚠️ No se pudo arrancar la revisión (GitHub respondió ${status}).`,
      });
      return new Response("ok", { status: 200 });
    }

    return new Response("ok", { status: 200 });
  },
};
