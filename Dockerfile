# Custom n8n image bundling the media toolchain the pipeline needs.
#
# We base on the Debian (glibc) node image rather than the stock alpine
# n8nio/n8n image on purpose: faster-whisper depends on ctranslate2, which
# only ships glibc (manylinux) wheels. On alpine/musl the pip install fails
# or has to compile from source. Debian "just works".
#
# Node 22 LTS: n8n requires Node >=20.19; Node 20 LTS left maintenance in
# Apr 2026, Node 22 LTS is supported through Apr 2027 — the long-lived choice.
FROM node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    # Where Whisper caches its model weights (persisted via a volume).
    # NB: do NOT set N8N_USER_FOLDER to /home/node/.n8n — n8n appends ".n8n",
    # which would create a nested /home/node/.n8n/.n8n. The default already
    # resolves to /home/node/.n8n, matching the volume mount.
    HF_HOME=/data/models \
    PYTHONUNBUFFERED=1

# --- System packages -------------------------------------------------------
#  ffmpeg            : audio extract, time-stretch, mixing, subtitle burn-in
#  python3 / pip     : runtime for the helper scripts
#  fonts-dejavu      : Vietnamese diacritics (Latin). DejaVu Sans covers them
#                      fully — we only ever BURN Vietnamese subs, never Chinese,
#                      so no CJK/Noto fonts are needed (saves ~300-400 MB).
#  tini              : proper PID 1 / signal handling
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        python3 python3-pip python3-venv \
        fonts-dejavu \
        fontconfig ca-certificates curl tini \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -f

# --- Python media tools ----------------------------------------------------
RUN pip3 install --no-cache-dir --break-system-packages \
        yt-dlp \
        faster-whisper \
        edge-tts

# --- optional GPU support (build with: --build-arg GPU=1) ------------------
# Adds the CUDA cuBLAS/cuDNN runtime libs ctranslate2 needs for GPU Whisper.
# CPU image (default GPU=0) stays slim. On a GPU host also pass `gpus: all`
# (see docker-compose.gpu.yml) and set WHISPER_DEVICE=cuda.
ARG GPU=0
RUN if [ "$GPU" = "1" ]; then \
        pip3 install --no-cache-dir --break-system-packages \
            nvidia-cublas-cu12 nvidia-cudnn-cu12 ; \
    fi
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.11/dist-packages/nvidia/cudnn/lib:/usr/local/lib/python3.11/dist-packages/nvidia/cublas/lib:${LD_LIBRARY_PATH}

# --- n8n -------------------------------------------------------------------
RUN npm install -g n8n@latest \
    && npm cache clean --force

# --- deno: JS runtime for yt-dlp ------------------------------------------
# yt-dlp (2026) needs a JS runtime to solve YouTube nsig / PO tokens; without
# it formats go missing and you hit "Sign in to confirm you're not a bot" far
# more often. Unzip with python3 (already present) to avoid adding apt deps.
RUN curl -fsSL https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip -o /tmp/deno.zip \
    && python3 -c "import zipfile; zipfile.ZipFile('/tmp/deno.zip').extractall('/usr/local/bin')" \
    && chmod +x /usr/local/bin/deno \
    && rm /tmp/deno.zip \
    && /usr/local/bin/deno --version

# --- dashboard UI deps (separate late layer keeps the big npm layer cached) -
RUN pip3 install --no-cache-dir --break-system-packages \
        fastapi "uvicorn[standard]" jinja2 python-multipart

# --- Work dirs + scripts ---------------------------------------------------
# /data/work   : per-job scratch (downloads, renders)  -> volume
# /data/models : whisper weights cache                 -> volume
# /data/scripts: the helper scripts (bind-mounted in compose for live edits)
# Pre-create the n8n data dir owned by `node` so the empty named volume mounted
# there inherits node ownership on first init (otherwise it's root-owned and
# n8n -> EACCES). Same for the /data scratch/model dirs.
RUN mkdir -p /data/work /data/models /data/state /data/scripts /data/cookies /home/node/.n8n \
    && chown -R node:node /data /home/node/.n8n

COPY scripts/ /data/scripts/
RUN chmod +x /data/scripts/*.sh /data/scripts/*.py 2>/dev/null || true \
    && chown -R node:node /data/scripts

USER node
EXPOSE 5678
ENTRYPOINT ["tini", "--"]
CMD ["n8n"]
