# Default nightshift sandbox image.
#
# Built once on each machine the first time you start a shift there. To customise
# it for a project, commit your own Dockerfile at .nightshift/Dockerfile (it needs
# python3, git, bash and the agent CLI you use), or pass --image.
FROM node:22-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git python3 python3-pip python3-venv build-essential pkg-config \
      curl wget jq ripgrep unzip zip less procps sudo ca-certificates openssh-client \
 && rm -rf /var/lib/apt/lists/*

# Coding agents. Only the one you pick with --agent is used.
RUN npm install -g @anthropic-ai/claude-code @openai/codex @google/gemini-cli \
 && npm cache clean --force

ENV PIP_BREAK_SYSTEM_PACKAGES=1 \
    PYTHONUNBUFFERED=1
WORKDIR /workspace
