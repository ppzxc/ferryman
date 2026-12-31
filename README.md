# ferryman

새 버전 태그가 이미지 저장소에 올라오면 Docker Compose 앱을 자동으로 배포하는 작은 프로그램입니다.
서버에서 컨테이너로 돌면서 저장소를 주기적으로 확인하므로, 외부에서 서버로 들어오는 접속이 필요 없습니다.

## 배포 순서

1. 저장소에서 가장 높은 `1.2.3` 또는 `v1.2.3` 태그를 찾습니다.
2. 이미지 고유값(digest)에 대한 cosign 서명과, 서명에 적힌 버전을 확인합니다.
3. 이미지를 받고, DB 구조가 바뀐 버전이면 멈춘 뒤 승인을 기다립니다.
4. Compose 설정과 상태 확인(health check)이 있는지 검사합니다. 서버가 여러 대면 다른 서버의 상태도 확인합니다.
5. DB를 백업합니다.
6. `.env`의 이미지 변수만 바꾸고 그 서비스만 다시 띄웁니다.
7. 앱이 정상 상태가 되지 않으면 이전 이미지로 되돌리고 알립니다.

5번까지 어느 단계에서 실패해도 실행 중인 앱은 그대로입니다. 배포 도중 서버가 꺼지면 다시 켜질 때 이전 버전으로 되돌립니다. 서버가 여러 대이고 새 버전이 이미 정상이면 그대로 둡니다.

## 한계

- 앱을 바꾸는 동안 짧은 중단이 있습니다.
- 여러 서버에 순서대로 배포할 때, 새 버전과 이전 버전이 잠시 같은 DB를 함께 씁니다. ferryman은 두 버전이 함께 동작하는지 확인하지 못합니다.
- 되돌리기는 이미지만 되돌립니다. DB는 백업 파일로 직접 복구해야 합니다.
- DB 백업은 MariaDB와 MySQL만 지원합니다.

## 설치

1. [`examples`](examples)의 `ferryman.toml`과 `apps.d/web.toml`을 `/etc/ferryman`에 두고 고칩니다. 앱마다 `apps.d`에 파일을 하나씩 둡니다.
2. 비공개 저장소라면 로그인 정보를 `/etc/ferryman/docker/config.json`에 둡니다. 내려받기만 되는 계정을 쓰세요.
3. 앱의 `compose.yml`에서 이미지를 변수로 바꿉니다. 변수 값은 ferryman이 같은 폴더의 `.env`에 적습니다.

   ```yaml
   services:
     app:
       image: ${WEB_IMAGE:?}
   ```

4. 설정을 검사한 뒤 [`examples/compose.yml`](examples/compose.yml)로 띄웁니다.

   ```sh
   docker compose run --rm ferryman config
   docker compose up -d
   ```

이미 돌고 있는 앱이라면 `.env`에 지금 버전을 `WEB_IMAGE=registry.example.com/web/app:1.2.3` 형식으로 먼저 적으세요. 비워 두면 첫 설치로 보고, 실패했을 때 되돌릴 버전이 없습니다.

## 서명

`[signature]`는 꼭 있어야 하고, `{tag}`로 버전과 묶여야 합니다. 그래야 예전에 서명한 이미지를 새 태그로 다시 올리는 공격을 막을 수 있습니다.

- **키 없이(keyless):** `identity`와 `issuer`를 적습니다. GitHub Actions의 태그 workflow로 서명하면 저장소와 workflow 이름이 공개 기록에 남습니다.
- **키로:** `key`에 공개 키 경로를, `annotations = { version = "{tag}" }`를 적고, 서명할 때 `--annotations version=1.2.3`을 붙입니다. 공개 기록을 쓰지 않으려면 `ignore_tlog = true`로 둡니다.

## 여러 서버에 한 대씩 배포

`[rollout]`을 적으면 앞 서버에서 새 버전이 정상일 때만 다음 서버로 넘어갑니다. ferryman끼리는 통신하지 않습니다. 다른 서버에서 실행 중인 앱의 상태 주소만 읽습니다. 서버마다 다르게 적습니다.

```toml
# 두 번째 서버의 설정
[rollout]
own = "http://10.0.0.2:8080/ready"      # 이 서버의 상태 주소입니다
after = ["http://10.0.0.1:8080/ready"]  # 이 서버들이 새 버전으로 정상이어야 합니다
peers = ["http://10.0.0.3:8080/ready"]  # 이 서버들이 정상이어야 합니다. 버전은 상관없습니다
stable_seconds = 120                    # 앞 서버가 이 시간 동안 계속 정상이어야 합니다
```

