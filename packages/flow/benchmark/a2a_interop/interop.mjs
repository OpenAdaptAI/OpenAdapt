// A second A2A implementation talks to `openadapt-agent serve --a2a`.
//
// The client is the official A2A JavaScript SDK (@a2a-js/sdk). The card
// signature is checked with jose (JWS) and canonicalize (RFC 8785), neither of
// which OpenAdapt or the Python a2a-sdk uses. Usage:
//
//   node interop.mjs URL PINNED_CARD_KEY.json HANDOFF.json
//
// PINNED_CARD_KEY.json is {"kid": ..., "jwk": {...}}: the key the client chose
// to trust for this server's card. HANDOFF.json is a handoff document signed by
// another party whose key the server trusts. Prints one JSON result object.

import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import canonicalize from "canonicalize";
import { base64url, flattenedVerify, importJWK } from "jose";
import { Role, TaskState } from "@a2a-js/sdk";
import { ClientFactory, ClientFactoryOptions } from "@a2a-js/sdk/client";

const [url, pinnedPath, handoffPath] = process.argv.slice(2);
const pinned = JSON.parse(readFileSync(pinnedPath, "utf8"));
const handoff = JSON.parse(readFileSync(handoffPath, "utf8"));
const results = {};

// -- the card signature (A2A 1.0 section 8.4) ---------------------------------------

function cleanEmpty(value) {
  if (Array.isArray(value)) {
    const items = value.map(cleanEmpty).filter((v) => v !== undefined);
    return items.length ? items : undefined;
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value)
      .map(([k, v]) => [k, cleanEmpty(v)])
      .filter(([, v]) => v !== undefined);
    return entries.length ? Object.fromEntries(entries) : undefined;
  }
  return value === "" || value === null ? undefined : value;
}

async function verifyCard(card, key) {
  const { signatures, ...rest } = card;
  const payload = base64url.encode(canonicalize(cleanEmpty(rest)));
  for (const s of signatures ?? []) {
    const header = JSON.parse(new TextDecoder().decode(base64url.decode(s.protected)));
    if (header.alg !== "EdDSA" || header.kid !== pinned.kid) continue;
    try {
      await flattenedVerify({ protected: s.protected, payload, signature: s.signature }, key, {
        algorithms: ["EdDSA"],
      });
      return header.kid;
    } catch {
      // try the next signature
    }
  }
  return null;
}

const card = await (await fetch(`${url}/.well-known/agent-card.json`)).json();
const key = await importJWK(pinned.jwk, "EdDSA");
const tampered = structuredClone(card);
tampered.supportedInterfaces[0].url = "http://evil.example/a2a/jsonrpc";
const other = await importJWK(
  { kty: "OKP", crv: "Ed25519", x: base64url.encode(new Uint8Array(32).fill(7)) },
  "EdDSA",
);
results.card = {
  signed_by_pinned_key: (await verifyCard(card, key)) === pinned.kid,
  tampered_refused: (await verifyCard(tampered, key)) === null,
  other_key_refused: (await verifyCard(card, other)) === null,
};

// -- runs and handoffs over both bindings -------------------------------------------

function message(data) {
  return {
    messageId: randomUUID(),
    contextId: "",
    taskId: "",
    role: Role.ROLE_USER,
    parts: [{ content: { $case: "data", value: data }, metadata: undefined, filename: "", mediaType: "application/json" }],
    metadata: undefined,
    extensions: [],
    referenceTaskIds: [],
  };
}

function artifactData(task, name) {
  const artifact = (task.artifacts ?? []).find((a) => a.name === name);
  const part = artifact?.parts.find((p) => p.content?.$case === "data");
  return part?.content.value;
}

function tamper(doc) {
  const copy = structuredClone(doc);
  const sig = copy.receipt.signatures[0].sig;
  copy.receipt.signatures[0].sig = (sig[0] === "A" ? "B" : "A") + sig.slice(1);
  return copy;
}

for (const transport of ["JSONRPC", "HTTP+JSON"]) {
  const factory = new ClientFactory(
    ClientFactoryOptions.createFrom(ClientFactoryOptions.default, { preferredTransports: [transport] }),
  );
  const client = await factory.createFromUrl(url);
  const send = (data) => client.sendMessage({ tenant: "", message: message(data), configuration: undefined, metadata: undefined });

  const run = await send({
    skill: "add_triage_note",
    inputs: { note: "Made-up triage note for an interop test.", sandbox_case: "normal" },
    request_id: `interop-${transport.replace(/[^A-Za-z0-9]/g, "")}-${randomUUID()}`,
  });
  const runResult = artifactData(run, "run_result");
  const good = await send({ skill: "verify_handoff", handoff });
  const bad = await send({ skill: "verify_handoff", handoff: tamper(handoff) });
  const goodVerdict = artifactData(good, "verdict");
  const badVerdict = artifactData(bad, "verdict");
  results[transport] = {
    run_completed: run.status?.state === TaskState.TASK_STATE_COMPLETED,
    run_state: run.status?.state ?? null,
    run_artifacts: (run.artifacts ?? []).map((a) => a.name),
    run_status_text: run.status?.message?.parts?.map((p) => p.content?.value).join(" ") ?? null,
    run_outcome: runResult?.outcome ?? null,
    handoff_integrity: goodVerdict?.integrity ?? null,
    handoff_signer_roles: goodVerdict?.signer_roles ?? null,
    handoff_outcome: goodVerdict?.outcome ?? null,
    tampered_integrity: badVerdict?.integrity ?? null,
    tampered_reason: badVerdict?.reason ?? null,
  };
}

console.log(JSON.stringify(results, null, 2));
