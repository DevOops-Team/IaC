# eks-switch 이미지 (GPU-414): 웹(app.py)과 Job 실행기(runner.sh)를 같은 이미지로 쓴다.
# 빌드 컨텍스트는 IaC 레포 루트다: docker build -f tools/eks-switch/Dockerfile .
#   이미지 안의 IaC(terraform · scripts)는 빌드한 커밋 그대로다. 웹과 Job이 같은 digest를 쓰면 같은 IaC 커밋으로 실행된다.
#   K8s 레포(eks_gate.py · 펜싱)는 공개 레포를 K8S_REF 커밋으로 고정해 받는다. 올릴 때 이 값을 바꾼다.
# 버전을 올릴 때: 아래 ARG와 SHA256을 함께 바꾼다 (terraform은 live/*/versions.tf required_version과 맞출 것)
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ARG TERRAFORM_VERSION=1.17.0
ARG TERRAFORM_SHA256=c168cab7c637a8769fdb90089ddd19de701bc6ff8aca64dc2e2185fe46f59f67
ARG KUBECTL_VERSION=v1.35.12
ARG KUBECTL_SHA256=8f92535a14b567adbda5b48f8192105ad42f53027d9b5f9edb869451809917e6
ARG AWSCLI_VERSION=2.27.50
ARG K8S_REF=4eb1cf5ea024612a6213d9352b356b2c2ec42077

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip git openssh-client \
 && rm -rf /var/lib/apt/lists/*

RUN set -eux; cd /tmp \
 && curl -fsSLo tf.zip "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/terraform_${TERRAFORM_VERSION}_linux_amd64.zip" \
 && echo "${TERRAFORM_SHA256}  tf.zip" | sha256sum -c - \
 && unzip -q tf.zip -d /usr/local/bin terraform && rm tf.zip \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
 && echo "${KUBECTL_SHA256}  /usr/local/bin/kubectl" | sha256sum -c - && chmod 755 /usr/local/bin/kubectl \
 && curl -fsSLo aws.zip "https://awscli.amazonaws.com/awscli-exe-linux-x86_64-${AWSCLI_VERSION}.zip" \
 && unzip -q aws.zip && ./aws/install && rm -rf aws aws.zip \
 && terraform version && kubectl version --client && aws --version

COPY tools/eks-switch/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

RUN git init -q /opt/devoops/K8s && cd /opt/devoops/K8s \
 && git remote add origin https://github.com/DevOops-Team/K8s.git \
 && git fetch -q --depth 1 origin "${K8S_REF}" && git checkout -q FETCH_HEAD && rm -rf .git

COPY terraform /opt/devoops/IaC/terraform
COPY scripts /opt/devoops/IaC/scripts
COPY tools/eks-switch /opt/devoops/IaC/tools/eks-switch
# 로컬 전용 값(terraform.local.tfvars)이 이미지에 들어가지 않게 한다 (.dockerignore와 이중)
RUN find /opt/devoops/IaC -name 'terraform.local.tfvars' -delete \
 && find /opt/devoops/IaC -name '.terraform' -type d -prune -exec rm -rf {} + \
 && chmod 755 /opt/devoops/IaC/tools/eks-switch/runner.sh /opt/devoops/IaC/terraform/run.sh

# provider는 Job마다 받는다 (TF_PLUGIN_CACHE_DIR는 emptyDir). HOME은 쓰기 가능한 emptyDir로 마운트한다
RUN useradd -u 10001 -m runner
USER 10001
ENV HOME=/home/runner IAC_DIR=/opt/devoops/IaC K8S_REPO=/opt/devoops/K8s PYTHONUNBUFFERED=1
WORKDIR /opt/devoops/IaC
EXPOSE 8080
CMD ["python3", "/opt/devoops/IaC/tools/eks-switch/app.py"]
