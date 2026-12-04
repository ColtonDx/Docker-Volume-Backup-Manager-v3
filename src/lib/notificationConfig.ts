/* ---------------------------------------------------------------
 * Notification channel config helpers for the Notifications page.
 *
 * Email channels use the backend's canonical keys: from_address,
 * to_addresses (list), smtp_username, smtp_password, use_tls. Older
 * channels may hold from_email / to_emails (saved by earlier UI versions)
 * or from_addr / to_addr / smtp_user; the backend still reads those, and
 * editing such a channel here moves the values to the canonical keys.
 * --------------------------------------------------------------- */

export type ChannelConfig = Record<string, unknown>;

/** Sentinel the API returns in place of a stored secret ("unchanged" when sent back). */
export const SECRET_SENTINEL = "********";

export const WEBHOOK_METHODS = ["POST", "PUT", "PATCH", "GET"] as const;

const EMAIL_ALIASES: Record<string, string[]> = {
  from_address: ["from_email", "from_addr"],
  to_addresses: ["to_emails", "to_addr"],
  smtp_username: ["smtp_user"],
};

const isSet = (v: unknown) => v !== undefined && v !== null && v !== "" && !(Array.isArray(v) && v.length === 0);

/** Split a comma/semicolon separated recipient string (or list) into addresses. */
export function parseAddressList(value: unknown): string[] {
  const items = Array.isArray(value) ? value : [value];
  return items
    .filter((v): v is string => typeof v === "string")
    .flatMap((v) => v.split(/[,;]/))
    .map((v) => v.trim())
    .filter(Boolean);
}

/** Config as the edit form shows it: canonical keys, recipients and headers as text. */
export function configForEdit(type: string, config: ChannelConfig): ChannelConfig {
  const out: ChannelConfig = { ...config };
  if (type === "email") {
    for (const [key, legacy] of Object.entries(EMAIL_ALIASES)) {
      if (!isSet(out[key])) {
        const found = legacy.find((k) => isSet(out[k]));
        if (found) out[key] = out[found];
      }
      for (const k of legacy) delete out[k];
    }
    if (Array.isArray(out.to_addresses)) out.to_addresses = parseAddressList(out.to_addresses).join(", ");
  }
  if (type === "webhook" && out.headers !== undefined && typeof out.headers !== "string") {
    out.headers = JSON.stringify(out.headers);
  }
  return out;
}

/** Config as the API should receive it. Throws an Error with a user-facing message if invalid. */
export function configForSave(type: string, config: ChannelConfig): ChannelConfig {
  const out = configForEdit(type, config);
  if (type === "email") {
    out.to_addresses = parseAddressList(out.to_addresses);
  }
  if (type === "webhook") {
    const method = typeof out.method === "string" && out.method ? out.method.toUpperCase() : "POST";
    if (!(WEBHOOK_METHODS as readonly string[]).includes(method)) {
      throw new Error(`Unsupported webhook method ${method}`);
    }
    out.method = method;
    const headers = typeof out.headers === "string" ? out.headers.trim() : "";
    if (headers === "" || headers === SECRET_SENTINEL) {
      out.headers = headers;
    } else {
      let parsed: unknown;
      try {
        parsed = JSON.parse(headers);
      } catch {
        throw new Error("Headers must be a JSON object, e.g. {\"Authorization\": \"Bearer ...\"}");
      }
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        throw new Error("Headers must be a JSON object, e.g. {\"Authorization\": \"Bearer ...\"}");
      }
      out.headers = parsed;
    }
  }
  return out;
}
