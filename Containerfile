# Base pinned by digest, resolved from registry.opensuse.org/opensuse/tumbleweed:latest on 2026-12-18.
FROM registry.opensuse.org/opensuse/tumbleweed@sha256:6d9ed4797cdbd462e5bcdfba168fe8407dde82d3c42245950fad9fec213c3b2d

ARG OPENQA_SKILL_SHA=21a33a5fedc0c2c425dcbebf5b5717ccde9fab62
ARG AGENT_SKILLS_SHA=3851adcf4df43c5ca22c2806c9d3ecacb4dae5f9
ARG PI_VERSION=1.10.0

RUN zypper --non-interactive install --no-recommends \
        bash bubblewrap ca-certificates coreutils git gh jq nodejs npm procps python3 python3-PyYAML util-linux \
    && npm install --global "@earendil-works/pi-coding-agent@${PI_VERSION}" \
    && npm cache clean --force \
    && zypper clean --all

RUN groupadd --gid 10001 reviewbot \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/reviewbot --shell /bin/bash reviewbot

RUN git clone --quiet https://github.com/os-autoinst/openQA-skill.git /tmp/openqa-skill \
    && git -C /tmp/openqa-skill checkout --quiet --detach "${OPENQA_SKILL_SHA}" \
    && mkdir -p /home/reviewbot/.agents/skills/openqa \
    && cp -a /tmp/openqa-skill/skills/openqa/. /home/reviewbot/.agents/skills/openqa/ \
    && rm -rf /tmp/openqa-skill \
    && git clone --quiet https://github.com/okurz/agent-skills.git /tmp/agent-skills \
    && git -C /tmp/agent-skills checkout --quiet --detach "${AGENT_SKILLS_SHA}" \
    && for skill in perl-dev python-dev testing; do cp -a "/tmp/agent-skills/skills/${skill}" "/home/reviewbot/.agents/skills/${skill}"; done \
    && rm -rf /tmp/agent-skills

WORKDIR /home/reviewbot
RUN mkdir -p bin .cache/review-bot .config/opencode/commands .config/opencode/tools \
        .pi/agent/prompts .config/gh .secrets /var/tmp/review-bot

COPY --chmod=0755 review-bot-batch review-loop-supervise pi-review-bwrap review-sandbox-argv review-bot-entrypoint /home/reviewbot/bin/
COPY commands/review-as-bot.md commands/review-as-bot-batch.md /home/reviewbot/.config/opencode/commands/
COPY commands/review-as-bot.md commands/review-as-bot-batch.md /opt/review-bot/pi-agent/prompts/
COPY tools/verify-review-claims.py /home/reviewbot/.config/opencode/tools/verify-review-claims.py
COPY review-checklist.md review-elevated-risk.md /home/reviewbot/.config/opencode/
COPY contrib/pi/settings.json contrib/pi/models.json /opt/review-bot/pi-agent/
COPY contrib/pi/settings.json contrib/pi/models.json /home/reviewbot/.pi/agent/

RUN chown -R 10001:10001 /home/reviewbot /var/tmp/review-bot

ENV HOME=/home/reviewbot \
    PATH=/home/reviewbot/bin:/usr/local/bin:/usr/bin:/bin \
    TMPDIR=/tmp

USER 10001:10001
ENTRYPOINT ["/home/reviewbot/bin/review-bot-entrypoint", "/home/reviewbot/bin/review-loop-supervise", "0"]
