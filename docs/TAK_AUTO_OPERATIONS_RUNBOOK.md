# TAK AUTO 운영 개시 및 장애 대응 체크리스트

작성일: 2026-11-19
대상: `tak-auto-trend-factory` (범용 트렌드 콘텐츠 MVP)

이 문서는 코드 테스트 통과와 실제 서비스 운영 준비를 구분한다. 체크박스는 운영자가 Render·SNS 계정에서 직접 확인한 경우에만 완료로 표시한다. 저장소 코드나 CI 결과만으로 배포·계정 연결·영속 저장·외부 게시가 완료됐다고 간주하지 않는다.

## 1. 배포 전 승인 게이트

- [ ] PR #3의 최신 head SHA와 변경 파일을 확인한다.
- 저장소 코드/CI 확인(운영 체크리스트 완료 아님, 2026-11-21): 코드 head `10ead2eef3fa8dbe31d5d54edd53b3810d7dcbe9`에서 TAK SCOUT [#44828115706](https://github.com/sopptak/tak-auto/actions/runs/44828115706), TAK AUTO trend content MVP [#44828115858](https://github.com/sopptak/tak-auto/actions/runs/44828115858), Python 전체 테스트 [#44828115909](https://github.com/sopptak/tak-auto/actions/runs/44828115909)가 모두 성공했다. 집중 테스트는 TAK AUTO 416개, TAK SCOUT 345개이며 전체 Python 2,261개 실행, 118개 skip, 실패 0이다. PR #3은 `feature/perplexity-research-provider`를 대상으로 하는 Draft/Open이며 미병합이고, 선행 PR #1은 `main`을 대상으로 하는 Draft/Open이다.
- [ ] PR의 base 브랜치와 병합 대상이 의도한 구조인지 검토한다. 현재 PR은 `feature/perplexity-research-provider`를 base로 하는 Draft이므로, main 배포용 PR로 오인하지 않는다.
- [ ] Render 계정 소유자가 새 서비스 생성 및 Starter 플랜·Persistent Disk 비용을 승인한다.
- [ ] 게시 기능은 계속 `TAK_AUTO_PUBLISHING_ENABLED=false`로 둔다.
- [ ] 실제 SNS 게시·성과 API 조회는 별도 운영 승인 전 실행하지 않는다.

## 2. Render 서비스 설정 확인

대상 서비스: `tak-auto-trend-factory`

예상 공개 주소(실제 발급·접속 상태는 Render에서 확인):
`https://tak-auto-trend-factory.onrender.com`

필수 환경변수:
- `TAK_WEB_USERNAME`
- `TAK_WEB_PASSWORD`
- `TAK_SCOUT_PERPLEXITY_API_KEY`
- `TAK_AUTO_DATA_DIR=/var/data/trend-factory`
- `TAK_AUTO_PUBLISHING_ENABLED=false`
- `TAK_AUTO_PUBLISHER=content_engine.trend_publishers:publish`

SNS 연결을 준비할 경우에만 추가:
- `TAK_AUTO_OAUTH_ENCRYPTION_KEY`
- `TAK_AUTO_MEDIA_SIGNING_KEY`
- YouTube, TikTok, Instagram, Facebook, Threads, Naver Login 앱별 client ID/secret
- `TAK_AUTO_PUBLIC_URL`은 실제 Render 서비스의 HTTPS URL과 일치시킨다.

보안:
- [ ] 비밀값은 Render Secret Environment Variable에만 입력한다.
- [ ] GitHub 저장소, 커밋, 로그, 화면 캡처, 채팅에 비밀값이 없는지 확인한다.
- [ ] Render 서비스가 Starter 플랜인지 확인한다.
- [ ] Render Settings의 Auto-Deploy가 Off인지 확인한다. On Commit이면 서비스에 연결된 브랜치의 push가 자동 배포를 시작할 수 있다([Render 안내](https://render.com/docs/blueprint-spec#autodeploytrigger)).
- [ ] Persistent Disk가 실제로 `/var/data/trend-factory`에 연결됐는지 확인한다.
- [ ] 데이터 경로와 mountPath가 정확히 일치하는지 확인한다.
- [ ] 서비스 인스턴스는 단일 인스턴스로 유지한다. 현재 JSON 대기열은 프로세스 내부 잠금이므로 다중 인스턴스 확장은 금지한다.
- 웹 폼 요청은 중복 Content-Length와 Transfer-Encoding을 거부하고, ASCII 숫자 Content-Length, 16KB 상한, 선언 길이만큼의 UTF-8 본문을 확인한 뒤 처리한다. MP4 업로드는 별도 경로에서 100MB 상한을 적용한다.
- Render Auto-Deploy의 실제 서비스 설정은 이 검증에서 열람하지 않았으므로, 배포 전에 서비스 소유자가 Off 상태를 확인해야 한다.

## 3. 배포 후 최소 검증

1. 브라우저에서 공개 HTTPS 주소에 접속한다.
2. Basic Auth가 설정된 계정만 대시보드에 접근할 수 있는지 확인한다.
3. `/health`를 확인한다. 정상 운영 준비 조건은 다음과 같다.
   - `status=ok`
   - `perplexity_configured=true`
   - `web_auth_configured=true`
   - `storage_persistent=true`
   - `storage_mode=persistent_disk`
   - 게시 비활성화 상태(`publishing_enabled=false`)
   - `ready=true`
4. 화면에서 최신 트렌드 조사를 실행한다.
5. 트렌드 1개를 선택해 블로그, 쇼츠 장면 구성, Threads 2개 등 콘텐츠 패키지를 생성한다.
6. 출처 링크를 직접 열어 발행일·주장·숫자를 대조한다.
7. 품질 점수와 출처 URL 검사 결과를 사실 검증 완료로 오인하지 않는다.
8. 서버 재시작 또는 재배포 후 트렌드·초안 데이터가 유지되는지 확인한다.
9. `/health`의 revision이 기대한 Render 커밋 SHA와 일치하는지 확인한다.

검증 중 하나라도 실패하면 외부 게시를 진행하지 않는다.

## 4. 콘텐츠 운영 승인 절차

각 콘텐츠에 대해 운영자는 다음을 확인한다.

- [ ] 독자 검색 의도에 직접 답하는가?
- [ ] 제목이 콘텐츠 본문과 일치하는가?
- [ ] 원문 출처가 실제 주장을 뒷받침하는가?
- [ ] 숫자·날짜·정책·법률·가격·통계는 원문에서 재확인했는가?
- [ ] 이미지·영상·음원·인용의 저작권 및 플랫폼 정책을 확인했는가?
- [ ] 개인정보·금융기관 내부정보가 포함되지 않았는가?
- [ ] 블로그, 쇼츠, Threads 각 채널의 문안이 채널 특성에 맞는가?
- [ ] MP4를 쓰는 경우 실제 영상의 자막·음성·화면이 승인된 대본과 일치하는가?
- [ ] 최종 승인자와 승인 시각을 기록했는가?

구조 품질 점수는 편집 보조 지표다. 사실 정확성, 검색 순위, 클릭률, 조회수, 수익을 보증하지 않는다.

## 5. 플랫폼별 게시 준비 조건

| 플랫폼 | 운영 전 확인 |
|---|---|
| Threads | OAuth 연결, `threads_content_publish` scope, 실제 계정 확인 |
| Facebook 페이지 | 선택한 페이지, Page access token, `pages_manage_posts` 및 페이지 작업 권한 |
| YouTube Shorts | OAuth refresh token, `youtube.upload`, 완성 MP4, 기본 비공개 업로드 확인 |
| Instagram Reels | 프로페셔널 계정, 게시 scope, 공개 HTTPS 미디어 URL, 컨테이너 FINISHED 확인 |
| TikTok | Direct Post 앱 심사, `video.publish`, 계정 허용 공개 범위, 완성 MP4 |
| 네이버 블로그 | 수동 게시. 자동 게시 기능이 제공된다고 안내하지 않는다. |

계정 연결 성공은 게시 가능 또는 게시 승인을 뜻하지 않는다. 게시 기능 전역 스위치는 별도 승인 전까지 false로 유지한다.

## 6. 게시 결과가 불확실할 때

대기열 상태가 `needs_review`이면 자동 재시도하지 않는다.

1. 해당 플랫폼 계정에서 실제 게시물 존재 여부를 확인한다.
2. 게시됐다면 외부 게시 ID를 확보해 운영자 확인 절차로 완료 이력을 기록한다.
3. 게시되지 않았음을 확인한 경우에만 운영자 이름과 확인 시각을 기록하고 재예약한다.
4. 게시 여부를 확인할 수 없으면 재시도하지 않고 작업을 보류한다.
5. 같은 콘텐츠가 중복 게시된 경우 게시 이력과 원인을 보존하고 수동 조치한다.

## 7. 장애 대응

### 서비스가 시작되지 않음
- Render deploy logs에서 Python import 오류, 누락 환경변수, 의존성 설치 실패를 확인한다.
- 비밀값 원문을 로그나 이슈에 복사하지 않는다.
- 마지막 정상 배포 SHA와 현재 SHA를 비교한다.

### `ready=false` 또는 `ephemeral_fallback`
- Persistent Disk가 실제 mount됐는지 확인한다.
- mountPath와 `TAK_AUTO_DATA_DIR`가 일치하는지 확인한다.
- 데이터 보존을 확인하기 전 콘텐츠·게시 작업을 운영하지 않는다.

### OAuth 연결 실패
- 개발자 앱의 제품 활성화, 앱 모드, 테스트 사용자/역할, 권한 승인, Redirect URI를 점검한다.
- 암호화 키가 기존 토큰 저장 당시의 키와 동일한지 확인한다.
- 키 교체 시 기존 암호화 토큰을 읽지 못할 수 있으므로 임의 교체하지 않는다.

### 미디어 등록 또는 재생 실패
- MP4 컨테이너, 파일 크기(최대 100MB), Persistent Disk 저장 여부를 확인한다.
- 서명 URL의 HTTPS 도메인, 서명 키, 만료 시각을 확인한다.
- 공개 미디어 URL은 승인된 영상에만 발급한다.

### 게시 실패 또는 중복 의심
- `TAK_AUTO_PUBLISHING_ENABLED`를 false로 유지하거나 즉시 false로 되돌린다.
- 대기열 상태, 플랫폼별 게시 이력, 원격 게시물 ID를 보존한다.
- `needs_review`는 실제 플랫폼 확인 전 재시도하지 않는다.

## 8. 백업·복구 및 확장 제한

### PostgreSQL 대기열 전환 리허설

- 게시 대기열과 게시 결과·운영자 확인 이력만 PostgreSQL에 저장할 수 있다. 기본값은 파일 저장이다. 미리보기, MP4, OAuth 토큰, 플랫폼별 로컬 이력에는 기존 영구 디스크와 암호화 백업이 계속 필요하다. 웹과 게시 작업자는 같은 저장 설정을 사용하고 서버는 단일 인스턴스로 운영한다.
- Supabase 연결은 서버 전용 PostgreSQL DSN과 인증서 검증을 사용한다. 직접 연결 또는 Session pooler를 사용한다. 필요한 경우 Supabase의 CA 인증서 파일 경로를 `TAK_AUTO_QUEUE_SSL_ROOT_CERT`에 지정한다. DSN과 비밀번호는 비밀 설정에 보관한다.
- 마이그레이션 `20261124013841_publishing_queue.sql`은 비공개 스키마에 빈 테이블과 RLS 정책을 만든다. 수파베이스 `tak-auto`에는 이 버전이 이미 적용됐다. DBA가 별도의 로그인에 `tak_auto_queue_importer`와 `tak_auto_queue_runtime` 역할을 각각 부여한다. 가져오기 로그인에는 읽기·최초 삽입 권한, 앱 로그인에는 읽기·갱신 권한이 있다. 앱에 관리자 비밀번호나 Data API 키를 사용하지 않는다.
- 전환 전 실제 게시를 끄고 모든 대기열 쓰기를 중단한 뒤, 암호화 백업과 대기열 JSON 복사본을 만든다. `processing` 상태가 남아 있으면 플랫폼 게시 여부를 먼저 확인한다.
  1. `python scripts/transfer_publishing_queue.py --source <대기열 복사본>`으로 파일을 검증한다. 기존 대기열이 없는 신규 설치는 `--empty`로 빈 상태를 명시한다.
  2. 승인된 전환에서만 가져오기용 비밀 설정 `TAK_AUTO_QUEUE_IMPORT_DSN`을 사용해 같은 명령에 `--apply`를 붙인다. 같은 자료의 반복 적용은 유지되고, 다른 데이터가 이미 들어 있으면 중단한다.
  3. 웹과 작업자에 `TAK_AUTO_QUEUE_BACKEND=postgres`와 런타임용 `TAK_AUTO_QUEUE_DSN`을 설정한다. `/health`에서 `queue_backend=postgres`, `queue_ready=true`, `publishing_enabled=false`를 확인하고 대시보드에서 대기열과 이력을 대조한다.
- 무료 Render에서는 `python scripts/check_trend_factory_deployment.py <HTTPS 서비스 주소> --queue-only --expect-revision <커밋 SHA> --timeout 60`으로 대기열 연결을 읽기 전용으로 점검한다. 이 모드는 웹 인증·조사 설정과 게시 비활성화도 요구한다. 무료 환경의 파일 저장소는 임시이며, 전체 환경 점검은 기존처럼 영구 디스크를 요구한다.
- 데이터베이스 연결 실패 시 파일 대기열로 자동 전환하지 않는다. 새 버전 확인을 통과해 처리 상태를 저장한 작업자만 플랫폼을 호출한다. 게시 후 저장이 실패해 처리 상태가 남은 경우 플랫폼에서 게시 여부를 직접 확인한 뒤 수동 확인 절차로 처리한다. 대기열 전체와 이력을 한 행에 저장하므로 대기열이 커질 때는 저장 크기와 지연을 점검한다.
- 파일 저장으로 복귀할 때도 게시를 끄고 모든 쓰기를 중단한다. `python scripts/transfer_publishing_queue.py --export <새 보호 경로의 JSON>`으로 최신 상태를 내보낸 뒤 검증한다. 기존 파일은 덮어쓰지 않으므로 각 복사본을 보관한 상태로 교체하고 웹과 작업자 설정을 함께 바꾼다. 내보낸 파일은 초안과 확인 이력을 포함하므로 보호 경로에 두고 장기 보관본은 암호화한다.
- PostgreSQL 사용 중 Render 디스크만 백업하면 DB 대기열은 포함되지 않는다. 같은 시점으로 복구하려면 웹과 작업자의 쓰기를 멈춘 뒤 대기열 내보내기와 디스크 복제본을 함께 보관한다. 운영 중 파일 대기열로 전환하거나 옛 JSON을 다시 넣기 전에 DB의 최신 게시 결과를 확인한다.
- 무료 Render에서 작업한 초안은 재배포 전에 로그인된 대시보드의 **초안 JSON 백업 내려받기**로 복사할 수 있다. 이 파일에는 저장된 초안과 수정 내역이 포함된다. 빈 대시보드에서는 **초안 복구**로 이 JSON을 다시 불러올 수 있다. 파일은 최대 16MiB이며 저장된 초안을 덮어쓰지 않는다. 대기열과 인증 설정은 각각 별도로 보관한다. 등록된 영상은 로그인한 대시보드에서 **등록한 MP4 백업**의 원본별 링크를 사용해 따로 내려받는다. 영상별 **검증 정보** JSON도 함께 보관한다. Windows에서는 `Get-FileHash -Algorithm SHA256 <MP4 경로>`로 내려받은 영상의 값을 확인하고 JSON의 `sha256`과 대조한다. `sha256_source`가 `upload`이면 업로드 당시 원본과 대조한 값이고, `current-file`이면 기존에 등록한 영상의 현재 파일을 기준으로 계산한 값이다. 다시 등록하면 새 자산 ID가 생기므로 기존 예약과의 연결을 확인한다.

- 현재 JSON 저장소는 영속 디스크가 있어도 외부 백업을 대체하지 않는다.
- `scripts/backup_trend_factory_data.py`로 로컬 데이터 디렉터리를 manifest/SHA-256 검증 ZIP으로 백업·검증·새 경로 복구할 수 있다. 운영 보관본은 반드시 암호화한다.
- 예시(운영 데이터를 직접 읽거나 Render에 접속하는 명령이 아니다):
  - `python scripts/backup_trend_factory_data.py create --source <정지된 데이터 복제본> --output <보호된 백업 경로>/tak-auto.takbak --encrypt`
  - `python scripts/backup_trend_factory_data.py verify --archive <보호된 백업 경로>/tak-auto.takbak`
  - `python scripts/backup_trend_factory_data.py restore --archive <보호된 백업 경로>/tak-auto.takbak --destination <새 복구 경로>`
- 생성·검증·복구 시 암호문구를 터미널에 직접 입력한다. 길고 추측하기 어려운 고유 암호문구를 사용하고, 16자 이상으로 설정하며 백업 파일과 다른 보안 장소에 보관한다. 암호문구를 잃으면 복구할 수 없다. 명령 인자·환경 변수·로그에 암호문구를 전달하지 않는다.
- 입력 중 EOF 또는 Ctrl+C로 취소하면 CLI가 종료 오류를 간결히 표시한다. 백업 생성은 암호문구 확인이 끝난 뒤 시작하므로 취소 시 새 아카이브가 만들어지지 않는다.
- 생성 명령에는 `--source`를 반드시 직접 지정해야 한다. 기본 운영 데이터 경로를 실수로 백업하지 않도록 자동 source 경로를 두지 않는다.
- 생성 시 CLI는 `--encrypt` 또는 명시적 예외인 `--allow-unencrypted` 중 하나를 요구한다. OAuth 토큰 파일·미디어를 포함할 수 있는 운영 데이터에는 평문 옵션을 사용하지 않는다.
- 암호화는 PBKDF2-HMAC-SHA256으로 키를 유도하고 AES-256-GCM으로 ZIP 출력을 바로 스트리밍 암호화한다. 생성 중 평문 ZIP 파일은 디스크에 만들지 않는다. 검증·복구 때는 인증 태그를 확인한 뒤 복호화 임시본을 ZIP으로 연다. 잘못된 암호문구나 변조된 아카이브는 거부된다.
- 검증·복구 중 복호화 임시본이 로컬 파일시스템에 잠시 만들어진다. POSIX에서는 권한을 소유자 전용으로 제한하지만, 강제 종료 시 잔존할 수 있고 삭제가 물리적 보안 삭제를 뜻하지 않는다. 임시파일이 놓이는 장치도 신뢰하고 여유 공간을 확보한다.
- 일관된 파일 집합을 위해 백업 중에는 해당 데이터 디렉터리에 쓰는 프로세스를 정지한다. 도구는 아카이브 검증 뒤 파일 목록 변경도 확인하지만, 마지막 확인 이후의 변경까지 막는 파일시스템 스냅샷/잠금은 제공하지 않는다. 서비스 중인 Render 디스크를 이 도구가 자동 스냅샷하지 않는다.
- ZIP 내부에는 암호화된 OAuth 토큰 파일, 게시 이력, 콘텐츠 및 업로드 MP4가 포함될 수 있다. 암호화된 `.takbak`을 접근 제한된 별도 보관 위치에 저장하고 채팅·저장소·공개 링크에 올리지 않는다.
- OAuth 복호화 키와 기타 환경변수 비밀값은 데이터 디렉터리에 포함되지 않는다. 키는 별도 비밀 관리 절차로 보관하고, 키를 잃으면 백업 안의 OAuth 토큰을 복호화할 수 없다.
- 생성은 기존 아카이브를 덮어쓰지 않으며, 검증은 경로 탈출·중복 경로·유형 불일치·크기/SHA 불일치를 거부하고 실제 파일 크기가 manifest 선언을 넘으면 즉시 읽기를 중단한다. 압축 해제된 manifest는 16MiB로 제한해 큰 manifest가 검증기 메모리를 소진하지 않도록 한다. 복구는 이미 존재하는 경로(끊어진 심볼릭 링크 포함)를 덮어쓰지 않으며, 압축 해제 전에 manifest 크기와 여유 공간을 비교하고 추출 도중에도 manifest 파일 크기를 강제한다. 최종 복구 디렉터리 이름 변경도 대상 없음 조건으로 원자 처리한다.
- 복구 리허설은 운영 데이터가 아닌 복제본과 새 대상 경로에서 수행하고, 파일 목록과 애플리케이션의 읽기 가능 여부를 확인한다. 이 도구의 테스트 통과는 Render 백업이 실제 존재한다는 뜻이 아니다.
- Render 디스크에서 복사본을 가져오고 보호된 외부 보관 위치에 정기 저장하는 실제 운영 절차는 서비스 생성 후 별도 승인·운영 설정이 필요하다.
- 현재 게시 대기열 및 일부 상태 저장은 단일 프로세스 잠금에 의존한다. 다중 인스턴스 또는 독립 worker를 여러 개 운영하지 않는다.
- 다중 인스턴스 전환 전 PostgreSQL 등 트랜잭션·원자적 작업 claim을 지원하는 공유 저장소로 이전하고 중복 게시 회귀 테스트를 추가한다.

## 9. 현재 확인 상태

2026-11-20 저장소 점검 시점:
- 검증 SHA `1e4b2fecc028ec5fdca2c98a08bacb83831e147b`: TAK SCOUT [#668 성공](https://github.com/sopptak/tak-auto/actions/runs/44625499818), TAK AUTO trend content MVP [#754 성공](https://github.com/sopptak/tak-auto/actions/runs/44625499764), Python 전체 [#644 성공](https://github.com/sopptak/tak-auto/actions/runs/44625499866)
- Windows 집중 회귀: CI 지정 22개 모듈, 356개 테스트 통과
- Windows 전체 회귀: 2,225개 실행, 2,221개 통과, 40개 환경상 skip, 4개 실패. 실패 4개는 저장소 외부 운영 아카이브 스냅샷이 기대한 9/18개 legacy 레코드 및 알려진 content_id와 로컬의 2/3개 레코드 스냅샷이 다른 데서 발생했다. 최신 Python CI 전체 테스트는 통과했다.
- Windows backup 집중 회귀: 26개 실행, 24개 통과, 2개 symlink 제약 skip
- PR #3: Draft / Open / 미병합
- Render 실제 서비스 생성·배포: 미확인
- SNS OAuth 실계정 연결: 미확인
- 외부 게시 기능: 비활성화 설정 유지
- 운영 데이터 백업·복구 리허설: 미확인

이 상태 표는 운영자가 실제로 확인한 결과에 따라 갱신한다. 최신 검증 SHA에 대한 Actions 링크는 위 1절에 기록한다.


## 2026-11-19 최신 저장소 점검

- 백업 검증기는 ZIP manifest의 압축 해제 크기를 16MiB로 제한하고 초과하면 내용을 읽기 전에 중단한다. 과대 압축 manifest에서 무제한 메모리 읽기가 일어나지 않는지 회귀 테스트를 추가했다.
- 복구 추출도 manifest의 선언 크기를 실시간 강제해 검증 후 ZIP 교체 경합에서 과대 파일이 디스크를 채우지 못하게 한다. 이 교체 경합 테스트를 포함한 백업 집중 테스트는 28개 중 26개 통과, 2개 Windows symlink 환경상 skip이다.
- 이전 코드/테스트 검증 SHA `4c9a8b85e1c8d444f0378a422527f8c9e4f996f1`에서 TAK SCOUT #646, TAK AUTO trend content MVP #732, Python 전체 #622 workflow가 모두 성공했다. Windows 전체 회귀는 2,203개 실행, 2,159개 통과, 44개 환경상 skip, 실패 0이다. 최신 추출 경합 변경에 대한 새 CI 결과는 해당 커밋에서 확인한다.
- `tests/test_web_deployment_security.py`의 starter 플랜 추가 단언은 10개 테스트 전체 통과로 확인했다. 이 문서 갱신/단언 변경 이후 새 PR CI는 별도로 확인한다.
- `tests/test_web_deployment_security.py`는 Render trend-factory의 `TAK_AUTO_DATA_DIR`와 Persistent Disk mount, `/health`, 1GB 디스크, starter 플랜, 외부 비밀 환경변수, 게시 비활성화 설정이 서로 맞는지 정적으로 확인한다. 이는 Blueprint 검증이며 실제 Render 서비스·디스크가 생성됐다는 뜻은 아니다.
- 영상 업로드는 Basic Auth + same-origin 확인 + `video/mp4` + 1~100MB 제한 + MP4 `ftyp` 컨테이너 시그니처 + 서명 URL + Range 응답으로 보호된다. `ftyp` 검사는 컨테이너 식별용 1차 검사이지 영상 전체 디코딩/재생 품질 검증은 아니다. 실제 업로드 후 플랫폼 사전 검증이 필요하다.
- 게시 승인 요청은 인증 및 same-origin 확인을 통과해야 하며, TikTok은 공개 범위를 필수로 지정한다. 네이버 블로그는 수동 게시만 지원한다.
- 게시 대기열은 작업 시작 전 `processing` 상태를 영속 저장하고, 불확실한 응답이나 장시간 중단은 `needs_review`로 전환해 자동 중복 게시를 막는다.
- 재시도 횟수 기록이 손상되었거나 모호한 작업도 `needs_review`로 격리하며 자동 게시와 재시도를 막는다. 운영자는 플랫폼 게시 여부를 확인하고 이력을 정리해야 한다.
- `processing` 또는 `needs_review` 작업은 거절 상태로 바꿀 수 없다. 게시 결과가 불확실한 작업은 먼저 플랫폼에서 게시 여부를 확인하고 확인 완료 또는 미게시 재시도 경로로만 정리한다.
- 각 수동 확인 결정은 대기열 항목의 `review_history`에 누적되며 대시보드의 펼침 영역에서 최근 20건까지 확인할 수 있다. 운영자, 결정, 시각과 가능한 경우 외부 게시 ID 또는 재시도 예약 시각을 표시한다.
- 현재 JSON 대기열 및 자산 인덱스의 동시성 제어는 단일 프로세스/인스턴스 기준이다. 다중 인스턴스 운영은 공유 DB 및 원자적 claim 구조로 이전하기 전까지 금지한다.
- 위 점검은 저장소 코드와 CI에 대한 검토다. Render 실제 배포, Persistent Disk 연결, 백업/복구, SNS 실계정 인증 및 게시 성공은 확인하지 않았다.


## 최신 게시 준비 UI 보완 — 2026-11-19

- 게시 플랫폼 선택은 실제 계정 연결 메타데이터와 실제 부여 scope를 기준으로 활성화한다.
- OAuth 대시보드 데이터는 액세스 토큰 원문을 전달하지 않는다. `access_token_configured`는 토큰이 암호화 저장소에 존재하는지만 나타내는 비밀값 없는 표시다.
- Threads는 `threads_content_publish`, Instagram은 `instagram_business_basic` 및 `instagram_business_content_publish`, YouTube Shorts는 `youtube.upload`와 refresh token, TikTok은 `video.publish`, Facebook은 페이지 게시 scope와 `CREATE_CONTENT` 또는 `MANAGE` 작업 권한을 요구한다.
- 만료 시각이 기록된 Meta/TikTok 토큰은 만료 여부를 검사해 게시 플랫폼 선택을 비활성화한다. YouTube는 refresh token 보유 여부로 액세스 토큰 갱신 가능성을 확인한다.
- 영상 플랫폼은 등록 MP4가 필요하며 Instagram Reels는 공개 HTTPS URL도 필요하다.
- 관련 회귀 테스트는 부여 scope 누락, 미디어 누락, 공개 URL 미설정, 만료 토큰, 토큰 존재 표시 누락을 포함한다.
- 최신 코드 SHA `d62ad49a48cea2a532e33beb2d6ca38dff676f20`에서 TAK AUTO MVP 및 TAK SCOUT 테스트는 성공했다. Python 전체 테스트는 완료 여부 미확정이며, 통과로 기록하지 않는다.


## 최신 Instagram 성과 수집 코드 검증 — 2026-11-19

- PR #3 head `0b467c252bee5b91622b48a52779a36886c66463` 기준 TAK AUTO trend content MVP, TAK SCOUT research, Python 전체 회귀(2,183 tests)가 모두 통과했다.
- Instagram Reels 조회는 `instagram_business_basic` 권한으로 `like_count`/`comments_count`만 가져온다. API가 제공하지 않은 값은 누락으로 유지하며 views를 추정하지 않는다. CLI 실제 호출은 `--confirm-live`로 보호된다.
- 이 확인은 코드/CI 점검이다. Instagram OAuth 실계정, 실제 API 응답, Render 배포 및 영구 디스크, 백업/복구 리허설, 외부 게시는 확인하지 않았다. 게시 비활성화 설정은 그대로 유지한다.


## 운영 백업 암호화 코드 검증 — 2026-11-19

- 백업 CLI는 source 경로를 명시해야 하며, 생성 시 암호화 또는 명시적 평문 선택을 요구한다. 운영 데이터에는 `--encrypt`를 사용한다.
- 암호화 생성은 ZIP 출력을 AES-GCM 암호화 writer에 바로 전달한다. 생성 중 평문 ZIP 파일은 만들지 않는다. 검증 및 복구는 임시 복호화 ZIP을 쓰고 인증 태그가 맞은 뒤에만 읽는다.
- 로컬 관련 테스트 결과는 최신 인수인계 문서의 집중 테스트 기록을 따른다. 평문·암호화 모드의 원본 변경 경합 거부, 복구 전 디스크 여유 공간 확인, 기존 경로(끊어진 symlink 및 사전 확인 뒤 생성된 빈 디렉터리 포함) 덮어쓰기 방지, 임시 파일 정리, 암호문구 입력 취소 시 안전 종료를 확인했다. Render 디스크에서 백업 복사·보관, 운영 데이터 복구 리허설은 미수행이다.
- 이 코드는 실제 외부 백업 서비스나 자동 보관 일정을 만들지 않는다. 운영자는 강한 암호문구를 백업과 별도 보안 위치에 보관해야 한다.




## 무료 템플릿 모드

TAK_AUTO_FREE_MODE=true로 실행하면 Perplexity 키가 없어도 주제·출처 URL·서로 다른 근거 세 가지를 입력해 템플릿 초안을 만들 수 있습니다. 이 모드에서는 트렌드 조사와 AI 수정 경로가 유료 API를 호출하지 않고 안내 오류로 끝납니다. 키가 설정돼 있어도 무료 모드 제한은 유지됩니다. 템플릿은 웹 조사나 사실 검증을 수행하지 않으므로 게시 전 운영자가 원문을 확인해야 합니다.

Windows 로컬 실행은 scripts\start_free_trend_factory.cmd를 사용합니다. 데이터는 data/free-trend-factory에 저장됩니다. Render 설정은 이 변경에서 바꾸지 않았습니다. 자동 게시도 계속 비활성 상태입니다.


## 승인 대기열 진단

웹 대시보드의 ‘게시 대기열 상태 진단’ 링크 또는 인증이 필요한 `/queue/diagnostics`와 `/queue/diagnostics.json` 경로에서 저장된 대기열의 형식, 승인 무결성, 예약 상태와 게시 이력을 읽기 전용으로 확인합니다. 보고서에는 원고 본문, 토큰, 파일 경로를 넣지 않습니다. 진단은 외부 계정의 실제 게시 결과나 Render 배포 상태까지 확인하지 않습니다.

### PostgreSQL 초안 저장으로 전환

기존 대시보드의 초안 JSON 백업을 먼저 내려받는다. 운영 변경 전에
`python scripts/run_trend_content_mvp.py --check-draft-backup <백업 JSON 경로>`로
복구 가능한지 검사하고 출력된 초안 수와 SHA-256을 기록한다. 검사 과정에서 초안 본문은 출력하지 않는다.
전환 후 같은 방식으로 새 백업을 검사해 초안 수를 대조한다.
승인된 운영 변경 시간에 게시 대기열 마이그레이션이 적용된 DB에
`20261125090000_content_drafts.sql`을 적용한다. 이 마이그레이션은 별도 비공개
테이블에 비어 있는 초안 목록을 만든다. 운영 서버에서 `TAK_AUTO_DRAFT_BACKEND=postgres`를
설정하면 기존 게시 대기열용 DSN 및 인증서 설정으로 초안을 저장한다.
초안을 생성하기 전에 대시보드에서 백업을 복구하고 초안 수와 검토 이력을 확인한다.
운영 점검 스크립트를 `--queue-only --require-postgres-drafts`로 실행해 초안 저장 연결을 확인한다.
전환 후 파일 방식으로 복귀해야 한다면 먼저 PostgreSQL 초안의 백업을 내려받아 보관한다.
미디어 파일과 트렌드 조사 결과는 별도 저장 경로를 사용한다.


### MP4 백업을 기존 자산 ID로 복구

대상 대시보드와 작업자를 멈추고 기존 대상 데이터 폴더를 확보한다. 영상과 **검증 정보**
JSON을 함께 준비하고, 대상 대시보드의 환경 설정을 불러온 상태에서 다음 명령을 영상마다
한 번씩 실행한다.

```text
python scripts/restore_media_backup.py --data-dir <대상 데이터 폴더> --manifest <검증 JSON> --video <원본 MP4>
```

복구 도구는 등록 시각, 자산 ID, SHA-256 검증 기준을 보존한다. 같은 파일을 다시 실행하면
기존 등록을 확인하고 종료한다. 대상에 같은 자산 ID로 다른 정보나 파일이 있으면
기존 자료를 보존하고 오류를 반환하므로 충돌 내용을 확인한다.
대시보드를 시작한 뒤 영상 목록과 기존 예약의 영상 연결을 확인한다.
