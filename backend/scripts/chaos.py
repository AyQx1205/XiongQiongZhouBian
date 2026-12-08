"""故障演练：停掉依赖、观察降级、恢复并确认自愈。

演练使用**专用容器**，不动开发环境里正在用的 Redis/RabbitMQ：

    docker run -d --name ecommerce-chaos-rabbitmq -p 127.0.0.1:5673:5672 \\
        rabbitmq:4.1-management
    docker run -d --name ecommerce-chaos-redis -p 127.0.0.1:6381:6379 redis:7-alpine

再起一个指向它们的环境：

    REDIS_URL=redis://127.0.0.1:6381/0 \\
    RABBITMQ_URL=amqp://guest:guest@127.0.0.1:5673/ \\
    uvicorn app.main:app --port 8011

然后：

    python -m scripts.chaos --scenario rabbit-down --base-url http://127.0.0.1:8011
    python -m scripts.chaos --scenario redis-down  --base-url http://127.0.0.1:8011
    python -m scripts.chaos --scenario restore

判据：`/health/ready` 始终 200；`/health/degraded` 在依赖停止期间变红，
恢复后变绿；Redis 停掉时商品详情仍能回源 DB。
"""

import argparse
import subprocess
import sys
import time
import urllib.error
import urllib.request

# service -> (container 名, 宿主端口)
TARGETS = {
    "rabbitmq": ("ecommerce-chaos-rabbitmq", 5673),
    "redis": ("ecommerce-chaos-redis", 6381),
}


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=120
    )


def _running(container: str) -> bool:
    result = _docker("inspect", "-f", "{{.State.Running}}", container)
    return result.returncode == 0 and result.stdout.strip() == "true"


def _wait_running(container: str, *, running: bool, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _running(container) is running:
            return True
        time.sleep(1)
    return False


def _wait_degraded(
    base_url: str, service: str, *, ok: bool, timeout: float = 60.0
) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = _get(f"{base_url}/health/degraded")[1].replace(" ", "")
        healthy = f'"{service}":"ok"' in body
        if healthy is ok:
            return True
        time.sleep(2)
    return False


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def _probe(base_url: str) -> None:
    for path, label in (
        ("/health", "liveness"),
        ("/health/ready", "readiness"),
        ("/health/degraded", "degraded"),
    ):
        status, body = _get(f"{base_url}{path}")
        print(f"  {label:10s} -> {status} {body[:200]}")


def _ensure_exists(container: str, port: int, image: str) -> bool:
    if _running(container) or _docker("inspect", container).returncode == 0:
        return True
    result = _docker(
        "run",
        "-d",
        "--name",
        container,
        "-p",
        f"127.0.0.1:{port}:{'5672' if 'rabbit' in container else '6379'}",
        image,
    )
    if result.returncode != 0:
        print(f"创建 {container} 失败：{result.stderr.strip()}", file=sys.stderr)
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="依赖故障演练")
    parser.add_argument(
        "--scenario", required=True, choices=["rabbit-down", "redis-down", "restore"]
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--skip-ensure", action="store_true", help="不自动创建演练容器")
    args = parser.parse_args()

    if args.scenario == "restore":
        for service, (container, _) in TARGETS.items():
            print(f"start {container}: {_docker('start', container).returncode == 0}")
            print(f"  running={_wait_running(container, running=True)}")
        _probe(args.base_url)
        return 0

    service = "rabbitmq" if args.scenario == "rabbit-down" else "redis"
    container, port = TARGETS[service]
    image = (
        "rabbitmq:3.13-management-alpine" if service == "rabbitmq" else "redis:7-alpine"
    )

    if not args.skip_ensure and not _ensure_exists(container, port, image):
        return 2

    print(f"== 1. 停止 {container}")
    _docker("stop", container)
    print(f"   容器已停止：{_wait_running(container, running=False)}")

    print("== 2. 健康检查：readiness 必须仍 200，degraded 必须变红")
    _probe(args.base_url)
    went_red = _wait_degraded(args.base_url, service, ok=False)
    print(f"   degraded 中 {service} 已不可用：{went_red}")

    status, _ = _get(f"{args.base_url}/health/ready")
    print(f"   readiness 仍为 200：{status == 200}")

    if service == "redis":
        status, _ = _get(f"{args.base_url}/api/v1/products")
        print(f"   Redis 挂掉时商品列表仍可用：{status == 200}")

    print(f"== 3. 恢复 {container}")
    _docker("start", container)
    print(f"   容器已恢复：{_wait_running(container, running=True)}")
    recovered = _wait_degraded(args.base_url, service, ok=True)
    print(f"   degraded 恢复：{recovered}")
    _probe(args.base_url)
    return 0 if went_red and recovered else 1


if __name__ == "__main__":
    sys.exit(main())
