"""本地开发入口：python wsgi.py。容器内由 compose 的命令启动同一应用。"""
from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
