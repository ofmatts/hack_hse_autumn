FROM python:3.14-slim
RUN apt-get update -qq && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir uv
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY . .
RUN uv sync --locked
EXPOSE 8000
CMD ["python", "-m", "kontur"]
