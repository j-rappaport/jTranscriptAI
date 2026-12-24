#!/bin/bash
# Runs ON the server (sent by deploy.ps1 through Session Manager).
# Fetches the app bundle from S3, writes .env from Parameter Store, and restarts the containers.
set -euo pipefail

BUCKET=crp-backups-597078796282
REGION=us-east-2
cd /opt/crp

aws s3 cp "s3://$BUCKET/deploy/app.tar.gz" /tmp/app.tar.gz --region "$REGION" --only-show-errors
rm -rf app.new && mkdir app.new && tar -xzf /tmp/app.tar.gz -C app.new
rm -rf app && mv app.new app
cp app/deploy/aws/docker-compose.yml app/deploy/aws/Caddyfile .

param() { aws ssm get-parameter --region "$REGION" --name "$1" --with-decryption --query Parameter.Value --output text; }
TOKEN=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
PUBLIC_IP=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/public-ipv4)
SITE_ADDRESS=$(param /crp/SITE_ADDRESS 2>/dev/null || echo "${PUBLIC_IP//./-}.sslip.io")

umask 077
cat > .env <<EOF
DB_PASSWORD=$(param /crp/DB_PASSWORD)
ASSEMBLYAI_API_KEY=$(param /crp/ASSEMBLYAI_API_KEY)
CLERK_JWKS_URL=$(param /crp/CLERK_JWKS_URL)
AUDIO_BUCKET=crp-audio-597078796282
AWS_REGION=$REGION
SITE_ADDRESS=$SITE_ADDRESS
APP_URL=https://$SITE_ADDRESS
EOF
for name in STRIPE_SECRET_KEY STRIPE_WEBHOOK_SECRET; do
  value=$(param "/crp/$name" 2>/dev/null) && echo "$name=$value" >> .env || true
done

install -m 755 app/deploy/aws/backup-db.sh /usr/local/bin/crp-backup-db
install -m 755 app/deploy/aws/update-server.sh /usr/local/bin/crp-update-server
install -m 644 app/deploy/aws/crp-backup.service app/deploy/aws/crp-backup.timer \
  app/deploy/aws/crp-update.service app/deploy/aws/crp-update.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now crp-backup.timer crp-update.timer

# --pull: rebuild on the latest Python base image, so the app gets its security fixes on every deploy
docker compose build --pull
docker compose up -d --remove-orphans
docker image prune -f
docker compose ps
echo "Deployed to https://$SITE_ADDRESS"
