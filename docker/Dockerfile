# Two stages: `build` compiles unfurl's Rust extension and any dependency
# without a wheel; the image itself gets only the wheels, so the Rust toolchain,
# cargo's cache and the C compiler (together ~2.5 GB) stay behind.

FROM python:3.14-slim AS build

RUN apt-get -qq update && \
    apt-get -qq install -y --no-install-recommends git curl build-essential && \
    apt-get -qq clean -y && rm -rf /var/lib/apt/lists/*

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal

COPY . /unfurl

# the locked dependencies, then unfurl itself (setuptools-scm reads its version from .git).
# Downloads are checked against Pipfile.lock's hashes, as `pipenv install --deploy` did;
# the image installs the wheels built here without them, since a wheel built from a
# source archive can't match the archive's hash, and nothing is downloaded there.
RUN . "$HOME/.cargo/env" && \
    pip install --no-cache-dir pipenv==2026.6.2 setuptools-rust && \
    cd /unfurl/unfurl/templates/python3.14 && \
    pipenv requirements --hash > /locked-requirements.txt && \
    pipenv requirements > /wheels-requirements.txt && \
    pip wheel --no-cache-dir --require-hashes --wheel-dir /wheels -r /locked-requirements.txt && \
    pip wheel --no-cache-dir --no-deps --wheel-dir /wheels /unfurl && \
    mv /wheels-requirements.txt /wheels/requirements.txt


FROM python:3.14-slim

RUN apt-get -qq update && \
    apt-get -qq install -y --no-install-recommends git curl unzip wget expect openssh-client && \
    apt-get -qq clean -y && rm -rf /var/lib/apt/lists/*

ARG TOFU_VERSION=1.13.1
# the last MPL release, for deployments that haven't migrated to OpenTofu
ARG TERRAFORM_VERSION=1.5.7
ARG HELM_VERSION=3.22.1
ARG GCLOUD_VERSION=499.0.0
ARG KOMPOSE_VERSION=v1.38.0
# unfurl's pinned version (tosca_plugins/k8s.yaml), so it needn't install its own with asdf
ARG KUBECTL_VERSION=1.36.6
# `TARGETARCH` and `TARGETOS` are supplied automatically by Docker
# Buildx for multi-platform builds (e.g. `--platform linux/arm64`).
# A plain `docker build` without buildx leaves them empty, so we
# default to amd64 below so single-arch builds still work locally.
ARG TARGETARCH=amd64
ARG TARGETOS=linux
ENV PATH="${PATH}:/google-cloud-sdk/bin" \
    PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1

# Map TARGETARCH to the per-tool naming each upstream uses.  GCloud
# publishes its arm64 archive as `linux-arm` (no `64` suffix); the
# others all use `linux-arm64` / `linux-amd64` directly.
RUN GCLOUD_ARCH="$(case "$TARGETARCH" in amd64) echo x86 ;; arm64) echo arm ;; *) echo "unsupported TARGETARCH=$TARGETARCH" >&2; exit 1 ;; esac)" && \
    \
    echo "Installing OpenTofu (${TARGETOS}/${TARGETARCH})" && \
    wget -qO /tofu.zip \
    "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_${TARGETOS}_${TARGETARCH}.zip" && \
    unzip /tofu.zip tofu -d /usr/local/bin && \
    rm -f /tofu.zip && \
    \
    echo "Installing Terraform (${TARGETOS}/${TARGETARCH})" && \
    wget -qO /terraform.zip \
    "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/terraform_${TERRAFORM_VERSION}_${TARGETOS}_${TARGETARCH}.zip" && \
    unzip /terraform.zip terraform -d /usr/local/bin && \
    rm -f /terraform.zip && \
    \
    echo "Installing Helm (${TARGETOS}/${TARGETARCH})" && \
    wget -qO /helm.tar.gz \
    "https://get.helm.sh/helm-v${HELM_VERSION}-${TARGETOS}-${TARGETARCH}.tar.gz" && \
    tar -zxf /helm.tar.gz && \
    mv "/${TARGETOS}-${TARGETARCH}/helm" /usr/local/bin/helm && \
    rm -rf /helm.tar.gz "/${TARGETOS}-${TARGETARCH}" && \
    \
    echo "Installing Kubectl (${TARGETOS}/${TARGETARCH})" && \
    wget -qO /usr/local/bin/kubectl \
    "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/${TARGETOS}/${TARGETARCH}/kubectl" && \
    chmod +x /usr/local/bin/kubectl && \
    \
    echo "Installing Kompose (${TARGETOS}/${TARGETARCH})" && \
    wget -qO /usr/local/bin/kompose \
    "https://github.com/kubernetes/kompose/releases/download/${KOMPOSE_VERSION}/kompose-${TARGETOS}-${TARGETARCH}" && \
    chmod +x /usr/local/bin/kompose && \
    \
    echo "Installing GCloud SDK (${TARGETOS}/${GCLOUD_ARCH})" && \
    wget -qO /google-cloud-sdk.tar.gz \
    "https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-sdk-${GCLOUD_VERSION}-${TARGETOS}-${GCLOUD_ARCH}.tar.gz" && \
    tar -zxf /google-cloud-sdk.tar.gz && \
    rm -f /google-cloud-sdk.tar.gz && \
    # kubectl is installed above at unfurl's version; gcloud's kubectl component
    # adds six more copies. Nothing unfurl or its blueprints run uses bq or gsutil.
    gcloud components install --quiet gke-gcloud-auth-plugin && \
    gcloud components remove --quiet bq gsutil && \
    rm -rf /google-cloud-sdk/.install/.backup

COPY --from=build /wheels /wheels
COPY docker/aux/install-collections.py /tmp/

RUN pip install --no-cache-dir --no-index --find-links /wheels -r /wheels/requirements.txt && \
    pip install --no-cache-dir --no-index --no-deps /wheels/unfurl-*.whl && \
    python /tmp/install-collections.py ~/.ansible/collections && \
    unfurl version && rm -rf /wheels /tmp/install-collections.py
