# syntax=docker/dockerfile:1.7
# The image of the Atlas jobs: `python -m episteme.cli.atlas sync|rebuild-silver|ingestions|release`.
FROM docker.io/library/python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS requirements
WORKDIR /build
RUN pip install --no-cache-dir uv==0.13.4
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --extra atlas --no-emit-project -o requirements.txt

FROM docker.io/library/python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src HOME=/tmp TZ=Europe/Warsaw
WORKDIR /app
COPY --from=requirements /build/requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --prefer-binary -r requirements.txt && \
    useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
COPY src/ ./src/
USER 10001
CMD ["python", "-m", "episteme.cli.atlas", "sync"]
