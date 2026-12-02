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

## 4. `systemd` 서비스 및 일일/모니터링 타이머 등록
```bash
sudo cp deploy/gmp-server.service /etc/systemd/system/
sudo cp deploy/gmp-crawl.service /etc/systemd/system/
sudo cp deploy/gmp-crawl.timer /etc/systemd/system/
sudo cp deploy/gmp-monitor.service /etc/systemd/system/
sudo cp deploy/gmp-monitor.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gmp-server.service gmp-crawl.timer gmp-monitor.timer
```
- `gmp-crawl.service`는 `Nice=15`, `IOSchedulingClass=idle`, `CPUQuota=50%`, `MemoryHigh=280M`로 다른 서비스와 격리 실행되며, 완료 후 `gmp backup --keep-days 7`로 7일 롤링 WAL 스냅샷을 보관합니다.
- `gmp-monitor.timer`는 10분마다 `data/metrics/resource_YYYYMM.csv`에 시스템 RAM/Swap, `gmp-server`, `docker` 메모리를 기록합니다(`tail -n 20 /opt/git-my-parts/data/metrics/resource_*.csv` 또는 웹 콘솔 `/system`, `/api/metrics`, `/api/metrics/csv`로 조회·다운로드).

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
