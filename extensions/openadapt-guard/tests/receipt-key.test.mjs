import assert from "node:assert/strict";
import test from "node:test";

import { getOrCreateKeyPair, signReceipt, verifyReceipt } from "../receipt.js";
import { createFakeIndexedDB } from "./fake-indexeddb.mjs";

const STORAGE_KEY = "openadaptGuardEd25519Keypair";
const PAYLOAD = {
  pagePath: "https://ehr.example.local/intake",
  submittedAt: "2026-12-12T10:00:00.000Z",
  verifiedAt: "2026-12-12T10:00:01.000Z",
  verdict: "MATCH",
};

// chrome.storage.local as content scripts see it: set replaces each key's value.
function mockStorage(initial = {}) {
  const backing = new Map(Object.entries(structuredClone(initial)));
  return {
    backing,
    async get(key) {
      return backing.has(key) ? { [key]: structuredClone(backing.get(key)) } : {};
    },
    async set(items) {
      for (const [k, v] of Object.entries(items)) backing.set(k, structuredClone(v));
    },
  };
}

function storedKey(indexedDB) {
  const db = indexedDB.databases.get("openadaptGuardKeys");
  return db?.stores.get("keys")?.get("receiptSigningKey");
}

test("a fresh signing key is non-extractable and its private half never reaches storage", async () => {
  const storage = mockStorage();
  const indexedDB = createFakeIndexedDB();
  const keys = await getOrCreateKeyPair(storage, { indexedDB });

  assert.equal(keys.privateKey.extractable, false);
  await assert.rejects(crypto.subtle.exportKey("jwk", keys.privateKey));
  await assert.rejects(crypto.subtle.exportKey("pkcs8", keys.privateKey));

  const record = storage.backing.get(STORAGE_KEY);
  assert.deepEqual(Object.keys(record).sort(), ["createdAt", "publicJwk"]);
  assert.equal(record.publicJwk.d, undefined);
  assert.deepEqual(record.publicJwk, keys.publicKeyJwk);
  assert.doesNotMatch(JSON.stringify([...storage.backing.values()]), /"d":/);

  const inDb = storedKey(indexedDB);
  assert.equal(inDb.privateKey.constructor.name, "CryptoKey");
  assert.equal(inDb.privateKey.extractable, false);
});

test("receipts signed with the non-extractable key verify, and tampering fails", async () => {
  const keys = await getOrCreateKeyPair(mockStorage(), { indexedDB: createFakeIndexedDB() });
  const receipt = await signReceipt(PAYLOAD, keys);
  assert.deepEqual(receipt.publicKeyJwk, keys.publicKeyJwk);
  assert.deepEqual(await verifyReceipt(receipt), { valid: true });

  const tampered = structuredClone(receipt);
  tampered.payload.verdict = "MISMATCH";
  assert.equal((await verifyReceipt(tampered)).valid, false);
});

test("the key persists across a reload of the extension", async () => {
  const storage = mockStorage();
  const indexedDB = createFakeIndexedDB();
  const first = await getOrCreateKeyPair(storage, { indexedDB });
  const before = await signReceipt(PAYLOAD, first);

  const second = await getOrCreateKeyPair(storage, { indexedDB });
  assert.deepEqual(second.publicKeyJwk, first.publicKeyJwk);
  const after = await signReceipt(PAYLOAD, second);
  assert.equal((await verifyReceipt(after)).valid, true);
  // A receipt from before the reload verifies under the key in use after it.
  assert.equal(
    (await verifyReceipt({ ...before, publicKeyJwk: second.publicKeyJwk })).valid,
    true
  );
});

test("a legacy private JWK is moved into IndexedDB as non-extractable and deleted", async () => {
  const legacy = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const privateJwk = await crypto.subtle.exportKey("jwk", legacy.privateKey);
  const publicJwk = await crypto.subtle.exportKey("jwk", legacy.publicKey);
  const createdAt = "2026-11-22T18:00:00.000Z";
  const storage = mockStorage({ [STORAGE_KEY]: { privateJwk, publicJwk, createdAt } });
  const oldReceipt = await signReceipt(PAYLOAD, {
    privateKey: legacy.privateKey,
    publicKeyJwk: publicJwk,
  });

  const indexedDB = createFakeIndexedDB();
  const keys = await getOrCreateKeyPair(storage, { indexedDB });

  assert.deepEqual(storage.backing.get(STORAGE_KEY), { publicJwk, createdAt });
  assert.equal(keys.privateKey.extractable, false);
  assert.deepEqual(keys.publicKeyJwk, publicJwk);
  assert.equal(storedKey(indexedDB).privateKey.extractable, false);

  // The old receipt still verifies, and new ones use the same identity.
  assert.equal((await verifyReceipt(oldReceipt)).valid, true);
  const newReceipt = await signReceipt(PAYLOAD, keys);
  assert.deepEqual(newReceipt.publicKeyJwk, publicJwk);
  assert.equal((await verifyReceipt(newReceipt)).valid, true);

  // A later load keeps the migrated key and never writes a private JWK back.
  const again = await getOrCreateKeyPair(storage, { indexedDB });
  assert.deepEqual(again.publicKeyJwk, publicJwk);
  assert.deepEqual(storage.backing.get(STORAGE_KEY), { publicJwk, createdAt });
});

test("a migration that stopped before deleting the private JWK is finished", async () => {
  const storage = mockStorage();
  const indexedDB = createFakeIndexedDB();
  const keys = await getOrCreateKeyPair(storage, { indexedDB });
  // Storage still holds a private JWK, as if the earlier delete never ran.
  const stale = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign"]);
  const record = storage.backing.get(STORAGE_KEY);
  record.privateJwk = await crypto.subtle.exportKey("jwk", stale.privateKey);

  const again = await getOrCreateKeyPair(storage, { indexedDB });
  assert.deepEqual(again.publicKeyJwk, keys.publicKeyJwk);
  assert.equal("privateJwk" in storage.backing.get(STORAGE_KEY), false);
});

test("two loads at once settle on one key", async () => {
  const storage = mockStorage();
  const indexedDB = createFakeIndexedDB();
  const [a, b] = await Promise.all([
    getOrCreateKeyPair(storage, { indexedDB }),
    getOrCreateKeyPair(storage, { indexedDB }),
  ]);
  assert.deepEqual(a.publicKeyJwk, b.publicKeyJwk);
  assert.deepEqual(storage.backing.get(STORAGE_KEY).publicJwk, a.publicKeyJwk);
});

test("without IndexedDB no key is created and nothing is stored", async () => {
  const storage = mockStorage();
  await assert.rejects(getOrCreateKeyPair(storage, { indexedDB: null }), /IndexedDB/);
  assert.equal(storage.backing.size, 0);
});
