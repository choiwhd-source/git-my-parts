# Oracle Cloud Always Free VPS (1GB RAM) 무인 운영 가이드

## 1. 2GB Swap 필수 설정 (OOM 방지)
```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 2. Tailscale VPN 설치 및 자동 HTTPS (외부 포트 개방 0 — 권장)
- Oracle Cloud Console(Security List / NSG)에서 **TCP 8765 인그레스 규칙을 반드시 삭제**하여 외부 직접 접속을 차단합니다.
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```
- Tailscale 관리 콘솔(`https://login.tailscale.com/admin/dns`)에서 **MagicDNS**와 **HTTPS Certificates**를 활성화합니다.
- 로컬 루프백(`127.0.0.1:8765`)으로 떠 있는 서버를 Tailscale HTTPS 프록시로 노출합니다.
```bash
sudo tailscale serve --bg 8765
tailscale serve status
```

## 3. 프로젝트 설치 및 `.env` 설정
```bash
sudo mkdir -p /opt/git-my-parts && sudo chown ubuntu:ubuntu /opt/git-my-parts
git clone https://github.com/choiwhd-source/git-my-parts.git /opt/git-my-parts
cd /opt/git-my-parts
uv sync
cp .env.example .env
# 긴 랜덤 토큰 생성 (32바이트 hex)
openssl rand -hex 32
# .env에 GITHUB_TOKEN, GEMINI_API_KEY, GMP_MCP_BEARER_TOKEN 설정 후 권한 제한
chmod 600 /opt/git-my-parts/.env
```
- 기존에 평문 HTTP로 사용하던 토큰이 있다면 즉시 새 랜덤 문자열로 교체하세요.
- `gmp serve`는 루프백(`127.0.0.1`, `::1`, `localhost`) 이외의 호스트에 바인딩할 때 인증 토큰이 비어 있으면 기동을 거부(Fail-Closed)합니다.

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
- **Web 관리 콘솔:** `https://<hostname>.<tailnet>.ts.net/` (`GMP_MCP_BEARER_TOKEN`으로 로그인, HTTPS 세션 쿠키 자동 `Secure` 적용 및 `POST /logout` 지원)
- **IDE MCP 설정:**
  ```json
  {
    "mcpServers": {
      "git-my-parts": {
        "url": "https://<hostname>.<tailnet>.ts.net/mcp/",
        "headers": {
          "Authorization": "Bearer <GMP_MCP_BEARER_TOKEN>"
        }
      }
    }
  }
  ```
