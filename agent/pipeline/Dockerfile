# nwframe: the per-frame loop in Rust (see frame_source.py). Without it the
# pipeline runs the Python loop. nwpipe: the whole pipeline as one binary
# (run it with `bin/nwpipe` instead of `python main.py`).
FROM python:3.11-slim AS nwframe
RUN apt-get update && apt-get install -y curl build-essential && rm -rf /var/lib/apt/lists/* \
    && curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
ENV PATH=/root/.cargo/bin:$PATH
RUN pip install --no-cache-dir maturin
COPY nwframe /src/nwframe
RUN cd /src/nwframe && maturin build --release -o /wheels
# nwagent: task agents (the same runtime the backend compiles with).
COPY nwagent /src/nwagent
RUN cd /src/nwagent && maturin build --release -o /wheels
COPY nwpipe /src/nwpipe
RUN cd /src/nwpipe && cargo build --release && mkdir -p /out && cp target/release/nwpipe /out/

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
# nwpipe loads the onnxruntime library the wheel installed (bin/lib/).
COPY --from=nwframe /out/nwpipe /app/bin/nwpipe
RUN mkdir -p /app/bin/lib && ln -s "$(ls $(python -c 'import onnxruntime,os;print(os.path.dirname(onnxruntime.__file__))')/capi/libonnxruntime.so.* | head -1)" /app/bin/lib/libonnxruntime.so

CMD ["python", "main.py"]
