.PHONY: setup env db-init dev migrate migrate-down revision \
        test test-unit test-integration lint fmt check \
        worker beat consumer task-close-expired task-relay \
        codes-import demo chaos loadtest-prepare loadtest-flash loadtest-read \
        grant-admin mq up down logs ps clean

# 优先用项目内虚拟环境的解释器：直接 `python` 在 Windows 上容易命中
# 系统 Python（依赖没装），报错信息还很难懂。
PY_WIN := ../.venv/Scripts/python.exe
PY_NIX := ../.venv/bin/python
PY := $(if $(wildcard backend/$(PY_WIN)),$(PY_WIN),$(PY_NIX))

# 需要访问 Docker 命名管道的脚本用系统 Python：部分 IDE 自带的 Python
# 运行在受限容器里，子进程打不开 npipe（见 docs/runbook.md §9）。
PY_SYS ?= python

# 演示 / 压测的默认目标
BASE_URL ?= http://127.0.0.1:8000
LOAD_BASE ?= http://127.0.0.1:8010
STOCK ?= 100
USERS ?= 200
CONCURRENCY ?= 200
DURATION ?= 10
SCENARIO ?= rabbit-down

# ─── 本机开发（默认路径）─────────────────────────────────

setup: env
	python -m venv .venv
	.venv/Scripts/python.exe -m pip install -q --upgrade pip
	.venv/Scripts/python.exe -m pip install -q -r backend/requirements.txt
	@echo "venv 就绪。下一步：编辑 backend/.env 填写 MySQL 密码，然后 make db-init"

env:
	@test -f backend/.env || cp backend/.env.example backend/.env

# 建 ecommerce / ecommerce_test 两个库（alembic 只建表不建库）
db-init:
	cd backend && $(PY) -m scripts.init_db

dev:
	cd backend && $(PY) -m uvicorn app.main:app --reload --port 8000

# ─── Migrations ──────────────────────────────────────────

migrate:
	cd backend && $(PY) -m alembic upgrade head

migrate-down:
	cd backend && $(PY) -m alembic downgrade -1

revision:
	cd backend && $(PY) -m alembic revision --autogenerate -m "$(m)"

# ─── Tests ───────────────────────────────────────────────

test:
	cd backend && $(PY) -m pytest -q

test-unit:
	cd backend && $(PY) -m pytest tests/unit -v

test-integration:
	cd backend && $(PY) -m pytest tests/integration -v

lint:
	cd backend && $(PY) -m ruff check .

fmt:
	cd backend && $(PY) -m ruff format .

# 与 CI 完全一致的本地门禁：格式、静态检查、迁移漂移、全部测试
check:
	cd backend && $(PY) -m ruff check .
	cd backend && $(PY) -m ruff format --check .
	cd backend && $(PY) -m alembic check
	cd backend && $(PY) -m pytest -q

# ─── Celery（T12 定时任务：超时关单 / 支付超时）──────────────
# 本机要开两个终端：一个 worker（干活）、一个 beat（每 10s 派活）。
# 只开 beat 不开 worker，任务会堆在 broker 里不动。
#
# Windows 上不接受默认的 prefork pool（billiard 会报
# "not enough values to unpack"），统一用 solo。定时扫描本来就不吃并发，
# 单进程串行反而让日志更好读。
worker:
	cd backend && $(PY) -m celery -A app.tasks.celery_app worker \
		--loglevel=info --pool=solo

beat:
	cd backend && $(PY) -m celery -A app.tasks.celery_app beat --loglevel=info

# 手工触发一轮（不依赖 beat），排查时用
task-close-expired:
	cd backend && $(PY) -c "import asyncio; \
from app.tasks.close_expired import close_expired; \
print(asyncio.run(close_expired()))"

# 手工跑一次 outbox relay：不启动 celery 也能把 PENDING 事件投出去
task-relay:
	cd backend && $(PY) -c "import asyncio; \
from app.tasks.relay import relay_outbox; \
print(asyncio.run(relay_outbox()))"

# 事件消费者（常驻进程，前台运行；Ctrl+C 结束）
consumer:
	cd backend && $(PY) -m app.consumers.order_paid

# 导入虚拟道具码池：make codes-import SKU=<uuid> FILE=codes.txt [NAME=名称]
codes-import:
	cd backend && $(PY) -m scripts.import_codes --sku $(SKU) --file $(FILE) \
		$(if $(NAME),--name "$(NAME)")

# 授予管理员：make grant-admin EMAIL=admin@example.com（REVOKE=1 撤销）
grant-admin:
	cd backend && $(PY) -m scripts.grant_admin --email $(EMAIL) \
		$(if $(REVOKE),--revoke)

# ─── 演示 / 压测 / 演练（M6）─────────────────────────────

# 五分钟业务演示（需要服务已在 BASE_URL 运行）
demo:
	cd backend && $(PY) -m scripts.demo --base-url $(BASE_URL)

# 故障演练：make chaos SCENARIO=rabbit-down|redis-down|restore
chaos:
	cd backend && $(PY_SYS) -m scripts.chaos --scenario $(SCENARIO) \
		--base-url $(LOAD_BASE)

# 压测三步：造数据 → 抢购 → 读多混合（都用独立库，别指向开发库）
loadtest-prepare:
	cd backend && $(PY) -m loadtest.prepare --base-url $(LOAD_BASE) \
		--stock $(STOCK) --users $(USERS) --out loadtest/data.json

loadtest-flash:
	cd backend && $(PY) -m loadtest.flash_sale --requests $(USERS) \
		--concurrency $(CONCURRENCY) --config loadtest/data.json \
		--report loadtest/flash_sale.json

loadtest-read:
	cd backend && $(PY) -m loadtest.mixed_read --duration $(DURATION) \
		--concurrency $(CONCURRENCY) --config loadtest/data.json \
		--report loadtest/mixed_read.json

# ─── Docker（可选：端口转发正常时再用）────────────────────

# 只起 RabbitMQ 一个容器。本机跑 MySQL/Redis 时，这是唯一需要容器的中间件。
# 管理 UI：http://127.0.0.1:15672 （账号见根 .env 的 RABBITMQ_USER/PASSWORD）
mq:
	docker compose up -d --wait rabbitmq

up:
	docker compose up -d --wait

down:
	docker compose down

logs:
	docker compose logs -f

ps:
	docker compose ps

clean:
	docker compose down -v
