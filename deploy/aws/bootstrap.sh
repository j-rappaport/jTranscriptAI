#!/bin/bash
# EC2 user data: runs once when the server is first created (Amazon Linux 2023, arm64).
# Installs Docker; the app itself arrives with server-deploy.sh.
set -euxo pipefail

dnf install -y docker
systemctl enable --now docker

# Docker Compose plugin (not in the Amazon Linux repos)
mkdir -p /usr/local/lib/docker/cli-plugins
curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
  https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-aarch64
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose

# 2 GB swap: headroom for ffmpeg mixdowns and image builds on a 2 GB server
fallocate -l 2G /swapfile
chmod 600 /swapfile
mkswap /swapfile
swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

mkdir -p /opt/crp
