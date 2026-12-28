FROM ghcr.io/astral-sh/uv@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM python@sha256:139b4d7d7a59d354cc889099e972f4b3e1652b71ee03209024e74c76660d8ac7 AS python
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 PATH="/app/.venv/bin:$PATH" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1

FROM python AS dependencies
COPY --from=uv /uv /usr/local/bin/
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --extra s3 --extra encoder

FROM node@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS assets
WORKDIR /web
COPY web/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-fund --no-audit --ignore-scripts
COPY web/src/ ./src/
COPY web/public/ ./public/
COPY web/tests/ ./tests/
COPY web/index.html web/tsconfig.json web/*.ts ./
RUN npm run build

FROM nginx@sha256:83cc137be6094da4a311e2882a048eb15d463ff06250f4c05dd611d27468bdce AS web
ARG REVISION=unknown
LABEL org.opencontainers.image.revision=$REVISION
COPY deploy/nginx.conf /etc/nginx/nginx.conf
COPY --from=assets /web/dist/ /var/www/
EXPOSE 8080
USER 101:101
ENTRYPOINT ["nginx"]
CMD ["-g", "daemon off;"]

FROM python AS app
RUN groupadd --system --gid 10001 service && useradd --system --uid 10001 --gid service --no-create-home service \
    && install -d -o service -g service /app/.data
COPY --from=dependencies /app/.venv/ .venv/
COPY alembic.ini pyproject.toml uv.lock ./
COPY migrations/ migrations/
COPY repomind/ repomind/
COPY profiles/ profiles/
USER 10001:10001
RUN python -c "import onnxruntime, psycopg, tokenizers; onnxruntime.disable_telemetry_events(); import repomind.api.app, repomind.worker"
ARG REVISION=unknown
LABEL org.opencontainers.image.revision=$REVISION
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "repomind.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-server-header"]
