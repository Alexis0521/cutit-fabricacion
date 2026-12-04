FROM python:3.11.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini .
COPY --chmod=755 scripts/start-api.sh /usr/local/bin/start-api
RUN groupadd --system fabricacion && useradd --system --gid fabricacion fabricacion
ENV PYTHONDONTWRITEBYTECODE=1
USER fabricacion
CMD ["/usr/local/bin/start-api"]
