#!/usr/bin/env bash
# Run on Amazon Linux 2023 EC2 from the project root:
#   SNS_TOPIC_ARN=arn:aws:sns:... AWS_REGION=ap-south-1 bash deploy/ec2_setup.sh
set -euo pipefail
: "${SNS_TOPIC_ARN:?Set SNS_TOPIC_ARN}"
REGION="${AWS_REGION:-ap-south-1}"
APP_DIR=/opt/triphub

sudo dnf install -y python3 python3-pip nginx
sudo useradd --system --no-create-home --shell /sbin/nologin triphub 2>/dev/null || true
sudo mkdir -p "$APP_DIR"
sudo cp -r app.py requirements.txt templates static "$APP_DIR"/
sudo python3 -m venv "$APP_DIR/venv"
sudo "$APP_DIR/venv/bin/pip" install --no-cache-dir -r "$APP_DIR/requirements.txt"
sudo chown -R triphub:triphub "$APP_DIR"

if [ ! -f /etc/triphub.env ]; then
  printf 'AWS_REGION=%s\nTABLE_PREFIX=tb\nSNS_TOPIC_ARN=%s\nSECRET_KEY=%s\n' \
    "$REGION" "$SNS_TOPIC_ARN" "$(python3 -c 'import secrets;print(secrets.token_hex(32))')" | sudo tee /etc/triphub.env >/dev/null
  sudo chmod 600 /etc/triphub.env
fi

sudo tee /etc/systemd/system/triphub.service >/dev/null <<'UNIT'
[Unit]
Description=TripHub booking app
After=network.target

[Service]
User=triphub
WorkingDirectory=/opt/triphub
EnvironmentFile=/etc/triphub.env
ExecStart=/opt/triphub/venv/bin/gunicorn -w 3 -b 127.0.0.1:8000 app:app
Restart=always

[Install]
WantedBy=multi-user.target
UNIT

[ -f /etc/nginx/nginx.conf.orig ] || sudo cp /etc/nginx/nginx.conf /etc/nginx/nginx.conf.orig
sudo tee /etc/nginx/nginx.conf >/dev/null <<'NGINX'
user nginx;
worker_processes auto;
pid /run/nginx.pid;
events { worker_connections 1024; }
http {
  include /etc/nginx/mime.types;
  default_type application/octet-stream;
  server_tokens off;
  server {
    listen 80 default_server;
    server_name _;
    location / {
      proxy_pass http://127.0.0.1:8000;
      proxy_set_header Host $host;
      proxy_set_header X-Real-IP $remote_addr;
      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
      proxy_set_header X-Forwarded-Proto $scheme;
    }
  }
}
NGINX
sudo nginx -t
sudo systemctl daemon-reload
sudo systemctl enable --now triphub nginx
sudo systemctl restart triphub nginx
echo "Deployed. Check: curl http://localhost/health"
