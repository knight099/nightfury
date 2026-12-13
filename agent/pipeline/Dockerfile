# nwframe: the per-frame loop in Rust (see frame_source.py). Without it the
# pipeline runs the Python loop.
FROM python:3.11-slim AS nwframe
RUN apt-get update && apt-get install -y curl build-essential && rm -rf /var/lib/apt/lists/* \
    && curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
ENV PATH=/root/.cargo/bin:$PATH
RUN pip install --no-cache-dir maturin
COPY nwframe /src/nwframe
RUN cd /src/nwframe && maturin build --release -o /wheels

FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    ffmpeg \
    libgl1-mesa-glx \
    libglib2.0-0 \
    mesa-va-drivers \
    && if [ "$(dpkg --print-architecture)" = amd64 ]; then apt-get install -y intel-media-va-driver; fi \
    && rm -rf /var/lib/apt/lists/*
# Hardware decode (hw_decode.py): pass the GPU in with `--device /dev/dri`
# (Intel/AMD, VAAPI) or `--device /dev/video10` (Raspberry Pi 4).

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=nwframe /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

COPY . .

CMD ["python", "main.py"]
