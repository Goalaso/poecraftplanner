/** Proxy for the precomputed mod-availability dataset.
 *
 *  The payload is ~2MB of JSON that gzips to ~93KB and is immutable for a
 *  given RePoE version, so this route compresses it ONCE per server
 *  process and serves those bytes thereafter, keyed by the backend's
 *  ETag. A revisit never gets here at all (the browser has it cached);
 *  the first visit of a session gets a 304 or the cached buffer.
 *
 *  Two traps worth keeping in mind if you touch this:
 *
 *  - Node's fetch TRANSPARENTLY DECOMPRESSES a gzip response, so asking
 *    the backend for gzip and forwarding its Content-Encoding header
 *    produces a header that lies about the body: 2MB on the wire that no
 *    client can decode. Hence `Accept-Encoding: identity` below, and
 *    hence this route doing its own compression rather than relaying
 *    someone else's.
 *  - Dropping ETag or Cache-Control here would silently undo the whole
 *    optimisation, since those are what let the browser skip the request.
 */
import { gzipSync } from "node:zlib";

const BACKEND_URL = process.env.BACKEND_URL ?? "http://localhost:8000";

/** Compressed payload for one ETag. Module scope, so it survives across
 *  requests and is rebuilt only when the backend's ETag changes (i.e.
 *  when RePoE data was updated). */
// Stored as a plain ArrayBuffer: neither Buffer nor Uint8Array is a
// BodyInit under this project's DOM lib, even though Node accepts both
// at runtime.
let cache: { etag: string; gz: ArrayBuffer } | null = null;

export async function GET(request: Request) {
  const inm = request.headers.get("if-none-match");

  const backendResponse = await fetch(`${BACKEND_URL}/api/mod-pools`, {
    // Identity, not gzip: see the note above about fetch decompressing.
    headers: { "Accept-Encoding": "identity", ...(inm ? { "If-None-Match": inm } : {}) },
    cache: "no-store",
  });

  const etag = backendResponse.headers.get("etag") ?? "";
  const headers = new Headers({
    "Cache-Control": backendResponse.headers.get("cache-control") ?? "public, no-cache",
    Vary: "Accept-Encoding",
  });
  if (etag) headers.set("ETag", etag);

  if (backendResponse.status === 304) {
    return new Response(null, { status: 304, headers });
  }
  if (!backendResponse.ok) {
    return new Response(null, { status: backendResponse.status, headers });
  }

  const raw = await backendResponse.arrayBuffer();
  headers.set("Content-Type", "application/json");

  if (!request.headers.get("accept-encoding")?.includes("gzip")) {
    return new Response(raw, { status: 200, headers });
  }
  if (!cache || cache.etag !== etag) {
    const gz = gzipSync(new Uint8Array(raw), { level: 9 });
    cache = {
      etag,
      gz: gz.buffer.slice(gz.byteOffset, gz.byteOffset + gz.byteLength) as ArrayBuffer,
    };
  }
  headers.set("Content-Encoding", "gzip");
  return new Response(cache.gz, { status: 200, headers });
}
