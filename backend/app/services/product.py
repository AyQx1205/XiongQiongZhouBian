"""商品域业务逻辑。

三条硬规则：

1. **下架商品不可下单**。`ensure_on_sale()` 是唯一下架判定入口，T07 的
   `reserve()` 必须调用它——否则「下架」只是个展示属性。
2. **业务异常用 `AppError` 子类**，不在 service 里抛 HTTPException。
   service 是领域层，不该知道 HTTP 状态码的语义（虽然映射关系相同）。
3. **缓存是可选依赖**。`cache=None` 时退化为直查 DB，测试与降级场景都用
   得上——缓存只是加速，不参与正确性。
"""

import uuid
from functools import partial

from app.core.exceptions import BadRequestError, NotFoundError
from app.core.metrics import observe_cache
from app.database import register_after_commit
from app.models.product import Product, ProductStatus, Sku
from app.repositories.product import ProductRepository
from app.schemas.product import ProductCreate, ProductDetail, ProductUpdate, SkuCreate
from app.services.cache import CacheState, ProductCache


class ProductService:
    def __init__(
        self, repo: ProductRepository, cache: ProductCache | None = None
    ) -> None:
        self.repo = repo
        self.cache = cache

    async def create(self, data: ProductCreate) -> Product:
        product = await self.repo.create(data)
        await self._reload(product)
        # 这个 ID 可能刚被「空值缓存」记住过（有人先查了不存在的它），
        # 不删的话最多 60 秒内查不到新建的商品。
        self._invalidate_after_commit(product.id)
        return product

    async def get(self, product_id: uuid.UUID) -> Product:
        product = await self.repo.get_by_id(product_id)
        if product is None:
            raise NotFoundError("Product not found")
        return product

    async def get_detail(self, product_id: uuid.UUID) -> ProductDetail:
        """带缓存三件套的详情读取（§6.2）。

        每个 return 之前都要记一次 `cache_lookups_total`，**一次业务查询
        记一次**。急着在 `cache.get()` 里记会让这个计数变成「Redis 调用
        次数」：下面的双重检查和 `wait_for_rebuild` 的轮询都会额外读缓存，
        命中率会被系统性低估（分母虚大）。
        """
        if self.cache is None:
            return await self._load_detail_or_raise(product_id)

        state, value = await self.cache.get(product_id)
        if state is CacheState.HIT:
            observe_cache("hit")
            return value
        if state is CacheState.NULL:
            observe_cache("null")
            raise NotFoundError("Product not found")

        # 未命中：抢重建权。抢不到就等别人回填，而不是一起砸 DB。
        if not await self.cache.acquire_lock(product_id):
            state, value = await self.cache.wait_for_rebuild(product_id)
            if state is CacheState.HIT:
                # 等到了别人回填的值 —— 对这次查询而言就是命中
                observe_cache("hit")
                return value
            if state is CacheState.NULL:
                observe_cache("null")
                raise NotFoundError("Product not found")
            # 等满 200ms 还没人回填，说明重建方挂了 —— 回源兜底
            observe_cache("miss")
            return await self._load_detail_or_raise(product_id)

        try:
            # 双重检查：抢锁期间可能已经有人写好了
            state, value = await self.cache.get(product_id)
            if state is CacheState.HIT:
                observe_cache("hit")
                return value
            if state is CacheState.NULL:
                observe_cache("null")
                raise NotFoundError("Product not found")
            observe_cache("miss")
            return await self._load_detail_or_raise(product_id)
        finally:
            await self.cache.release_lock(product_id)

    async def _load_detail_or_raise(self, product_id: uuid.UUID) -> ProductDetail:
        product = await self.repo.get_by_id(product_id)
        if product is None:
            # 穿透防护：把「不存在」也缓存住，否则每次查不存在的 ID 都打 DB
            if self.cache is not None:
                await self.cache.set_null(product_id)
            raise NotFoundError("Product not found")

        detail = ProductDetail.model_validate(product)
        if self.cache is not None:
            await self.cache.set_detail(product_id, detail)
        return detail

    async def list(
        self,
        *,
        page: int,
        size: int,
        category: str | None = None,
        status: ProductStatus | None = None,
    ) -> tuple[list[Product], int]:
        return await self.repo.list_page(
            page=page, size=size, category=category, status=status
        )

    async def update(self, product_id: uuid.UUID, data: ProductUpdate) -> Product:
        product = await self.get(product_id)
        product = await self.repo.update(product, data)
        await self._reload(product)
        # 删缓存必须在 COMMIT 之后：flush 到 commit 之间，并发读看不到新值，
        # 会把旧值重新写回缓存，之后 commit 完成，脏值一直活到 TTL 到期。
        self._invalidate_after_commit(product.id)
        return product

    async def add_sku(self, product_id: uuid.UUID, data: SkuCreate) -> Sku:
        product = await self.get(product_id)
        sku = await self.repo.add_sku(product, data)
        self._invalidate_after_commit(product_id)
        return sku

    def _invalidate_after_commit(self, product_id: uuid.UUID) -> None:
        """登记「提交后删缓存」，与库存投影共用同一套机制（`database.py`）。

        读多写少的商品详情不值得为了一致性上分布式锁：把删除动作挪到
        commit 之后，窗口就只剩「commit 成功 → 回调执行」的几毫秒，期间
        读到旧值的请求最多让缓存再活一个 TTL，而不是必然脏一个 TTL。
        """
        if self.cache is None:
            return
        register_after_commit(
            self.repo.session, partial(self.cache.invalidate, product_id)
        )

    async def _reload(self, product: Product) -> None:
        """把 `INSERT/UPDATE` 后处于过期状态的属性读回来。

        两件事必须分开做：

        1. `refresh(product)` 刷新**列属性**。`created_at` 是 `server_default`，
           `flush()` 只知道「值由数据库生成」，属性被标记为 expired；不刷新的话，
           后面在 Pydantic 序列化时访问它会在异步上下文之外触发 SELECT，
           直接抛 `MissingGreenlet`。
        2. `refresh(product, ["skus"])` 加载**关系**。`lazy="selectin"` 只在
           查询时自动生效，`flush()` 出来的实例不会自动带上它。
        """
        await self.repo.session.refresh(product)
        await self.repo.session.refresh(product, attribute_names=["skus"])

    @staticmethod
    def ensure_on_sale(product: Product) -> None:
        """下单前的守卫（T07 调用）。

        用 `AppError` 而不是直接 404：区分「商品不存在」和「商品已下架」
        对排查很重要——前者是脏数据，后者是运营动作。
        """
        if product.status is not ProductStatus.ON_SALE:
            raise BadRequestError(
                f"Product {product.id} is not on sale",
                code="PRODUCT_NOT_ON_SALE",
            )
