# miniserver 제어 페이지

tailnet 전용 웹 페이지: **https://miniserver.your-tailnet.ts.net/**

- Tuya 전원: `monitor-plug`, `bedroom-light`, 천장등 `ceiling-upper`(스위치 1)·`ceiling-lower`(스위치 2)·`ceiling-all`.
  `ceiling-all`은 두 스위치를 **동시에** 켜고 끈다. 천장등 상태는 `ceiling-all` 한 번 조회로 세 줄을 채운다(같은 물리 기기라 병렬 조회 시 409).
- 휴대폰 exit node 모드 (miniserver 선택 시):
  - **VPN 켜기 = `vpn`**: Proton 경유. 터널이 끊기면 차단(fail-closed).
  - **VPN 끄기 = `direct`**: 일반 exit node처럼 집(한국) 회선으로 나간다. 해외에서 한국 망이 필요할 때.
  - 모드는 `/var/lib/eruin-phone-vpn/mode`에 저장되고 guard가 부팅 때 읽는다(없거나 잘못되면 `vpn`). 재부팅해도 유지.
  - 휴대폰 IPv6 인터넷은 두 모드 모두 차단(집 회선에 IPv6 없음). Proton 터널은 두 모드에서 계속 떠 있다.
  - 웹은 `eruin-phone-mode@vpn|direct.service`만 start한다. 터널·**guard는 건드리지 않는다** — `tailscaled`가 guard에 `Requires=`로 묶여 있어 멈추면 Tailscale이 같이 내려간다.

- 상태 요약: 방 온습도, 메인 PC·eruinserver·miniserver 부하/온도(hub `/status.json`을 서버에서 축약, GPU UUID·이력 제외).
- 서비스 패널: hub 감시 항목 전체(문제 항목 먼저, 상세 사유 표시). `phone-vpn` 감시 포함.

## 구조

| 항목 | 위치(.5) |
| --- | --- |
| 앱 | `~/project/minipc-control/control.py`, `index.html` (stdlib만 사용) |
| 유닛 | `/etc/systemd/system/minipc-control.service` — `127.0.0.1:8095`, User=eruin |
| 공개 | `tailscale serve --bg --https=443 http://127.0.0.1:8095` (tailnet only, funnel 아님) |
| 모드 유닛 | `/etc/systemd/system/eruin-phone-mode@.service` → `eruin-phone-vpn.py set-mode %i` |
| 권한 | `/etc/polkit-1/rules.d/50-minipc-control.rules` — eruin이 `eruin-phone-mode@vpn`/`@direct`의 start만 가능 |
| 상태 읽기 | `/etc/systemd/system/eruin-phone-vpn.service.d/60-status-readable.conf` — `RuntimeDirectoryMode=0755` |

공개 80/443(nginx, `192.168.0.5`)과는 별개다. serve는 Tailscale IP에서만 받는다.

## 보안

- 모든 요청은 serve가 붙이는 `Tailscale-User-Login`이 `CONTROL_ALLOWED_LOGINS`와 일치해야 한다. 태그 기기(muse 등)는 이 헤더가 없어 403.
- 변경 요청은 POST + `Content-Type: application/json` + `X-Control: 1` (교차 출처는 preflight에서 막힘), `Sec-Fetch-Site`가 있으면 same-origin만.
- Tuya 토큰은 서버에서만 읽어 `127.0.0.1:8091` IoT API로 전달하며 응답에 포함하지 않는다.
- loopback 바인딩이므로 miniPC 로컬 프로세스는 헤더를 위조할 수 있다(로컬 사용자는 eruin뿐).

## 운영

```bash
sudo systemctl status minipc-control --no-pager
journalctl -u minipc-control -n 30 --no-pager      # 누가 무엇을 켰는지 기록
python3 -B -m unittest -v test_control
tailscale serve status
sudo tailscale serve --https=443 off               # 공개 중단
```

배포: `.3`의 `~/project/minipc/minipc-control/`에서 수정·테스트 → `.5`의 `~/project/minipc-control/`로 복사 →
`deploy/` 파일은 `install -m 644`로 설치(umask 077 때문에 권한을 명시). 앱만 바뀌면 `sudo systemctl restart minipc-control`.
