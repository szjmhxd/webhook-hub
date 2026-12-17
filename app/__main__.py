"""python -m app 启动入口。"""
from __future__ import annotations

import uvicorn

from .config import Settings
from .main import create_app, setup_logging


def main() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_level)
    settings.validate()
    application = create_app(settings)
    # access_log=False：避免 uvicorn 默认访问日志把 /hook/<标题>/<token> 明文写进日志
    uvicorn.run(application, host="0.0.0.0", port=settings.app_port, access_log=False, log_level=settings.log_level.lower())


if __name__ == "__main__":
    main()