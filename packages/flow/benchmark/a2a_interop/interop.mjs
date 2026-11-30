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

// Field presence for canonicalization (section 8.4.1, rule 1), written from the
// spec and the lf.a2a.v1 proto, not from OpenAdapt's code. For each message type:
// `req` lists REQUIRED fields and the default each takes when absent (kept even
// when empty), `msg` names the type of each message-valued field (`[T]` for a
// repeated field, `{T}` for a map), `rep` lists repeated scalar fields, and
// `implicit` lists scalar fields without explicit presence (dropped at their
// default). Everything else present in the served JSON was set, so it stays.
const SCHEMA = {
  AgentCard: {
    req: { name: "", description: "", supportedInterfaces: [], version: "", capabilities: {},
           defaultInputModes: [], defaultOutputModes: [], skills: [] },
    msg: { supportedInterfaces: "[AgentInterface]", provider: "AgentProvider",
           capabilities: "AgentCapabilities", securitySchemes: "{SecurityScheme}",
           securityRequirements: "[SecurityRequirement]", skills: "[AgentSkill]" },
    rep: [],
  },
  AgentInterface: { req: { url: "", protocolBinding: "", protocolVersion: "" }, implicit: ["tenant"] },
  AgentProvider: { req: { url: "", organization: "" } },
  AgentCapabilities: { msg: { extensions: "[AgentExtension]" } },
  AgentExtension: { implicit: ["uri", "description", "required"] },
  AgentSkill: {
    req: { id: "", name: "", description: "", tags: [] },
    rep: ["examples", "inputModes", "outputModes"],
    msg: { securityRequirements: "[SecurityRequirement]" },
  },
  SecurityRequirement: { msg: { schemes: "{StringList}" } },
  StringList: { rep: ["list"] },
  SecurityScheme: {
    msg: { apiKeySecurityScheme: "APIKeySecurityScheme", httpAuthSecurityScheme: "HTTPAuthSecurityScheme",
           oauth2SecurityScheme: "OAuth2SecurityScheme",
           openIdConnectSecurityScheme: "OpenIdConnectSecurityScheme", mtlsSecurityScheme: "MutualTls" },
  },
  APIKeySecurityScheme: { req: { location: "", name: "" }, implicit: ["description"] },
  HTTPAuthSecurityScheme: { req: { scheme: "" }, implicit: ["description", "bearerFormat"] },
  OAuth2SecurityScheme: { req: { flows: {} }, implicit: ["description", "oauth2MetadataUrl"] },
  OpenIdConnectSecurityScheme: { req: { openIdConnectUrl: "" }, implicit: ["description"] },
  MutualTls: { implicit: ["description"] },
};

const isDefault = (v) => v === "" || v === false || v === 0 || v === null;

function present(value, type) {
  const spec = SCHEMA[type];
  if (!spec) return value; // a type with no rules here (e.g. OAuthFlows) is kept as served
  const out = {};
  for (const [k, v] of Object.entries(value ?? {})) {
    const kind = spec.msg?.[k];
    if (kind?.startsWith("[")) {
      const items = v.map((item) => present(item, kind.slice(1, -1)));
      if (items.length || k in (spec.req ?? {})) out[k] = items;
    } else if (kind?.startsWith("{")) {
      const entries = Object.entries(v).map(([mk, mv]) => [mk, present(mv, kind.slice(1, -1))]);
      if (entries.length || k in (spec.req ?? {})) out[k] = Object.fromEntries(entries);
    } else if (kind) {
      out[k] = present(v, kind);
    } else if (spec.rep?.includes(k)) {
      if (v.length || k in (spec.req ?? {})) out[k] = v;
    } else if (spec.implicit?.includes(k)) {
      if (!isDefault(v)) out[k] = v;
    } else {
      out[k] = v;
    }
  }
  for (const [k, d] of Object.entries(spec.req ?? {})) {
    if (!(k in out)) out[k] = typeof d === "object" && !Array.isArray(d) && spec.msg?.[k] ? present({}, spec.msg[k]) : d;
  }
  return out;
}

// The only JOSE header parameters accepted (RFC 7515 section 5.2): no crit,
// no jku, and no name in both the protected and unprotected headers.
function headerOk(header, unprotected) {
  const prot = Object.keys(header);
  const unprot = Object.keys(unprotected ?? {});
  return prot.every((k) => ["alg", "kid", "typ"].includes(k))
    && unprot.every((k) => k === "jwk")
    && !unprot.some((k) => prot.includes(k))
    && (header.typ === undefined || header.typ === "JOSE");
}

async function verifyCard(card, key) {
  const { signatures, ...rest } = card;
  const payload = base64url.encode(canonicalize(present(rest, "AgentCard")));
  for (const s of signatures ?? []) {
    const header = JSON.parse(new TextDecoder().decode(base64url.decode(s.protected)));
    if (!headerOk(header, s.header) || header.alg !== "EdDSA" || header.kid !== pinned.kid) continue;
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
  // The spec's worked example (section 8.4.1), plus the REQUIRED fields it leaves out.
  spec_example_canonical:
    canonicalize(present({ name: "Example Agent", description: "",
      capabilities: { streaming: false, pushNotifications: false, extensions: [] }, skills: [] }, "AgentCard"))
    === '{"capabilities":{"pushNotifications":false,"streaming":false},"defaultInputModes":[],'
      + '"defaultOutputModes":[],"description":"","name":"Example Agent","skills":[],'
      + '"supportedInterfaces":[],"version":""}',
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
