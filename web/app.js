// Shared API helper.
//
// CloudFront reaches the Lambda function URL with SigV4 (Origin Access
// Control), and Lambda refuses unsigned payloads. CloudFront does not hash
// the body for us, so any request with a body must carry the SHA-256 of that
// body in x-amz-content-sha256 or Lambda answers InvalidSignatureException.
async function api(path, body) {
  const options = { method: body === undefined ? "GET" : "POST", headers: {} };

  if (body !== undefined) {
    const raw = JSON.stringify(body);
    const digest = await crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(raw),
    );
    options.headers["content-type"] = "application/json";
    options.headers["x-amz-content-sha256"] = [...new Uint8Array(digest)]
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    options.body = raw;
  }

  const response = await fetch("/api" + path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "Something went wrong");
  return data;
}

// Entries added from this device, as { listId: [{ entryId, token }] }.
//
// The token is the secret half. The server hands it over once, when the name
// is added, and it is the only thing that can show that name back to this
// browser or remove it later — the server never publishes the roster to
// participants, so this store is how you see your own entries at all.
const mine = {
  KEY: "cricket.mine",
  all() {
    try {
      return JSON.parse(localStorage.getItem(this.KEY)) || {};
    } catch {
      return {};
    }
  },
  save(map) {
    // List IDs sort chronologically; keep a few recent ones so this can't grow
    // without bound on a phone that never clears its storage.
    const trimmed = Object.fromEntries(
      Object.entries(map)
        .sort(([a], [b]) => b.localeCompare(a))
        .slice(0, 5),
    );
    localStorage.setItem(this.KEY, JSON.stringify(trimmed));
  },
  forList(listId) {
    return this.all()[listId] || [];
  },
  tokenFor(listId, entryId) {
    return this.forList(listId).find((e) => e.entryId === entryId)?.token;
  },
  add(listId, entryId, token) {
    const map = this.all();
    (map[listId] ||= []).push({ entryId, token });
    this.save(map);
  },
  remove(listId, entryId) {
    const map = this.all();
    map[listId] = this.forList(listId).filter((e) => e.entryId !== entryId);
    this.save(map);
  },
};

function showError(node, message) {
  node.textContent = message;
  node.hidden = !message;
}
