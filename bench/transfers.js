// Load benchmark: random transfers between funded accounts, over HTTP.
//   docker compose --profile bench run --rm k6            (against the compose stack)
//   BENCH_ACCOUNTS=2 docker compose --profile bench run --rm k6   (one hot pair: worst-case locking)
// Env: BASE_URL, ACCOUNTS, VUS (concurrent clients), DURATION.
import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { Counter, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';
const ACCOUNTS = Number(__ENV.ACCOUNTS || 100);
const VUS = Number(__ENV.VUS || 50);
const DURATION = __ENV.DURATION || '60s';

const SYSTEM_ACCOUNT_ID = 1; // seeded funding account, may go negative
const FUNDING_CENTS = 100_000_000; // per account: enough that most transfers succeed
const MAX_AMOUNT_CENTS = 10_000;
const JSON_HEADERS = { 'Content-Type': 'application/json' };

// Only transfers are measured; setup traffic is excluded.
const transferDuration = new Trend('transfer_duration', true);
const transfersCommitted = new Counter('transfers_committed');
const transfersRejected = new Counter('transfers_insufficient_funds');

// 201 and 422 insufficient-funds are both correct answers. Anything else (500, 503,
// 409) counts as a failure, and the threshold below fails the run.
http.setResponseCallback(http.expectedStatuses(201, 422));

export const options = {
  scenarios: {
    transfers: { executor: 'constant-vus', vus: VUS, duration: DURATION },
  },
  summaryTrendStats: ['avg', 'med', 'p(95)', 'p(99)', 'max'],
  thresholds: {
    http_req_failed: ['rate==0'],
    checks: ['rate==1'],
  },
};

function post(path, body, key) {
  return http.post(`${BASE_URL}${path}`, JSON.stringify(body), {
    headers: { ...JSON_HEADERS, 'Idempotency-Key': key },
  });
}

export function setup() {
  // Unique per run, so keys never collide with an earlier run on the same database.
  const run = `${Date.now().toString(36)}`;
  const ids = [];
  for (let i = 0; i < ACCOUNTS; i++) {
    const res = http.post(
      `${BASE_URL}/accounts`,
      JSON.stringify({ name: `bench-${run}-${i}`, currency: 'USD' }),
      { headers: JSON_HEADERS },
    );
    if (res.status !== 201) exec.test.abort(`create account: ${res.status} ${res.body}`);
    const id = res.json('id');
    const fund = post(
      '/transfers',
      { from_account_id: SYSTEM_ACCOUNT_ID, to_account_id: id, amount_cents: FUNDING_CENTS },
      `bench-${run}-fund-${id}`,
    );
    if (fund.status !== 201) exec.test.abort(`fund: ${fund.status} ${fund.body}`);
    ids.push(id);
  }
  return { run, ids };
}

export default function ({ run, ids }) {
  // Two different accounts, uniformly: pick j among the n-1 others by skipping i.
  const i = Math.floor(Math.random() * ids.length);
  let j = Math.floor(Math.random() * (ids.length - 1));
  if (j >= i) j += 1;
  const from = ids[i];
  const to = ids[j];
  const res = post(
    '/transfers',
    { from_account_id: from, to_account_id: to, amount_cents: 1 + Math.floor(Math.random() * MAX_AMOUNT_CENTS) },
    `bench-${run}-${exec.vu.idInTest}-${exec.vu.iterationInScenario}`,
  );
  transferDuration.add(res.timings.duration);
  if (res.status === 201) transfersCommitted.add(1);
  else transfersRejected.add(1);
  check(res, {
    'transfer is 201 or insufficient funds': (r) =>
      r.status === 201 || (r.status === 422 && String(r.json('type')).endsWith('#insufficient-funds')),
  });
}
