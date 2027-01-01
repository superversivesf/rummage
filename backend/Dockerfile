FROM python:3.12-slim

WORKDIR /srv

# Dependencies first so a code change does not rebuild them.
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .

COPY web ./web

ENV RUMMAGE_DATA_DIR=/data \
    RUMMAGE_WEB_DIST_DIR=/srv/web

EXPOSE 8000

# Factory mode: importing app.main must not require a configured environment.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
