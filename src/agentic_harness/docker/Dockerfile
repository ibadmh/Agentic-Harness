# The image every container runs: Python, Node, git, a compiler, uv and Claude Code.
# Credentials are never built in.
FROM node:22-bookworm-slim AS node

FROM python:3.13-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && pip install --no-cache-dir uv \
 && npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force \
 && claude --version
# Python packages for the project go in /deps/venv, which outlives a single container.
ENV PATH=/deps/venv/bin:$PATH \
    VIRTUAL_ENV=/deps/venv \
    UV_CACHE_DIR=/deps/uv-cache \
    UV_LINK_MODE=copy \
    npm_config_cache=/deps/npm-cache \
    PYTHONDONTWRITEBYTECODE=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
WORKDIR /work
