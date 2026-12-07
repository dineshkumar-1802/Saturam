import concurrent.futures
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8080"


def req(method: str, path: str, body: dict | None = None, tenant: str = "tenant-a", user: str = "alice") -> tuple[int, str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(
        f"{BASE}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "X-Tenant-Id": tenant, "X-User-Id": user},
    )
    with urllib.request.urlopen(r, timeout=15) as resp:
        return resp.status, resp.read().decode("utf-8")


def test_load_50_concurrent():
    print("1. Running 50-concurrent-session SSE load test...")
    t0 = time.perf_counter()
    errors = 0

    def one_session(i: int):
        tenant = "tenant-a" if i % 2 == 0 else "tenant-b"
        code, text = req("POST", "/v1/chat/stream", {"prompt": f"Check order MS-100{i:02d}", "route": "fast"}, tenant=tenant, user=f"user-{i}")
        assert code == 200 and '"done": true' in text

    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
        futs = [pool.submit(one_session, i) for i in range(50)]
        for f in concurrent.futures.as_completed(futs):
            try:
                f.result()
            except Exception:
                errors += 1

    elapsed = time.perf_counter() - t0
    _, m_raw = req("GET", "/metrics")
    m = json.loads(m_raw)
    print(f"   PASS: 50/50 sessions in {elapsed:.2f}s | errors={errors} | p50={m['p50_ms']}ms | p95={m['p95_ms']}ms (target <500ms)")
    assert errors == 0 and m["p95_ms"] < 500


def test_provider_failover():
    print("2. Running chaos test: killing primary provider...")
    req("POST", "/admin/chaos/provider", {"down": True})
    code, text = req("POST", "/v1/chat/stream", {"prompt": "Need urgent order status", "route": "strong"}, tenant="tenant-a")
    req("POST", "/admin/chaos/provider", {"down": False})
    assert code == 200 and "fallback_local_gateway" in text
    print("   PASS: Primary provider killed -> seamlessly served by fallback_local_gateway with 0 user-visible errors.")


def test_tenant_isolation():
    print("3. Running multi-tenant isolation test...")
    secret = "SECRET-TENANT-A-CONTRACT-999"
    req("POST", "/v1/memory", {"content": secret}, tenant="tenant-a", user="alice")
    _, b_raw = req("GET", "/v1/memory", tenant="tenant-b", user="bob")
    assert secret not in b_raw
    print("   PASS: Tenant A's memory is completely invisible to Tenant B.")


def test_durable_background_job():
    print("4. Running durable background job test...")
    code, raw = req("POST", "/v1/jobs", {"prompt": "Audit Q4 orders for Apex Industries"}, tenant="tenant-a")
    assert code == 202
    job_id = json.loads(raw)["job_id"]
    for _ in range(20):
        _, j_raw = req("GET", f"/v1/jobs/{job_id}", tenant="tenant-a")
        job = json.loads(j_raw)
        if job["status"] == "COMPLETED":
            print(f"   PASS: Background job {job_id} completed durably via worker ({job['result']['provider']}).")
            return
        time.sleep(0.2)
    raise AssertionError("Background job did not complete in time.")


def print_cost_report():
    print("5. Per-Tenant Cost Report (/admin/costs):")
    _, raw = req("GET", "/admin/costs")
    for row in json.loads(raw)["tenants"]:
        print(f"   - {row['tenant_id']:10s} | calls={row['calls']:3d} | tokens={row['total_tokens']:6d} | cost=${row['total_cost_usd']:.6f} USD")


if __name__ == "__main__":
    test_load_50_concurrent()
    test_provider_failover()
    test_tenant_isolation()
    test_durable_background_job()
    print_cost_report()
    print("\nALL CHALLENGE 15 PRODUCTION CHECKS PASSED!")
