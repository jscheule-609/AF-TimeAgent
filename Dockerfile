FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir \
    asyncpg httpx pydantic pydantic-settings \
    numpy python-dotenv python-dateutil \
    fastapi uvicorn

# Install AF-SECAPI from GitHub.
# The token comes from a build secret and reaches git through a credential
# helper, so it is on no command line and in no image layer.
RUN --mount=type=secret,id=github_pat \
    if [ -s /run/secrets/github_pat ]; then \
      GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper \
      GIT_CONFIG_VALUE_0='!f() { echo username=x-access-token; echo "password=$(cat /run/secrets/github_pat)"; }; f' \
      pip install --no-cache-dir git+https://github.com/jscheule-609/AF-SECAPI.git; \
    fi

COPY config/ config/
COPY models/ models/
COPY db/ db/
COPY parsers/ parsers/
COPY scoring/ scoring/
COPY state_machines/ state_machines/
COPY pipeline/ pipeline/
COPY output/ output/
COPY scripts/ scripts/
COPY api/ api/

EXPOSE 8004

CMD ["uvicorn", "api.server:app", "--host", "0.0.0.0", "--port", "8004"]
