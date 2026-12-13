FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 app

WORKDIR /app
COPY requirements.txt .
RUN python -m venv /venv && /venv/bin/pip install --no-cache-dir -r requirements.txt
# The PDF watermark (pikepdf, about 20 MB; loaded only while it is used).
# Leave it out with: docker build --build-arg PDF_WATERMARK=false .
ARG PDF_WATERMARK=true
COPY requirements-pdf.txt .
RUN if [ "$PDF_WATERMARK" = "true" ]; then /venv/bin/pip install --no-cache-dir -r requirements-pdf.txt; fi

COPY deploy/entrypoint.sh /entrypoint.sh
COPY telebatch telebatch
COPY plugins plugins
# 1777: some platforms (Heroku) run the image as a random user
RUN chmod 755 /entrypoint.sh && mkdir /data && chown app /data && chmod 1777 /data

# MALLOC_ARENA_MAX: glibc otherwise keeps a memory arena per thread, which
# makes a small container look much fuller than it is.
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_ARENA_MAX=2 DATA_DIR=/data PORT=8080
# deno, the JavaScript runtime yt-dlp needs for YouTube, wants a writable cache,
# also when the platform runs the image as a random user.
ENV DENO_DIR=/tmp/deno

USER app
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python -c "import os,urllib.request as u; u.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health', timeout=4)"
ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
CMD ["python", "-m", "telebatch"]
