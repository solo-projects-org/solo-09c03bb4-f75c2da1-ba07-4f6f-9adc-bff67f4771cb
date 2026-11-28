"""人声标注校对应用（Flask + SQLite）。

模块划分：
- config.py   配置
- db.py       SQLite 连接与建表
- models.py   标注/裁决的领域逻辑（解析、切片、状态、换表保留裁决等）
- routes.py   Flask 路由（页面与表单提交）
"""
from __future__ import annotations

import os

from flask import Flask

from . import db


def create_app(database_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = database_path or os.environ.get(
        "VAD_DB", os.path.join(os.getcwd(), "data", "vad.sqlite3")
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 限制上传 16MB

    db.init_app(app)

    from .routes import bp

    app.register_blueprint(bp)
    return app
