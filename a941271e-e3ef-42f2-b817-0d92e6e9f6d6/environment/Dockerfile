# Prepares the repository the agent reads. The fetch stage downloads the pinned
# commit as a checksummed tarball, removes leak sources (CI, docs, examples,
# design notes, every *.md, testdata and test files), strips comments without
# collapsing blank lines (line numbers stay those of upstream), deletes the
# sanitiser in the same layer, and re-initialises history with one commit
# "base" so no pack file can hand the original text back.
# ---- fetch: download the pinned source and sanitise it ----
FROM python:3.12-bookworm@sha256:5560e9ab8709f459489e5b8aa696eda8a07ef821e14bb122be62d91234bfa98b AS fetch
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
COPY sanitize.py /opt/hg/sanitize.py
RUN source_sha256="ee57750665a4697d848981dec91c96da59083ecd153731550bd7bd0b1465d46f" \
 && curl -fsSL --retry 3 -o /tmp/source.tgz https://codeload.github.com/agentgateway/agentgateway/tar.gz/5e2e8da4731f0d8ab72406a29cc56fe9340a39f7 \
 && echo "${source_sha256}  /tmp/source.tgz" | sha256sum -c - \
 && mkdir -p /snapshot/agentgateway__agentgateway \
 && tar -xzf /tmp/source.tgz --strip-components=1 -C /snapshot/agentgateway__agentgateway \
 && rm -f /tmp/source.tgz \
 && cd /snapshot/agentgateway__agentgateway \
 && rm -rf .github examples design architecture img \
 && find . -type d -name testdata -prune -exec rm -rf {} + \
 && find . -type f \( -name '*.md' -o -name '*_test.rs' -o -name '*_tests.rs' -o -name '*_test.go' -o -name '*.test.ts' -o -name '*.test.tsx' -o -name '*.spec.ts' \) -delete \
 && python3 -c 'import runpy,sys; s=runpy.run_path(sys.argv.pop(1)); s["main"].__globals__["_collapse_blank_runs"]=lambda text:text; raise SystemExit(s["main"]())' /opt/hg/sanitize.py /snapshot/agentgateway__agentgateway --languages rust --strip-tests --no-reset-git \
 && rm -rf .git .github \
 && find . \( -name AGENTS.md -o -name AGENT.md -o -name CLAUDE.md -o -name GEMINI.md -o -name .claude -o -name .cursor -o -name .gemini -o -name __pycache__ \) -prune -exec rm -rf {} + \
 && git init -q -b base . \
 && git -c user.email=harbor@local -c user.name=harbor add -A \
 && git -c user.email=harbor@local -c user.name=harbor commit -q -m base \
 && chmod -R a+rX,go-w /snapshot \
 && (cd /opt/hg && rm -f sanitize.py) && rmdir /opt/hg

# ---- runtime: what the agent actually gets (no Rust toolchain) ----
FROM python:3.12-bookworm@sha256:5560e9ab8709f459489e5b8aa696eda8a07ef821e14bb122be62d91234bfa98b AS runtime
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10001 agent \
 && useradd -u 10001 -g 10001 -m -s /bin/bash agent \
 && mkdir -p /logs/agent /logs/artifacts /logs/verifier \
 && chown -R 10001:10001 /logs \
 && git config --system --add safe.directory '*' \
 && git config --system core.checkStat minimal \
 && git config --system core.trustctime false
COPY --from=fetch --chown=10001:10001 /snapshot/ /workspace/
USER 10001:10001
WORKDIR /workspace/agentgateway__agentgateway
CMD ["sleep", "infinity"]
