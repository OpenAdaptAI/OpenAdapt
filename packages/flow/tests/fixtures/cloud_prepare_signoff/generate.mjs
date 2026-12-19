// Generates Cloud Prepare sign-off vectors from Cloud's own TypeScript.
// Usage: node --experimental-strip-types generate.mjs <cloud src/lib dir> <cloud commit> > vectors.json
// The two seeds below are public test seeds, not deployment keys.
import crypto from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const [libDir, cloudCommit] = process.argv.slice(2);
const load = (name) => import(pathToFileURL(path.resolve(libDir, name)).href);
const card = await load('prepareCard.ts');
const signing = await load('prepareSigning.server.ts');

function signerFromSeed(seedByte) {
  const seed = Buffer.alloc(32, seedByte);
  const pkcs8 = Buffer.concat([Buffer.from('302e020100300506032b657004220420', 'hex'), seed]);
  const pem = crypto.createPrivateKey({ key: pkcs8, format: 'der', type: 'pkcs8' })
    .export({ format: 'pem', type: 'pkcs8' });
  return signing.prepareSignerFromPem(pem);
}
const keyA = signerFromSeed(0x41);
const keyB = signerFromSeed(0x42);

const baseCard = {
  card_id: 'prep_vector_001',
  portal_origin: 'https://portal.example.test',
  staged_bindings: { 0: '$member_id', 2: '$plan_code', 10: '$visit_reason' },
  unresolved_slots: [
    {
      control_idx: 3,
      control_label: 'Coverage tier',
      reason: 'Two tiers match the staged plan.',
      candidate_vars: [],
      allowed_enum_options: ['Primary', 'Secondary'],
      expected_field_type: 'exact',
      input_mode: 'choice',
    },
  ],
  control_labels: { 0: 'Member', 2: 'Plan', 3: 'Coverage tier', 10: 'Reason' },
  control_selectors: {},
  created_at_utc: '2026-12-15T09:00:00Z',
};
const resolution = (extra = {}) => ({
  card_id: baseCard.card_id,
  operator_id: 'reviewer_7',
  slot_bindings: { 3: 'Primary' },
  approve_all: false,
  resolved_at_utc: '2026-12-15T10:00:00.000Z',
  ...extra,
});

async function vector(name, description, params) {
  const payload = await card.buildSignedAuditPayload(params);
  const cloud = await card.verifySignedAuditPayload(payload, {
    trustedPublicKeys: [keyA.public_key_b64, keyB.public_key_b64],
    now: new Date('2026-12-15T11:00:00Z'),
  });
  return { name, description, payload, cloud_status: cloud.status };
}

const vectors = [
  await vector('approve_signed', 'Approval signed by key A; null office, numeric-string keys.', {
    card: baseCard, resolution: resolution(), action: 'approve',
    orgId: 'org_vector_1', resolvedByRole: 'admin', signer: keyA,
  }),
  await vector('approve_signed_non_ascii', 'Approval with non-ASCII, escapes and a named office.', {
    card: { ...baseCard, card_id: 'prep_vector_002', office_name: 'Clinique Montréal', portal_name: 'Portail "Santé" ✓' },
    resolution: resolution({ card_id: 'prep_vector_002' }),
    action: 'approve', note: 'Vérifié\tpar l’équipe   ok 😀',
    orgId: 'org_vector_1', resolvedByRole: 'owner', signer: keyA,
  }),
  await vector('reject_signed', 'Rejection signed by key A.', {
    card: { ...baseCard, card_id: 'prep_vector_003' },
    resolution: resolution({ card_id: 'prep_vector_003', slot_bindings: {} }),
    action: 'reject', rejection_reason: 'Wrong plan staged',
    orgId: 'org_vector_1', resolvedByRole: 'member', signer: keyA,
  }),
  await vector('approve_signed_rotated_key', 'Approval signed by key B (the rotated-in key).', {
    card: { ...baseCard, card_id: 'prep_vector_004' },
    resolution: resolution({ card_id: 'prep_vector_004' }),
    action: 'approve', orgId: 'org_vector_1', resolvedByRole: 'admin', signer: keyB,
  }),
  await vector('approve_digest_only', 'Approval with no signer configured: informational only.', {
    card: { ...baseCard, card_id: 'prep_vector_005' },
    resolution: resolution({ card_id: 'prep_vector_005' }),
    action: 'approve', orgId: 'org_vector_1', resolvedByRole: 'admin', signer: null,
  }),
  await vector('approve_signed_no_org', 'Signed approval that names no org or role.', {
    card: { ...baseCard, card_id: 'prep_vector_006' },
    resolution: resolution({ card_id: 'prep_vector_006' }),
    action: 'approve', signer: keyA,
  }),
  await vector(
    'approve_signed_locale_ordered_keys',
    'Signed approval whose parameter_values keys sort differently under localeCompare and code-point order.',
    {
      card: { ...baseCard, card_id: 'prep_vector_007' },
      resolution: resolution({
        card_id: 'prep_vector_007',
        parameter_values: { a_b: 'one', a1: 'two', Zeta: 'three', alpha: 'four' },
      }),
      action: 'approve', orgId: 'org_vector_1', resolvedByRole: 'admin', signer: keyA,
    },
  ),
];

const canonical_cases = [
  { a: 1, b: [true, false, null], c: { '10': 'x', '2': 'y', '1': 'z' } },
  { text: 'quote " backslash \\ tab \t nl \n ctl \u0001 del \u007f sep   é 😀' },
  { nested: [{ z: 1, y: { b: 2, a: 3 } }, []], empty: {}, big: 9007199254740991, neg: -42 },
  { snake_case_a: 1, snake_case_b: 2, snake: 3, snakes: 4, card_created_at_utc: 5, card_id: 6 },
].map((value) => ({ value, canonical: card.canonicalJson(value) }));

const locale_order_probe = {
  keys: ['a_b', 'a1', 'Zeta', 'alpha'],
  locale_compare: ['a_b', 'a1', 'Zeta', 'alpha'].sort((a, b) => a.localeCompare(b)),
};

process.stdout.write(JSON.stringify({
  schema: 'openadapt.cloud-prepare-signoff-vectors/v1',
  generated_from: { repo: 'openadapt-cloud', commit: cloudCommit, files: ['src/lib/prepareCard.ts', 'src/lib/prepareSigning.server.ts'] },
  domain: card.PREPARE_SIGNOFF_DOMAIN,
  verified_at_utc: '2026-12-15T11:00:00Z',
  keys: {
    a: { key_id: keyA.key_id, public_key_b64: keyA.public_key_b64 },
    b: { key_id: keyB.key_id, public_key_b64: keyB.public_key_b64 },
  },
  vectors, canonical_cases, locale_order_probe,
}, null, 2) + '\n');
