/**
 * Webhook de Telegram para "Superchollazos y sorteos".
 *
 * Reacciona al instante (sin esperar al cron de GitHub Actions, que puede
 * tardar horas en dispararse solo) a:
 *   - /start -> responde con un botón "Revisar ofertas ahora".
 *   - pulsar ese botón -> dispara el workflow "revisa.yml" en GitHub vía
 *     la API (workflow_dispatch), que es quien de verdad revisa el canal,
 *     genera las imágenes y las envía por Telegram.
 *
 * Secrets necesarios (Cloudflare → Settings → Variables and Secrets):
 *   - TELEGRAM_BOT_TOKEN
 *   - GITHUB_PAT (fine-grained, permisos Contents+Actions sobre este repo)
 *   - TELEGRAM_WEBHOOK_SECRET (cadena aleatoria; debe coincidir con el
 *     secret_token usado al registrar el webhook con setWebhook)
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

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("ok", { status: 200 });
    }

    // Verifica que la petición viene realmente de Telegram (secret_token
    // fijado al registrar el webhook con setWebhook, ver README del paso
    // de despliegue) y no de un tercero que adivine la URL.
    const secretHeader = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
    if (secretHeader !== env.TELEGRAM_WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    const update = await request.json().catch(() => null);
    if (!update) {
      return new Response("ok", { status: 200 });
    }

    const token = env.TELEGRAM_BOT_TOKEN;

    // Caso 1: el usuario escribe /start (o /revisar) en el chat privado.
    const message = update.message;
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

    // Caso 2: el usuario pulsa el botón "Revisar ofertas ahora".
    const callback = update.callback_query;
    if (callback && callback.data === "revisar") {
      // Responde al instante para que el botón deje de "cargar" en Telegram.
      await sendTelegram("answerCallbackQuery", token, {
        callback_query_id: callback.id,
        text: "Revisando...",
      });
      await sendTelegram("sendMessage", token, {
        chat_id: callback.message.chat.id,
        text: "🔄 Revisando el canal de ofertas, te aviso en cuanto termine...",
      });

      const status = await triggerGithubWorkflow(env);
      if (status !== 204) {
        await sendTelegram("sendMessage", token, {
          chat_id: callback.message.chat.id,
          text: `⚠️ No se pudo arrancar la revisión (GitHub respondió ${status}).`,
        });
      }
      return new Response("ok", { status: 200 });
    }

    return new Response("ok", { status: 200 });
  },
};
