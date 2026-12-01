# The API image. Python only — there is no OMR engine in it any more.
#
# An Audiveris stage lived here behind `--build-arg WITH_AUDIVERIS=1`. It was
# removed with the engine: measured against the fixtures it found fewer
# measures than the vision model already found, and it wanted a 2 GB host to do
# it. See DECISIONS.md, 2026-08-25.

# ---- The compiled kernel, built here and shipped as a wheel -----------------
#
# `native/` is a Rust extension that fills the pitch-mismatch matrix the note
# chain pairs attacks by — on a five-minute take, 1.8 million Python calls an
# analysis. It is built in a stage of its own so the toolchain (about a
# gigabyte) never reaches the image that serves. Same base as the stage below,
# so the wheel is built against the glibc it will run on.
#
# The toolchain is copied out of the official image at an exact version rather
# than fetched with `curl | sh`, so a rebuild cannot pick up a different
# compiler. `gcc` is the linker rustc calls.
FROM python:3.12-slim AS native
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/
COPY --from=rust:1.97.0-slim /usr/local/rustup /usr/local/rustup
COPY --from=rust:1.97.0-slim /usr/local/cargo /usr/local/cargo
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY native /native
RUN uv build --wheel --out-dir /wheels /native

FROM python:3.12-slim

# **`MALLOC_ARENA_MAX=2` is a memory setting, and this service ran out of
# memory.** glibc gives each thread that allocates its own heap arena, up to
# eight per core the host reports — not the tenth of a core the instance is
# allowed — and freed memory stays in the arena it was freed in. Every request
# runs on one of Starlette's forty threads, so each burst of requests left a
# little more resident behind it: measured on Render, idle memory stepped from
# 183 to 317 MB over a day, and to 460 MB on an instance that had been up for
# four, against a 512 MB limit. Measured locally with five musicians opening
# the app at once, two arenas took the peak from 304 to 234 MB with no change
# in latency.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MALLOC_ARENA_MAX=2 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local

COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /uvx /usr/local/bin/

# **ffmpeg, which decodes an M4A.** `audio_intake` admits the MP4 container
# because that is what an iPhone's Voice Memos saves and the app's file picker
# offers it, but `soundfile` cannot read AAC, so `librosa.load` falls through
# to `audioread`, which shells out to ffmpeg. Without it every picked M4A
# passed intake and then failed with `internal_error` (NoBackendError). WAV,
# FLAC, OGG and MP3 decode through soundfile and never reach it.
# `test_worker_image.py` holds this and the Modal image to the intake list.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-install-project --no-dev || uv sync --no-install-project --no-dev

# The kernel, from the stage above. `--no-deps` because its one dependency,
# numpy, is already here at the version `uv.lock` names.
#
# **And then imported, so a broken wheel fails the build.** `pitch_evidence`
# falls back to Python when the import fails, which is right on a machine that
# never built it and wrong here: an image that silently lost the kernel would
# pass every health check and just take seconds longer on every long take.
COPY --from=native /wheels /tmp/wheels
RUN uv pip install --system --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && python -c "import intempo_native"

COPY app ./app

# The tuning config, and it is not optional.
#
# `audio_config.CONFIG_PATH` is `parents[2]` of `app/services/audio_config.py`,
# which in this image is `/app` — so the loader looks for `/app/config.toml`
# and this line is the only thing that puts one there. Without it the API boots
# cleanly, passes its health check, signs people in and reads photographed
# pages, and then **fails every single analysis** with `internal_error`: the
# config is read lazily, inside the pipeline, and a missing one raises rather
# than falling back to built-in defaults. Calibration goes with it.
#
# It was missing. The Modal image had a test asserting this exact placement and
# the image that has been in production all along had nothing.
COPY config.toml ./config.toml

# **librosa's compiled code, built into the image — the two minutes a take
# used to wait.** librosa compiles its inner loops with numba the first time a
# process needs them, and caches the result on disk. On this service that disk
# was the container's, so every deploy and every wake from sleep started with
# nothing: measured on 2026-09-23, a twelve-second take spent 123 s decoding
# and 38 s listening, against a quarter of a second for the same take in a
# process that had done one before.
#
# So the warm-up runs one here, while the image is built, and the cache it
# writes ships in the image. `generic` because numba keys the cache on the CPU
# that compiled it, and the builder is not the machine that serves: without it
# every entry misses and the first take compiles anyway, silently.
# `app/workers/warmup.py` has the measurements; `test_warmup.py` holds both.
ENV NUMBA_CACHE_DIR=/opt/numba-cache \
    NUMBA_CPU_NAME=generic
RUN python -m app.workers.warmup


EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
