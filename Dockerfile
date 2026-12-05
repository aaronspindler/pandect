FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv
FROM --platform=$BUILDPLATFORM python:3.14.9-slim-trixie@sha256:35caba83af2fe6da9a5d922f9b0156f21d1246a48278c58a08bd253303ba42e8 AS age
ARG TARGETARCH
RUN --mount=type=bind,source=scripts/install-age.py,target=/tmp/install-age.py \
    python /tmp/install-age.py /tmp/age --architecture "$TARGETARCH"
FROM python:3.14.9-slim-trixie@sha256:35caba83af2fe6da9a5d922f9b0156f21d1246a48278c58a08bd253303ba42e8 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PANDECT_REQUIRE_PARSER_SANDBOX=true \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/pandect-venv \
    UV_LINK_MODE=copy \
    PATH="/opt/pandect-venv/bin:$PATH"

COPY --from=age /tmp/age/age /tmp/age/age-keygen /usr/local/bin/
COPY --from=age /tmp/age/LICENSE /usr/local/share/doc/age/LICENSE
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

COPY manage.py ./
COPY config/ config/
COPY accounts/ accounts/
COPY cases/ cases/
COPY core/ core/
COPY people/ people/
COPY vehicle/ vehicle/
COPY text/ text/
COPY image/ image/
COPY audio/ audio/
COPY document/ document/
COPY geo/ geo/
COPY phone/ phone/
COPY socialmedia/ socialmedia/
COPY video/ video/
COPY marketing/ marketing/
COPY request_activity/ request_activity/
COPY ui/ ui/
COPY scripts/docker-entrypoint-worker.sh scripts/docker-entrypoint-worker.sh
# Normalize copied source permissions before running the image as pandect.
RUN chmod -R u=rwX,go=rX /app \
    && groupadd --system pandect && useradd --system --create-home --gid pandect pandect \
    && mkdir -p /app/data && chown pandect:pandect /app/data
# A synthetic build-only setting is sufficient; collectstatic never needs a DB.
RUN DJANGO_SECRET_KEY=static-collection-build-only python manage.py collectstatic --noinput \
    && chown -R pandect:pandect /app/staticfiles
ARG APP_VERSION=dev
ARG APP_COMMIT_SHA=unknown
ENV APP_VERSION=${APP_VERSION} \
    APP_COMMIT_SHA=${APP_COMMIT_SHA}
LABEL org.opencontainers.image.version=${APP_VERSION} \
    org.opencontainers.image.revision=${APP_COMMIT_SHA}
USER pandect
EXPOSE 8000

CMD ["gunicorn", "--config", "config/gunicorn.py", "config.asgi:application"]
