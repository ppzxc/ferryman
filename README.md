# ferryman

새 버전 태그가 이미지 저장소에 올라오면 Docker Compose 앱을 자동으로 배포하는 작은 프로그램입니다.
서버에서 컨테이너로 돌면서 저장소를 주기적으로 확인하므로, 외부에서 서버로 들어오는 접속이 필요 없습니다.

## 배포 순서

1. 저장소에서 가장 높은 `1.2.3` 또는 `v1.2.3` 태그를 찾습니다.
2. 이미지 고유값(digest)에 대한 cosign 서명과, 서명에 적힌 버전을 확인합니다.
3. 이미지를 받고, DB 구조가 바뀐 버전이면 멈춘 뒤 승인을 기다립니다.
4. Compose 설정과 상태 확인(health check)이 있는지 검사합니다.
5. DB를 백업합니다.
6. `.env`의 이미지 변수만 바꾸고 그 서비스만 다시 띄웁니다.
7. 앱이 정상 상태가 되지 않으면 이전 이미지로 되돌리고 알립니다.

5번까지 어느 단계에서 실패해도 실행 중인 앱은 그대로입니다. 배포 도중 서버가 꺼지면 다시 켜질 때 이전 버전으로 되돌립니다.

## 한계

- 앱을 바꾸는 동안 짧은 중단이 있습니다.
- 여러 서버에 순서대로 배포하는 기능은 없습니다. 서버마다 따로 동작합니다.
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

## 명령

```sh
docker compose exec ferryman ferryman status            # 배포된 버전과 멈춘 버전
docker compose exec ferryman ferryman approve web 1.4.0 # DB 구조가 바뀐 버전 승인
docker compose exec ferryman ferryman retry web         # 실패한 버전 다시 시도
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
