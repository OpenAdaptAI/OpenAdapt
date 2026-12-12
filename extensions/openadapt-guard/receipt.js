/**
 * Local WebCrypto Ed25519 receipt signing & offline verification.
 * The private key is generated locally as non-extractable and kept as a
 * CryptoKey in the extension origin's IndexedDB, which content scripts cannot
 * read. chrome.storage.local holds only the public JWK (zero egress).
 */

export const RECEIPT_SCHEMA = "openadapt.guard.receipt.v1";
const STORAGE_KEYPAIR_KEY = "openadaptGuardEd25519Keypair";
const KEY_DB_NAME = "openadaptGuardKeys";
const KEY_STORE_NAME = "keys";
const KEY_RECORD_ID = "receiptSigningKey";

function getSubtle() {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    throw new Error("WebCrypto subtle API is unavailable in this environment.");
  }
  return subtle;
}

function bytesToBase64(bytes) {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

function base64ToBytes(b64) {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

/**
 * Deterministic recursive key-sorted JSON serialization for signing & verification.
 * @param {unknown} value
 * @returns {string}
 */
export function canonicalizePayload(value) {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalizePayload(item)).join(",")}]`;
  }
  const sortedKeys = Object.keys(value).sort();
  const entries = sortedKeys
    .filter((key) => value[key] !== undefined)
    .map((key) => `${JSON.stringify(key)}:${canonicalizePayload(value[key])}`);
  return `{${entries.join(",")}}`;
}

/**
 * Generate a fresh local Ed25519 keypair. The private key is non-extractable;
 * the public key, as WebCrypto always allows, can be exported.
 */
export async function generateSigningKeyPair() {
  const subtle = getSubtle();
  return subtle.generateKey({ name: "Ed25519" }, false, ["sign", "verify"]);
}

function requestResult(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function openKeyDb(idb) {
  const request = idb.open(KEY_DB_NAME, 1);
  request.onupgradeneeded = () => {
    request.result.createObjectStore(KEY_STORE_NAME);
  };
  return requestResult(request);
}

async function withKeyStore(idb, mode, operation) {
  const db = await openKeyDb(idb);
  try {
    const tx = db.transaction(KEY_STORE_NAME, mode);
    const done = new Promise((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error || new Error("Key store transaction aborted."));
    });
    const [result] = await Promise.all([
      requestResult(operation(tx.objectStore(KEY_STORE_NAME))),
      done,
    ]);
    return result;
  } finally {
    db.close();
  }
}

/**
 * Load the Ed25519 signing key from the extension's IndexedDB, or create one.
 * A private JWK an earlier version left in storage is imported as
 * non-extractable, stored in IndexedDB, then removed from storage; the public
 * JWK stays, so receipts it signed still verify. With no IndexedDB this throws
 * rather than keep a readable private key.
 * @param {{ get: (key: string) => Promise<Record<string, unknown>>, set: (items: Record<string, unknown>) => Promise<void> }} storage
 * @param {{ indexedDB?: IDBFactory }} [options]
 */
export async function getOrCreateKeyPair(storage, options = {}) {
  const subtle = getSubtle();
  const idb = options.indexedDB ?? globalThis.indexedDB;
  if (!idb) {
    throw new Error("IndexedDB is unavailable; the receipt signing key cannot be stored safely.");
  }
  const stored = await storage.get(STORAGE_KEYPAIR_KEY);
  const record = stored?.[STORAGE_KEYPAIR_KEY];
  const createdAt = record?.createdAt || new Date().toISOString();

  let keyRecord = await withKeyStore(idb, "readonly", (store) => store.get(KEY_RECORD_ID));
  if (!keyRecord) {
    let privateKey;
    let publicJwk;
    if (record?.privateJwk && record?.publicJwk) {
      privateKey = await subtle.importKey(
        "jwk",
        record.privateJwk,
        { name: "Ed25519" },
        false,
        ["sign"]
      );
      publicJwk = record.publicJwk;
    } else {
      const keyPair = await generateSigningKeyPair();
      privateKey = keyPair.privateKey;
      publicJwk = await subtle.exportKey("jwk", keyPair.publicKey);
    }
    const created = { privateKey, publicJwk, createdAt };
    try {
      await withKeyStore(idb, "readwrite", (store) => store.add(created, KEY_RECORD_ID));
      keyRecord = created;
    } catch (err) {
      // Another popup stored its key first: that key is the one in use.
      keyRecord = await withKeyStore(idb, "readonly", (store) => store.get(KEY_RECORD_ID));
      if (!keyRecord) throw err;
    }
  }

  // Storage keeps only the public half. This also finishes a migration that
  // stored the key but stopped before the private JWK was removed.
  if (
    !record ||
    "privateJwk" in record ||
    JSON.stringify(record.publicJwk) !== JSON.stringify(keyRecord.publicJwk)
  ) {
    await storage.set({
      [STORAGE_KEYPAIR_KEY]: { publicJwk: keyRecord.publicJwk, createdAt: keyRecord.createdAt },
    });
  }

  const publicKey = await subtle.importKey(
    "jwk",
    keyRecord.publicJwk,
    { name: "Ed25519" },
    true,
    ["verify"]
  );
  return { privateKey: keyRecord.privateKey, publicKey, publicKeyJwk: keyRecord.publicJwk };
}

/**
 * Sign a receipt payload locally with Ed25519.
 * @param {Record<string, unknown>} payload
 * @param {{ privateKey: CryptoKey, publicKey?: CryptoKey, publicKeyJwk?: JsonWebKey }} keyMaterial
 */
export async function signReceipt(payload, keyMaterial) {
  const subtle = getSubtle();
  const publicKeyJwk =
    keyMaterial.publicKeyJwk || (await subtle.exportKey("jwk", keyMaterial.publicKey));
  const canonical = canonicalizePayload(payload);
  const data = new TextEncoder().encode(canonical);
  const sigBuffer = await subtle.sign({ name: "Ed25519" }, keyMaterial.privateKey, data);

  return {
    schema: RECEIPT_SCHEMA,
    algorithm: "Ed25519",
    signedAt: new Date().toISOString(),
    publicKeyJwk,
    payload,
    signatureB64: bytesToBase64(new Uint8Array(sigBuffer)),
  };
}

/**
 * Verify an offline-verifiable Ed25519 receipt JSON object.
 * @param {Record<string, unknown>} receipt
 * @returns {Promise<{ valid: boolean, reason?: string }>}
 */
export async function verifyReceipt(receipt) {
  try {
    if (!receipt || typeof receipt !== "object") {
      return { valid: false, reason: "Receipt must be an object." };
    }
    if (receipt.schema !== RECEIPT_SCHEMA) {
      return { valid: false, reason: `Unsupported receipt schema: ${receipt.schema}` };
    }
    if (receipt.algorithm !== "Ed25519") {
      return { valid: false, reason: `Unsupported algorithm: ${receipt.algorithm}` };
    }
    if (!receipt.publicKeyJwk || typeof receipt.signatureB64 !== "string" || !receipt.payload) {
      return { valid: false, reason: "Receipt is missing publicKeyJwk, payload, or signatureB64." };
    }
    const subtle = getSubtle();
    const publicKey = await subtle.importKey(
      "jwk",
      receipt.publicKeyJwk,
      { name: "Ed25519" },
      false,
      ["verify"]
    );
    const canonical = canonicalizePayload(receipt.payload);
    const data = new TextEncoder().encode(canonical);
    const sigBytes = base64ToBytes(receipt.signatureB64);
    const valid = await subtle.verify({ name: "Ed25519" }, publicKey, sigBytes, data);
    return valid ? { valid: true } : { valid: false, reason: "Ed25519 signature mismatch." };
  } catch (err) {
    return { valid: false, reason: err instanceof Error ? err.message : String(err) };
  }
}
