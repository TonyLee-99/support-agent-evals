# Chat service image: FastAPI + widget. No evaluation harness, no tau2, no API key baked in.
FROM node:22-slim AS widget
WORKDIR /w
COPY web/widget/package.json web/widget/package-lock.json web/widget/tsconfig.json ./
RUN npm ci --silent
COPY web/widget/src ./src
RUN npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY docker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && useradd --uid 10001 --create-home svc
COPY src/support_evals ./src/support_evals
COPY tests/fixtures/retail_small.json ./tests/fixtures/retail_small.json
COPY cache/ci ./cache/ci
COPY web/widget/index.html web/widget/widget.css ./web/widget/
COPY --from=widget /w/dist ./web/widget/dist
RUN mkdir -p /app/data && chown svc /app/data
USER svc
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz').status==200 else 1)"
CMD ["uvicorn", "--factory", "support_evals.service.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
