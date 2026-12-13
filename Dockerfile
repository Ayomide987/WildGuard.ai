FROM python:3.12-slim
WORKDIR /app
COPY . /app
ENV PORT=8000 DATABASE_PATH=/data/wildguard.db
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["python3", "backend/server.py"]