`own`은 모든 서버에 적습니다. 첫 서버에는 `peers`만, 마지막 서버에는 `after`만 더 적습니다. 상태 주소는 정상일 때 200과 `{"status":"UP","version":"1.2.3"}`을 답해야 합니다. `version`은 이미지 태그와 같아야 합니다. 이름이 다르면 `status_field`, `healthy_status`, `version_field`로 바꿉니다. `status_field = ""`로 두면 200과 버전만 확인합니다. 응답은 `timeout_seconds`(기본 3초)까지 기다립니다.

- **앞 서버에서 실패하면** 그 서버만 이전 버전으로 돌아가고, 뒤 서버는 바꾸지 않습니다.
- **다른 서버가 꺼져 있으면** 바꾸지 않고 기다립니다. `alert_after_seconds`(기본 10분)가 지나면 알립니다. `ferryman proceed`로 기다리지 않고 배포할 수 있습니다.
- **`own`이 정상이 아니면** `peers`를 기다리지 않습니다. 모든 서버가 비정상일 때도 고친 버전을 배포할 수 있습니다.
- **앞 서버를 나중에 되돌리면** 뒤 서버가 알립니다. 뒤 서버는 자동으로 되돌리지 않습니다.
- **DB가 하나라면** `[backup]`은 첫 서버에만 적습니다. DB 구조가 바뀐 버전도 첫 서버에서 한 번만 승인합니다. `schema_path`는 모든 서버에 똑같이 적으세요. `proceed`로 건너뛴 서버에서는 따로 승인해야 합니다.
- **첫 설치도** `schema_path`가 있으면 승인을 기다립니다. 비교할 이전 버전이 없기 때문입니다.
- **DB 구조는** 이전 버전도 계속 동작하도록 바꿔야 합니다. 먼저 추가하고, 다음 버전에서 지웁니다.

다음은 막지 못합니다.

- `interval_seconds`마다 확인하므로 그 사이의 짧은 장애는 보지 못합니다.
- 배포가 끝나기 전에 더 높은 버전을 올리면, 두 서버가 몇 초 차이로 동시에 바꿀 수 있습니다. 앞 배포가 끝난 뒤에 올리세요.
- 실패한 서버를 되돌릴 때는 다른 서버를 기다리지 않습니다.
- 다른 서버의 버전은 번호로만 비교합니다. 저장소에서 태그를 덮어쓸 수 없게 하세요.

상태 주소와 Docker 상태 확인은 같은 것을 검사하게 하세요. 상태 주소만 먼저 정상이 되면 뒤 서버가 앞질러 배포할 수 있습니다. 상태 주소가 없는 버전은 비정상으로 봅니다. 이때는 첫 서버부터 차례로 배포하지만, `peers`가 정상인지는 확인하지 못합니다.

 앱을 종료할 때 요청을 끝까지 처리하게 하려면 앱의 `stop_grace_period`를 충분히 길게 둡니다.

## 알림

배포를 마쳤을 때, 실패했을 때, 승인이나 다른 서버를 기다릴 때 웹훅으로 알립니다. `ferryman.toml`에 `webhook_url_file`이 없으면 로그에만 남깁니다.

- **형식:** `webhook_format = "json"`(기본)은 `{"text": "..."}`를, `"text"`는 알림 글만 일반 텍스트로 보냅니다.
- **인증 헤더:** 웹훅이 헤더를 요구하면 `X-Token: 값`처럼 한 줄을 적은 파일을 만들고, `webhook_header_file`에 그 경로를 적습니다. 주소가 `http://`이면 헤더가 암호화되지 않은 채 전달되므로 `https://`를 쓰세요.

주소와 헤더는 비밀값이므로 로그에 남기지 않습니다. 보내지 못하면 오류 종류만 로그에 남기고, 배포는 계속합니다. 웹훅이 다른 주소로 넘기는 응답(redirect)은 따라가지 않습니다.

## 명령

```sh
docker compose exec ferryman ferryman status            # 배포된 버전과 멈춘 버전
docker compose exec ferryman ferryman approve web 1.4.0 # DB 구조가 바뀐 버전 승인
docker compose exec ferryman ferryman retry web         # 실패한 버전 다시 시도
docker compose exec ferryman ferryman proceed web 1.4.0 # 다른 서버를 기다리지 않고 배포
docker compose exec ferryman ferryman rollback web      # 바로 전 버전으로 되돌리기
```

## 보안

ferryman은 Docker 소켓을 쓰므로 서버의 root와 같은 권한을 가집니다. `/etc/ferryman`과 앱의 Compose 폴더는 관리자만 쓸 수 있게 하세요.

## 개발

Docker가 있는 Linux에서 실행합니다. 종단 시험은 실제 저장소, DB, 앱을 임시로 띄우고 끝나면 지웁니다.

```sh
python3 -m unittest discover -s tests
docker build -t ferryman:e2e . && e2e/run.sh
```
