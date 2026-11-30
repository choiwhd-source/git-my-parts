# Oracle Cloud Always Free VPS (1GB RAM) 무인 운영 가이드

## 1. 2GB Swap 필수 설정 (OOM 방지)
```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 2. Tailscale VPN 설치 (외부 포트 개방 0 — 권장)
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
tailscale ip -4
```

## 3. 프로젝트 설치 및 `.env` 설정
```bash
sudo mkdir -p /opt/git-my-parts && sudo chown ubuntu:ubuntu /opt/git-my-parts
git clone https://github.com/choiwhd-source/git-my-parts.git /opt/git-my-parts
cd /opt/git-my-parts
uv sync
cp .env.example .env
# .env에 GITHUB_TOKEN, GEMINI_API_KEY, GMP_MCP_BEARER_TOKEN(긴 랜덤 문자열) 설정
```

## 4. `systemd` 서비스 및 일일 타이머 등록
```bash
sudo cp deploy/gmp-server.service /etc/systemd/system/
sudo cp deploy/gmp-crawl.service /etc/systemd/system/
sudo cp deploy/gmp-crawl.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gmp-server.service gmp-crawl.timer
```
- `gmp-crawl.service`는 일일 수집·복구 완료 후 `gmp backup --keep-days 7`을 자동 실행하여 `data/backups/` 아래에 무중단 SQLite WAL 스냅샷을 7일분 롤링 보관합니다.

## 5. 접속 및 IDE 원격 MCP 연결
- **Web 관리 콘솔:** `http://<tailscale-ip>:8765/` (`GMP_MCP_BEARER_TOKEN`으로 로그인)
- **IDE MCP 설정:**
  ```json
  {
    "mcpServers": {
      "git-my-parts": {
        "url": "http://<tailscale-ip>:8765/mcp/",
        "headers": {
          "Authorization": "Bearer <GMP_MCP_BEARER_TOKEN>"
        }
      }
    }
  }
  ```
