FROM python:3.12-slim

# Python service (stdlib only) + bun for the web-scout runner (OpenCode SDK).
# Bun is copied in pinned, the same convention as the cloudflared image:
# updates arrive as reviewable Dependabot PRs, never as silent tag moves.
COPY --from=oven/bun:1.4.5 /usr/local/bin/bun /usr/local/bin/bun

WORKDIR /app
COPY app.py /app/app.py

# Runner sources; .dockerignore keeps node_modules/ and .state/ out of the
# build context so only the lockfile is installed, reproducibly.
COPY runner/ /app/runner/
RUN cd /app/runner && bun install --frozen-lockfile

RUN useradd -m -u 1000 researcher \
    && mkdir -p /app/runner/.state/xdg \
    && chown -R researcher:researcher /app
USER researcher

EXPOSE 8080
CMD ["python", "-u", "/app/app.py"]
