"""Public TAK AUTO service and policy pages."""
from html import escape

TERMS = (
    ("서비스와 이용 대상", """탁자동(TAK AUTO)은 운영자가 뉴스와 원고를 정리하고, 영상 한 편의 제목·설명·보낼 계정을 검토해 여러 플랫폼에 전달하도록 돕는 도구입니다. 사이트는 로그인한 운영자와 운영자가 접근을 허용한 사람을 대상으로 합니다."""),
    ("계정 연결과 게시 승인", """계정 연결은 해당 플랫폼의 인증·권한 동의 화면에서 진행합니다. 쇼츠 배포 화면은 선택한 계정, 영상, 게시 문구, 공개 범위를 전송 전에 보여줍니다. 운영자가 승인하면 선택한 플랫폼에만 작업을 요청합니다. 별도로 설정한 유튜브 예약 작업은 지정된 채널에 비공개 영상을 올립니다. TikTok으로 보낸 영상은 받은편지함 초안이며, 최종 게시는 이용자가 TikTok 앱에서 진행합니다."""),
    ("원고와 영상의 사용", """이용자는 자신이 올리거나 전달할 권한이 있는 영상·사진·음악·원고만 등록해야 합니다. 게시 전에는 사실관계, 원문 출처, 초상권·저작권, 플랫폼별 표시 의무와 공개 범위를 확인해 주세요. 자동 생성된 뉴스 요약과 제목은 원문 확인을 거쳐 사용할 수 있습니다."""),
    ("오류와 연결 해제", """플랫폼의 정책 변경, 권한 만료, 서버 점검으로 전송이나 예약 실행이 지연되거나 실패할 수 있습니다. 전송 결과가 불확실하면 플랫폼에서 게시물이나 초안을 먼저 확인하고 다시 시도해 주세요. 연결 해제와 예약 중지 이후에도 이미 전송된 영상이나 초안은 플랫폼 계정에서 직접 관리합니다."""),
    ("운영자와 적용일", """운영자는 탁지점장입니다. 문의는 sopptak@gmail.com으로 보내주세요. 이 약관은 2026년 12월 20일부터 적용합니다."""),
)

PRIVACY = (
    ("처리 목적과 정보", """사이트 접근 확인, 연결 계정 식별, 영상 검토와 전달, 전송 이력 확인을 위해 정보를 처리합니다. 연결 시 플랫폼이 제공하는 계정 ID와 표시명, 허용 권한, 인증 토큰, 만료 정보와 연결 시각이 포함됩니다. 원고, 영상, 제목, 설명과 플랫폼이 반환한 영상·게시물·초안 ID도 작업에 필요한 범위에서 사용합니다. SNS 비밀번호는 각 플랫폼 로그인 화면에서 입력합니다."""),
    ("저장과 보호", """SNS 인증 토큰은 서버에서 암호화해 저장합니다. 검토 화면은 운영 사이트 인증이 필요합니다. Threads와 Instagram의 승인된 영상은 플랫폼이 파일을 읽을 수 있도록 유효기간이 있는 영상 주소를 사용할 수 있습니다. 유튜브 예약 영상의 중복 방지와 전송 상태 확인을 위해 서버에 처리 기록을 남깁니다."""),
    ("플랫폼 및 서비스 제공업체", """연결할 때 해당 플랫폼과 인증 정보를 교환합니다. 전송이 승인되면 선택한 플랫폼으로 해당 영상과 작업에 필요한 문구를 보냅니다. TikTok 초안 전송에는 동영상 파일을 보내며, 설명 입력과 게시 확인은 TikTok 앱에서 진행합니다. 운영 환경에는 Render와 Supabase를 사용하며, 예약 실행에는 GitHub Actions를 사용합니다. Render는 웹 서비스 운영을, Supabase는 작업 기록 저장을, GitHub Actions는 예약 작업 실행을 지원합니다. 서비스 제공업체와 선택한 SNS의 인프라 위치에 따라 정보가 국외에서 처리될 수 있습니다. 처리 위치와 제공업체에 관한 문의는 아래 운영자 이메일로 접수합니다."""),
    ("보관과 삭제", """연결 해제 요청은 탁자동에 저장된 SNS 연결 정보를 제거하는 데 사용됩니다. 이미 플랫폼에 전달된 영상과 초안은 해당 플랫폼에서 관리합니다. 연결 인증 정보는 연결 해제 또는 연결 갱신 시 저장소에서 삭제하거나 교체합니다. 원고와 전송 기록은 작업 복구 및 중복 전송 방지에 필요한 동안 유지하고, 필요가 끝나거나 삭제 요청이 처리되면 관련 작업 기록을 삭제합니다. 등록 영상은 운영 저장소의 존속 기간에 따라 지워질 수 있습니다. 플랫폼으로 전송된 사본은 각 플랫폼의 설정과 정책에 따라 관리됩니다."""),
    ("정보주체 권리와 문의", """개인정보 관리 담당자는 탁지점장이며, sopptak@gmail.com으로 열람, 정정·삭제, 처리정지 및 동의 철회를 요청할 수 있습니다. 처리방침은 2026년 12월 20일부터 적용합니다."""),
)

ABOUT = (
    ("영상 한 편으로 게시 검토", "탁자동은 운영자가 뉴스와 원고를 정리하고 쇼츠를 만드는 도구입니다. 영상과 문구를 작성한 다음 선택한 플랫폼의 계정과 공개 범위를 검토할 수 있습니다."),
    ("플랫폼별 전달 방식", "YouTube는 비공개 업로드, Threads와 Instagram은 각 계정 설정에 따른 영상 게시를 지원합니다. TikTok은 승인한 영상을 받은편지함 초안으로 전달하며 최종 게시 여부는 TikTok에서 결정합니다."),
    ("서비스 문의", "운영자 탁지점장 · sopptak@gmail.com"),
)

PAGES = {
    "/app-info": ("탁자동 소개", ABOUT),
    "/terms": ("이용약관", TERMS),
    "/privacy": ("개인정보 처리방침", PRIVACY),
}

POLICY_LINKS = '<nav aria-label="정책"><a href="/terms">이용약관</a> · <a href="/privacy">개인정보 처리방침</a></nav>'


def policy_page(path: str) -> str:
    title, sections = PAGES[path]
    content = "".join(f"<section><h2>{escape(heading)}</h2><p>{escape(text)}</p></section>"
                      for heading, text in sections)
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)} | 탁자동</title>
<style>
:root{{color:#172923;background:#f4f7f5;font:16px/1.7 system-ui}}
body{{margin:0}}main{{padding:28px 20px 56px;max-width:700px;margin:auto}}
a{{color:#145740}}h1{{line-height:1.3}}h2{{font-size:1.1rem;margin:0}}
aside,section{{padding:16px 18px;border:1px solid #cedcd4;border-radius:10px;background:white;margin:16px 0}}
aside{{background:#e5f0e9}}p{{margin:6px 0 0}}nav{{margin:16px 0}}
</style></head><body><main>
<a href="/shorts-distribution">쇼츠 배포 검토로 돌아가기</a>
<h1>{escape(title)}</h1>
{POLICY_LINKS}
{content}</main></body></html>"""
