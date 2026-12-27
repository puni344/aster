import http from "k6/http";
import { check, sleep } from "k6";

export const options = {
  scenarios: {
    steady_api_load: {
      executor: "constant-vus",
      vus: 12,
      duration: "15s",
    },
    spike_readiness: {
      executor: "ramping-vus",
      startVUs: 2,
      stages: [
        { duration: "5s", target: 24 },
        { duration: "10s", target: 24 },
        { duration: "5s", target: 0 },
      ],
      startTime: "16s",
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<500"],
  },
};

const BASE = __ENV.ASTER_BASE_URL || "http://127.0.0.1:18080";

export default function () {
  const dash = http.get(`${BASE}/api/dashboard`, {
    tags: { endpoint: "dashboard" },
  });
  check(dash, {
    "dashboard 200": (r) => r.status === 200,
    "has replica header": (r) => Boolean(r.headers["X-Aster-Replica"]),
    "has correlation id": (r) => Boolean(r.headers["X-Request-Id"]),
  });

  const ready = http.get(`${BASE}/api/ready`, {
    tags: { endpoint: "ready" },
  });
  check(ready, { "ready 200": (r) => r.status === 200 });

  const health = http.get(`${BASE}/api/health`, {
    tags: { endpoint: "health" },
  });
  check(health, { "health 200": (r) => r.status === 200 });

  sleep(0.05);
}
