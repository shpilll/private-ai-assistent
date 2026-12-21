FROM python:3.12-slim
WORKDIR /srv/assistant
COPY pyproject.toml .
COPY app ./app
RUN --mount=type=cache,target=/root/.cache/pip pip install --timeout 90 .
COPY alembic.ini .
COPY migrations ./migrations
COPY tests ./tests
