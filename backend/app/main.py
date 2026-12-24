from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import api_router
from app.core.config import get_settings
from app.core.queue import close_arq_pool
from app.core.redis import close_redis, get_redis
from app.core.tracing import configure_tracing

# 在创建应用前完成，保证第一个请求就带上 trace
configure_tracing()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动时预热 Redis 连接池；退出时关闭，避免连接泄漏
    get_redis()
    yield
    await close_arq_pool()
    await close_redis()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="AI PPT Generator API", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition", "X-PPTX-Render-Check"],
    )
    app.include_router(api_router)
    return app


app = create_app()
