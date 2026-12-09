"""Safe loopback launcher for upstream we-mp-rss.

Avoids two security pitfalls in upstream we-mp-rss v1.5.3 main.py on Windows:
1. Upstream main.py prints the full process environment (potentially leaking secrets).
2. Upstream main.py hardcodes host='0.0.0.0' and embedded Redis defaults to 0.0.0.0.

This wrapper never prints os.environ, always binds HTTP to HOST (default 127.0.0.1),
and keeps embedded Redis disabled unless WERSS_REDIS_ENABLED=True (and bound to 127.0.0.1).
"""

import asyncio
import os
import sys
import threading

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


def _is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> None:
    app_dir = os.getcwd()
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)

    from core.config import cfg
    from core.print import print_info, print_success, print_warning

    if _is_truthy(os.getenv("WERSS_REDIS_ENABLED", "False")):
        from tools.redis_server import run_redis_server

        # 内置 Redis 强制仅绑定回环，忽略任何外部 REDIS_SERVER_HOST 覆盖，避免暴露到局域网
        redis_host = "127.0.0.1"
        redis_port = int(os.getenv("REDIS_SERVER_PORT", str(cfg.get("redis.server.port", 6379))))
        redis_mem = int(cfg.get("redis.server.max_memory_mb", 128))
        redis_pwd = cfg.get("redis.server.password", None) or None
        run_redis_server(
            host=redis_host,
            port=redis_port,
            max_memory_mb=redis_mem,
            password=redis_pwd,
            config_path=None,
            blocking=False,
        )

    import uvicorn
    from driver.auth import start_auth_service

    if str(getattr(cfg.args, "init", "")).lower() == "true":
        import init_sys as init

        init.init()

    start_auth_service()

    if str(getattr(cfg.args, "job", "")).lower() == "true" and cfg.get("server.enable_job", False):
        from jobs import start_job

        threading.Thread(target=start_job, daemon=False).start()
        print_success("已开启定时任务")
    else:
        print_warning("未开启定时任务")

    if cfg.get("gather.content_auto_check", False):
        from jobs import start_fix_article

        start_fix_article()
        print_success("已开启自动修正文章任务")

    host = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("PORT", str(cfg.get("port", 8001))))
    workers = int(cfg.get("server.threads", 1))
    print_info(f"Safe WeRSS launcher listening on http://{host}:{port}")

    if sys.platform == "win32":
        config = uvicorn.Config("web:app", host=host, port=port, reload=False, workers=workers)
        server = uvicorn.Server(config)
        asyncio.run(server.serve())
    else:
        uvicorn.run("web:app", host=host, port=port, reload=False, workers=workers)


if __name__ == "__main__":
    main()
