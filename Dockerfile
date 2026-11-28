FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY samples ./samples
COPY wsgi.py ./wsgi.py

# SQLite 数据文件放在挂载卷里
RUN mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 5000
CMD ["python", "-m", "flask", "--app", "wsgi", "run", "--host", "0.0.0.0", "--port", "5000"]
