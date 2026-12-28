// Sends the BOINC project site's email (README.md): POST /send with the relay token and
// {"to", "subject", "text", "html"?} sends one message to one address, always from FROM.
// Answers carry a code and never an address or any of the message; nothing is logged.

export const FROM = { email: "noreply@boinc.usnewsmap.com", name: "usnewsmap OCR" };

// sendmail.py takes messages up to 200 KiB; JSON escapes can make each byte six.
const MAX_BYTES = 1280 * 1024;
const MAX_SUBJECT = 300;
// One plain address: no display name, list, whitespace or control character.
const ADDRESS = /^[^\s@,;:<>()[\]\\"\u0000-\u001f\u007f]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$/i;

const answer = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });

const digest = async (text) =>
  new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));

// Compares digests, so the time taken says nothing about the token.
async function authorised(request, token) {
  if (typeof token !== "string" || token.length < 32) return false;
  const [given, wanted] = await Promise.all([
    digest(request.headers.get("authorization") ?? ""),
    digest(`Bearer ${token}`),
  ]);
  let differs = 0;
  for (let i = 0; i < wanted.length; i++) differs |= given[i] ^ wanted[i];
  return differs === 0;
}

// Only the domain ignores case: some mail systems tell A@ and a@ apart.
const mailbox = (address) => {
  const at = address.lastIndexOf("@");
  return address.slice(0, at) + address.slice(at).toLowerCase();
};

// ALLOWED_TO is a comma-separated list of addresses, or "*" for any. Unset or empty allows none.
export function allowed(to, list) {
  const entries = String(list ?? "").split(",").map((x) => x.trim()).filter(Boolean);
  return entries.includes("*") || entries.map(mailbox).includes(mailbox(to));
}

async function readBody(request) {
  if (Number(request.headers.get("content-length") ?? 0) > MAX_BYTES) return null;
  const chunks = [];
  let size = 0;
  for await (const chunk of request.body ?? []) {
    size += chunk.byteLength;
    if (size > MAX_BYTES) return null;
    chunks.push(chunk);
  }
  return new TextDecoder().decode(await new Blob(chunks).arrayBuffer());
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== "/send") return answer(404, { error: "not_found" });
    if (request.method !== "POST") return answer(405, { error: "method" });
    if (!(await authorised(request, env.RELAY_TOKEN))) return answer(401, { error: "unauthorised" });

    const raw = await readBody(request);
    if (raw === null) return answer(413, { error: "too_large" });
    let message;
    try {
      message = JSON.parse(raw);
    } catch {
      return answer(400, { error: "json" });
    }
    const { to, subject, text, html } = message ?? {};
    if (typeof to !== "string" || !ADDRESS.test(to)) return answer(400, { error: "to" });
    if (typeof subject !== "string" || !subject.trim() || [...subject].length > MAX_SUBJECT ||
        /[\u0000-\u001f\u007f]/.test(subject)) return answer(400, { error: "subject" });
    for (const part of [text, html]) {
      if (part !== undefined && typeof part !== "string") return answer(400, { error: "body" });
    }
    if (!text && !html) return answer(400, { error: "body" });
    if (!allowed(to, env.ALLOWED_TO)) return answer(403, { error: "recipient_not_allowed" });

    try {
      const sent = await env.EMAIL.send({
        to,
        from: FROM,
        subject,
        ...(text ? { text } : {}),
        ...(html ? { html } : {}),
        headers: { "Auto-Submitted": "auto-generated" },
      });
      return answer(200, { id: sent?.messageId ?? null });
    } catch (error) {
      // The error's text can hold the address, so only its code goes back.
      const code = /^E_[A-Z_]{1,60}$/.test(error?.code ?? "") ? error.code : "send_failed";
      return answer(502, { error: code });
    }
  },
};
