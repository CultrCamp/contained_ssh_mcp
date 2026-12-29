# contained_ssh_mcp

YAML에 정의한 허용 명령만 SSH로 원격 서버에서 실행하고 결과를 반환하는 MCP 서버입니다. STDIO와 Streamable HTTP 전송을 지원합니다.

## 개요

MCP 클라이언트가 여러 원격 서버에서 정해진 명령만 실행하도록 제한하는 서버입니다. 명령 allowlist, 서버 alias, 파라미터 검증을 YAML 파일 하나에서 관리합니다.

- `commands`에 등록한 명령만 MCP 도구로 노출합니다. 임의의 명령 문자열을 받는 도구는 없습니다.
- MCP 도구 스키마와 응답에는 서버 alias만 나옵니다. host/IP는 YAML에만 저장되고 SSH 실행 직전에 내부에서만 사용합니다.
- 명령에 `outputSchema`(JSON Schema)를 정의하면 `tools/list` 도구 정의에 포함되고, 성공한 호출은 `structuredContent`로도 결과를 반환합니다.
- SSH 오류와 원격 출력에 포함된 설정된 host 문자열은 alias로 치환합니다.
- MCP Prompt `usage_guide`로 서버 사용 방법, 주의사항, 등록된 도구 목록(Markdown 표)을 제공합니다.
- MCP Resource `contained-ssh-mcp://servers`로 현재 설정에 등록된 관리 대상 서버 alias 목록만 읽기 전용 JSON으로 제공합니다.
- Streamable HTTP 엔드포인트는 `Authorization: Bearer <api_key>` 헤더를 요구합니다.

## 요구 사항

