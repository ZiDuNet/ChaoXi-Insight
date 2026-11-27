# syntax=docker/dockerfile:1.7
ARG BASE_IMAGE=ubuntu:24.04
FROM ${BASE_IMAGE}

ARG DEBIAN_FRONTEND=noninteractive
ARG REQ_FILE=requirements-linux.txt
ARG INSTALL_NVDEC_FFMPEG=0
ARG INSTALL_AMD_RUNTIME=0

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    YOLO_OFFLINE=1 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip ffmpeg \
        libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 libgomp1 \
        fonts-wqy-zenhei fonts-noto-cjk \
        ca-certificates curl tzdata procps iproute2 \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --upgrade pip setuptools wheel

WORKDIR /opt/chaoxi
COPY requirements*.txt /tmp/requirements/
RUN /opt/venv/bin/python -m pip install -r "/tmp/requirements/${REQ_FILE}" \
    && /opt/venv/bin/python -m pip install -r /tmp/requirements/requirements-pg.txt \
    && rm -rf /tmp/requirements

COPY . /opt/chaoxi

RUN ln -sfn /opt/venv /opt/chaoxi/.venv \
    && mkdir -p static/storage static/upload log .runtime /var/lib/chaoxi /opt/chaoxi-seed \
    && cp -a static/upload /opt/chaoxi-seed/upload \
    && chmod +x deploy/docker/entrypoint.sh deploy/ubuntu/*.sh deploy/linux/*.sh \
    && if [ "$INSTALL_NVDEC_FFMPEG" = "1" ]; then \
         deploy/ubuntu/install_ffmpeg_nvdec.sh; \
       fi \
    && if [ "$INSTALL_AMD_RUNTIME" = "1" ]; then \
         mkdir -p .runtime \
         && grep -E '^(torch|torchvision)==' requirements-amd.txt > .runtime/amd-torch.txt \
         && /opt/venv/bin/python -m pip install --target .runtime/rocm-torch \
              -r .runtime/amd-torch.txt \
         && python3 -m venv .venv-rai \
         && .venv-rai/bin/python -m pip install --upgrade pip \
         && .venv-rai/bin/python -m pip install \
              onnxruntime-vitisai==1.30.0 amd-quark==0.13 joblib scipy \
              sentencepiece onnxscript "onnxslim>=0.1.84" plotly ninja; \
       fi

ENTRYPOINT ["/opt/chaoxi/deploy/docker/entrypoint.sh"]
CMD ["web"]
