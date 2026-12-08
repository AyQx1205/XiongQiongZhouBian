// k6 抢购场景（可选；本机没装 k6 时用 backend/loadtest/flash_sale.py）
//
//   k6 run -e DATA_FILE=backend/loadtest/data.json backend/loadtest/k6_flash_sale.js
//
// 数据文件由 backend/loadtest/prepare.py 生成，包含 base_url / sku_id / tokens。
// 每个 VU 取一个独立 token，保证「每人一单」不会先被限购拦住。
import http from "k6/http";
import { check } from "k6";

const data = JSON.parse(open(__ENV.DATA_FILE || "backend/loadtest/data.json"));

export const options = {
  scenarios: {
    flash_sale: {
      executor: "per-vu-iterations",
      vus: data.tokens.length,
      iterations: 1,
      maxDuration: "60s",
    },
  },
  thresholds: {
    // 压测关注的是正确性，延迟阈值只做兜底：本地环境 p95 应在 150ms 内
    http_req_duration: ["p(95)<300"],
  },
};

export default function () {
  const token = data.tokens[(__VU - 1) % data.tokens.length];
  const response = http.post(
    `${data.base_url}/api/v1/orders`,
    JSON.stringify({ items: [{ sku_id: data.sku_id, qty: 1 }] }),
    {
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        "Idempotency-Key": `k6-${__VU}-${__ITER}-${Date.now()}`,
      },
      tags: { name: "create_order" },
    },
  );

  check(response, {
    "created or rejected": (r) => r.status === 201 || r.status === 409,
  });
}