- Python 3.11 이상
- [uv](https://docs.astral.sh/uv/)

SSH 연결은 AsyncSSH 라이브러리로 처리하므로 로컬 `ssh` 클라이언트가 필요하지 않습니다.

## 빠른 시작

1. 의존성을 설치합니다.

   ```bash
   uv sync
   ```

2. [config.example.yaml](config.example.yaml)을 `config.yaml`로 복사하고 서버, 명령, `api_key` 값을 수정합니다. `config.yaml`은 `.gitignore`에 포함되어 있습니다.

3. STDIO 전송으로 실행합니다.

   ```bash
   uv run contained_ssh_mcp --config config.yaml --transport stdio
   ```

4. Streamable HTTP 전송으로 실행하려면 `api_key`를 설정하고 `--transport http`를 지정합니다.

   ```bash
   uv run contained_ssh_mcp --config config.yaml --transport http
   ```

   기본 엔드포인트는 `http://127.0.0.1:8000/mcp`입니다.

실제 원격 명령을 실행하려면 대상 서버의 인증 수단(`password` 또는 `identity_file`)과 `known_hosts` 등록이 필요합니다. [SSH 준비](#ssh-준비)를 참고하세요.

## 컨테이너

`Containerfile`은 `uv.lock` 기준으로 의존성을 설치하고 비루트 사용자(`app`)로 서버를 실행합니다. `config.yaml`은 이미지에 포함되지 않으므로 런타임에 마운트합니다.

```bash
podman build -t contained_ssh_mcp .

# STDIO
podman run --rm -i \
  -v ./config.yaml:/app/config.yaml:ro \
  contained_ssh_mcp

# Streamable HTTP (config.yaml의 http.host를 "0.0.0.0"으로 설정)
podman run --rm -p 127.0.0.1:8000:8000 \
  -v ./config.yaml:/app/config.yaml:ro \
  contained_ssh_mcp --transport http
```

- 기본 `known_hosts` 경로는 설정 파일 디렉터리 기준 `known_hosts`, 즉 컨테이너의 `/app/known_hosts`입니다. 컨테이너를 다시 만들면 사라지므로 유지하려면 `config.yaml`에 `ssh.known_hosts: "/state/known_hosts"`를 지정하고 `-v contained_ssh_mcp:/state`를 추가하세요.
- `config.yaml`을 다른 경로에 마운트하면 `--config /config/config.yaml`처럼 전달해야 하며, `known_hosts` 기본 경로도 그 디렉터리(`/config`)가 됩니다. 읽기 전용 마운트에서는 `accept-new`가 host key를 기록하지 못하므로 `known_hosts`를 쓰기 가능한 경로로 지정하세요.

## 사용법

### 도구 호출

`commands`의 각 항목은 같은 이름의 MCP 도구가 됩니다. [config.example.yaml](config.example.yaml) 기준 도구와 인자는 다음과 같습니다.

| 도구 | 인자 예시 |
| --- | --- |
| `podman_ps` | `{"server": "server1"}` |
| `podman_inspect` | `{"server": "server1", "image_name": "app:latest"}` |
| `podman_logs` | `{"server": "server1", "container": "web-1"}` (`lines` 생략 시 `100`) |

`server` 값은 해당 명령에 허용된 alias 중 하나여야 합니다. 도구 스키마의 `server.enum`에는 허용된 alias만 나열됩니다.

성공한 원격 명령은 alias, 종료 코드, 출력을 텍스트로 반환합니다.

```text
server: server1
exit_code: 0
stdout:
CONTAINER ID  IMAGE  COMMAND  CREATED  STATUS  PORTS  NAMES
```

명령에 `outputSchema`가 정의된 경우 성공한 호출은 `structuredContent`도 함께 반환합니다. 항상 `server`, `exit_code`, `stdout`, `stderr`를 포함하며, `outputSchema`의 `properties`에 `data`가 있으면 `stdout`을 JSON으로 파싱해 `data`에 담습니다. `stdout`이 JSON이 아니고 스키마가 해당 결과에 `data`를 요구하지 않으면 `data`는 생략되며, 요구하면 `is_error: true`로 오류를 반환합니다.

원격 명령이 0이 아닌 종료 코드로 끝나도 실행 자체는 완료된 것으로 보고 `is_error`를 `false`로 두며 `exit_code`에 값을 담습니다. 다음 오류는 `is_error: true`로 반환됩니다.

- 존재하지 않는 도구 이름
- 허용되지 않은 서버 alias, 알 수 없는 인자, 누락된 필수 인자, 타입 또는 패턴 불일치
- SSH 실행 실패, SSH timeout

### Prompts 및 Resources

MCP Prompts와 Resources를 지원합니다. STDIO와 Streamable HTTP 모두에서 `prompts/list`, `prompts/get`, `resources/list`, `resources/read`를 사용할 수 있으며, Streamable HTTP에서는 다른 요청과 동일하게 Bearer 인증이 필요합니다.

| 종류 | 이름 또는 URI | 내용 |
| --- | --- | --- |
| Prompt | `usage_guide` | 서버 사용 방법, 주의사항, 등록된 도구 이름과 Description을 Markdown 표로 제공 |
| Resource | `contained-ssh-mcp://servers` | 현재 설정에 등록된 관리 대상 서버 alias 목록을 `{"servers": ["server1", ...]}` JSON으로 제공 |

- `usage_guide`의 도구 표는 `prompts/get` 시점에 실제 등록된 도구의 이름과 Description으로 생성됩니다.
- `contained-ssh-mcp://servers`는 읽기 전용이며 alias만 포함합니다. host, IP, 사용자, 포트, `password`, `identity_file`, `known_hosts`, `api_key` 등 인증정보와 연결 정보는 포함하지 않습니다.

### 로그

서버는 stderr로 로그를 출력합니다(STDIO 전송의 stdout은 MCP 프로토콜 전용). 로그 레벨은 `config.yaml`의 최상위 `log_level`로 설정합니다(기본값 `INFO`, `DEBUG`/`INFO`/`WARNING`/`ERROR`, 대소문자 무관).

```yaml
log_level: "INFO"
```

- `INFO`: 도구 호출 결과(서버 alias, 종료 코드), SSH 연결/명령 완료, 파라미터 검증 실패
- `DEBUG`: 수신한 도구 인자, 치환된 원격 명령, 연결 옵션(사용자/포트/인증 방식), AsyncSSH 상세 로그
- 비밀번호와 `api_key`는 로그에 남기지 않습니다.

### Streamable HTTP 인증

HTTP 엔드포인트는 `http://<http.host>:<http.port><http.path>`입니다. 모든 요청에 `Authorization: Bearer <api_key>` 헤더가 필요하며, 헤더가 없거나 값이 다르면 `401`과 `WWW-Authenticate: Bearer`를 반환합니다. STDIO 전송은 로컬 프로세스 신뢰 경계이므로 `api_key`를 사용하지 않습니다.

## 설정

### 예시

전체 예시는 [config.example.yaml](config.example.yaml)에 있습니다.

```yaml
api_key: "change-me-to-a-random-token"   # --transport http 에서 필수

http:
  host: "127.0.0.1"
  port: 8000
  path: "/mcp"

ssh:
  port: 22
  connect_timeout_seconds: 10
  command_timeout_seconds: 30
  strict_host_key_checking: "yes"

servers:
  server1: "192.0.2.10"
  server2:
    host: "192.0.2.11"
    user: "root"
    port: 2222

commands:
  podman_ps:
    command: "podman ps"
    servers: ["server1"]
  podman_inspect:
    command: "podman inspect {image_name}"
    parameters:
      image_name:
        type: "string"
        pattern: "[A-Za-z0-9_./:@%+=,-]+"
```

최상위, `servers`, `commands`, 명령 정의, `parameters`는 단일 키 매핑의 리스트 형태로도 작성할 수 있습니다.

### 최상위 및 HTTP

| 항목 | 기본값 | 필수 | 설명 |
| --- | --- | --- | --- |
| `api_key` | — | HTTP 시 Yes | Bearer 토큰. 공백·제어문자를 제외한 출력 가능한 ASCII |
| `log_level` | `INFO` | No | stderr 로그 레벨. `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `http.host` | `127.0.0.1` | No | Streamable HTTP 바인딩 주소 |
| `http.port` | `8000` | No | Streamable HTTP 포트 |
| `http.path` | `/mcp` | No | Streamable HTTP 엔드포인트 경로 |

### SSH

| 항목 | 기본값 | 필수 | 설명 |
| --- | --- | --- | --- |
| `ssh.user` | 로컬 사용자 이름 | No | 모든 서버에 적용할 기본 SSH 사용자 |
| `ssh.port` | `22` | No | 모든 서버에 적용할 기본 SSH 포트 |
| `ssh.identity_file` | — | No | 기본 키 파일 경로. 상대 경로는 설정 파일 디렉터리 기준, `~` 확장 지원 |
| `ssh.known_hosts` | `<설정 파일 디렉터리>/known_hosts` | No | known_hosts 경로. 상대 경로는 설정 파일 디렉터리 기준, `~` 확장 지원 |
| `ssh.connect_timeout_seconds` | `10` | No | SSH 연결 timeout |
| `ssh.command_timeout_seconds` | `30` | No | 명령 실행 timeout. 명령별 `timeout_seconds`로 재정의 가능 |
| `ssh.strict_host_key_checking` | `yes` | No | `yes` 또는 `accept-new` |

### servers

`servers`는 alias와 host를 매핑합니다. `alias: host` 축약형 또는 `alias: {host, user, port, identity_file, known_hosts, password}` 객체를 사용합니다.

- alias는 영문으로 시작하고 전체 길이가 1~64인 `[A-Za-z0-9_-]` 문자열만 허용합니다. IP 형태이거나 host와 같은 값은 사용할 수 없습니다.
- 같은 host를 여러 alias에 중복 지정할 수 없습니다.
- 서버별 `user`, `port`, `identity_file`, `known_hosts`는 `ssh` 기본값을 덮어씁니다.
- `password`를 지정하면 비밀번호 인증을 사용합니다. `identity_file`을 함께 지정하면 서버가 허용하는 방식이 선택됩니다. 비밀번호는 `config.yaml`에 평문으로 저장되므로 이 파일을 커밋하지 마세요.

### commands

| 항목 | 기본값 | 필수 | 설명 |
| --- | --- | --- | --- |
| `commands.<name>.command` | — | Yes | 원격에서 실행할 명령 템플릿. `{parameter}` 플레이스홀더 사용 |
| `commands.<name>.servers` | `[]` | No | 이 명령을 허용할 서버 alias 목록. 비어 있으면 전체 서버 |
| `commands.<name>.parameters` | `{}` | No | 파라미터 정의. `image_name: "string"` 축약형 또는 `{type, pattern, enum, default, description}` 객체 |
| `commands.<name>.description` | 명령 템플릿 기반 문구 | No | 도구 설명 |
| `commands.<name>.timeout_seconds` | `ssh.command_timeout_seconds` | No | 명령별 timeout |
| `commands.<name>.outputSchema` | — | No | 도구 출력 JSON Schema. 정의하면 `tools/list`에 `outputSchema`로 노출하고 성공한 `tools/call` 응답에 `structuredContent`를 포함 |

`commands.<name>`은 도구 이름이며 `[A-Za-z0-9._-]{1,128}`만 허용합니다. 정의한 모든 파라미터는 명령에서 사용해야 하고, 명령의 모든 플레이스홀더는 파라미터로 정의해야 합니다.

`outputSchema`는 `server`, `exit_code`, `stdout`, `stderr`와 선택적 `data`(stdout JSON 파싱 결과)를 기술하는 JSON Schema입니다. 예시는 [config.example.yaml](config.example.yaml)에 있습니다.

### parameters

| 타입 | 검증 | 치환 값 |
| --- | --- | --- |
| `string` | 문자열이며 `pattern`(기본 `[A-Za-z0-9_./:@%+=,-]+`) 전체 일치 | POSIX 셸 인용 |
| `int` | 정수(불리언 거부) | 정수 문자열 |
| `bool` | 불리언 | `true` / `false` |
| `enum` | 비어 있지 않은 `enum` 목록 중 하나 | POSIX 셸 인용 |

- `default`가 있으면 선택 파라미터, 없으면 필수 파라미터입니다. 기본값도 타입과 패턴 검증을 통과해야 합니다.
- `pattern`은 전체 문자열 일치(`fullmatch`)입니다.
- 명령 템플릿의 플레이스홀더는 따옴표로 감싸지 않습니다. 서버가 값을 자동으로 셸 인용합니다.

## 구조

```mermaid
flowchart TD
    Client[MCP 클라이언트] -->|STDIO| Server[SSHCommandServer]
    Client -->|"Streamable HTTP + Bearer"| Auth[BearerAuthMiddleware] --> Server
    Server -->|"alias, 검증된 원격 명령"| Executor[SSHExecutor]
    Executor -->|"AsyncSSH (password 또는 key)"| Remote[원격 서버]
    Remote -->|"stdout, stderr"| Executor
    Executor -->|"설정된 host를 alias로 치환"| Server
```

- `SSHCommandServer`는 설정에서 도구 스키마를 만들고, 인자 검증과 플레이스홀더 치환을 수행합니다. 설정에서 생성한 `usage_guide` Prompt와 관리 대상 서버 alias만 노출하는 `contained-ssh-mcp://servers` Resource도 함께 등록합니다.
- `SSHExecutor`는 AsyncSSH로 연결해 명령을 실행하며, 반환 텍스트에서 설정된 host를 alias로 치환합니다.
- `BearerAuthMiddleware`는 Streamable HTTP 앱의 모든 HTTP 요청에서 Bearer 토큰을 검사합니다.

## SSH 준비

- 인증은 서버별 `password`(비밀번호) 또는 `identity_file`(공개키)로 설정합니다. 비밀번호 인증은 서버가 `password` 또는 `keyboard-interactive` 인증을 허용해야 합니다.
- 비밀번호와 키 패스프레이즈는 대화형으로 입력받지 않습니다.
- 기본값 `strict_host_key_checking: "yes"`에서는 대상 서버의 host key가 `known_hosts`에 미리 등록되어 있어야 합니다. 처음 연결할 때 지문을 별도 채널로 확인한 뒤 등록하세요.
- 처음 연결에 한해 자동 등록이 필요하면 `ssh.strict_host_key_checking: "accept-new"`를 사용합니다. 등록된 뒤에는 host key가 바뀌면 연결을 거부합니다.
- `known_hosts`를 지정하지 않으면 `config.yaml`이 있는 디렉터리의 `known_hosts`를 사용합니다. 상대 경로로 지정한 `identity_file`, `known_hosts`도 설정 파일 디렉터리 기준으로 해석합니다.
- 로컬 `ssh` 실행 파일은 사용하지 않습니다. AsyncSSH 자체 기본 동작(`~/.ssh/config`, SSH agent, 기본 키 탐색)은 그대로 허용됩니다.

## 개발 및 테스트

```bash
uv sync
uv run pytest -q
```

테스트는 설정 검증, 파라미터 검증과 셸 인용, host 마스킹, SSH 연결 옵션 구성과 timeout, STDIO 및 Streamable HTTP 왕복, Prompts와 Resources 탐색·조회, `outputSchema` 노출과 `structuredContent` 반환을 다룹니다.

## 제한 사항

- 명령 timeout 시 SSH 연결을 닫지만 원격에서 실행 중인 프로세스는 계속 실행될 수 있습니다.
- 출력 마스킹은 YAML에 설정된 host 문자열만 alias로 치환합니다. `servers`에 hostname을 설정한 경우 원격 출력에 나타나는 실제 IP나 다른 형태의 주소는 마스킹되지 않습니다.
- 원격 셸은 POSIX 셸을 가정합니다(`shlex.quote` 적용).
- HTTP 전송은 TLS를 직접 제공하지 않습니다. 루프백(`127.0.0.1`) 바인딩 또는 TLS 종료 리버스 프록시 뒤에서 사용하세요.

## 라이선스

이 프로젝트는 [MIT License](LICENSE)를 따릅니다.
