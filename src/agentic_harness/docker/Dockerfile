# The image every container runs: Python, Node, git, a compiler, uv, Claude Code and a browser.
# Credentials are never built in.
FROM node:22-bookworm-slim AS node

FROM python:3.13-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
# The browser sits outside any home folder, where every user can read it. Playwright starts Chromium
# with --no-sandbox, and here it has to: Chromium's own sandbox needs user namespaces, which Docker
# denies to a container without capabilities. Trying each flag showed that nothing less will do. The
# container is the wall instead, and it stays as strict as it was. Playwright also keeps Chromium's
# shared memory in /tmp (--disable-dev-shm-usage), so Docker's small /dev/shm is enough.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && pip install --no-cache-dir uv==0.14.0 \
 && npm install -g @anthropic-ai/claude-code@2.1.358 @playwright/test@1.66.1 @playwright/cli@0.1.27 \
 && playwright install --with-deps --only-shell chromium \
 && ln -s /opt/browsers/chromium_headless_shell-*/*/chrome-headless-shell /opt/browsers/chromium \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/* \
 && claude --version && playwright-cli --version && /opt/browsers/chromium --version
# The Playwright CLI was made for another build of Chromium, so it is pointed at the one that the
# tests use. NODE_PATH lets a project that has no Playwright of its own use this one. A project's own
# copy must be the version above (app.VERSION), as each version looks for its own build of Chromium.
# Any other version can set `launchOptions.executablePath` to /opt/browsers/chromium.
ENV PLAYWRIGHT_MCP_BROWSER=chromium \
    PLAYWRIGHT_MCP_EXECUTABLE_PATH=/opt/browsers/chromium \
    NODE_PATH=/usr/local/lib/node_modules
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
