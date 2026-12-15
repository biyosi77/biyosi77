## 거래량 열 (2026-11-10 수정)
밸류에이션 시트의 종목코드 바로 오른쪽에 당일 KRX 정규장 거래량을 주 단위로 표시합니다.
당일에는 날짜가 확인된 KIS KRX(J) 15:30 분봉과 당일시간대별체결 API를 함께 사용합니다. 체결 조회는 15:31:00을 입력하되 15:30분까지의 행만 받습니다. 2026-11-10 실제 응답에서 종가 동시호가가 15:30:05 또는 15:30:19에 기록돼 15:30:00 요청으로는 누락되는 것을 확인했습니다.
종가 체결의 누적 거래량에서 직전 누적 거래량을 뺀 값이 15:30 분봉 체결량과 정확하게 일치해야 채택합니다. 종가 가격도 같아야 합니다. 종가 분봉 체결량이 0인 경우에는 종가와 가격이 같은 마지막 정규장 체결을 사용하며 실제 시각을 남깁니다. 시각 없는 output1 요약 누적량과 일봉 누적량을 대체값으로 쓰지 않습니다.
기존 코드는 요약 현재가가 종가와 같은 경우에만 거래량을 채택했지만, 가격 일치만으로 누적량의 시점을 보증할 수 없었습니다. 11월 10일 보고서에서 121/133종목이 누락됐고, 나머지 12종목의 거래량도 정규장 마감 누적량으로 검증된 값이 아니었습니다. KRX 당일 데이터는 진단 당시에도 미게시 상태였습니다.
당일 호출은 종목당 체결 조회 1회를 추가하고, 당일 KRX 보완 조회 2회는 제거했습니다. 거래량만 없다고 전체 종목을 재호출하지 않습니다. 인증·호출 제한 오류에서는 수집을 중단합니다.
과거 거래일 재실행에서는 KRX 일별 가격은 사용하되, 15:30 누적 거래량을 검증할 수 없으면 거래량은 미확인으로 표시합니다. 일별 총거래량을 정규장 마감 누적량으로 바꾸어 표시하지 않습니다.
원자료 BB열에 거래량, BI~BM열에 출처·기준시각·조회시각·예외 사유·분봉 대사 근거를 보관합니다. 전송 문구와 실행 로그에 거래량 미확인 종목 수와 사유를 기록합니다.
[KIS 공식 당일시간대별체결 API](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_time_itemconclusion/inquire_time_itemconclusion.py)

## 2026–2028 확장 보고서 (2026-11-05 적용)
정기 close 보고서는 승인된 valuation_2026_2028.xlsx 서식을 사용합니다.
당일 15:30 KRX(J) 종가, 직전 KRX 거래일 종가, 등락률과 26/27/28E 순이익·영업이익·연간 YoY·PER·POR·ROE를 종목코드로 결합합니다.
실행마다 wcomp.fnguide.com의 종목별 컨센서스 페이지에서 화면의 연간 표를 읽습니다. ROE는 이익 전망치가 확인된 종목의 FnGuide Snapshot 연간 표에서 조회합니다. 조회한 값·시각·출처·예외를 원자료에 남깁니다. 과거 거래일로 다시 실행하면 가격 기준일은 그 거래일이고 컨센서스는 재실행 시점 조회값입니다.
영업이익과 별도 당기순이익 YoY는 같은 결산월·회계 기준의 FnGuide 공개값을 사용합니다. 공개값이 없으면 확인 가능한 연간 이익으로 재계산합니다. 연결 순이익과 PER에는 지배주주순이익을 사용하고, 전체 당기순이익 공개 YoY는 대사표에서 구분합니다.
YoY 대사 시트는 본표의 셀을 연결해 표시하며, 전기·당기 이익의 독립 재계산과 FnGuide 공개값을 별도 열에 보여줍니다. 값이 없으면 미확인으로 남깁니다.

### 컨센서스 시계열 추이

GitHub Actions는 국내 밸류에이션 전 종목을 대상으로 각 종목의 FnGuide 기본 연간 결산기를 조회합니다. 종목별 결과를 같은 거래일의 **컨센서스 시계열** 시트에 기록합니다. 로컬에서는 `--consensus-trend-codes`에 `all` 또는 `005930,000660` 같은 종목코드 목록을, `--consensus-trend-period`에 `2026-12` 같은 연간 결산기를 지정할 수 있습니다.

FnGuide 컨센서스 화면의 현재, 1개월 전, 3개월 전, 6개월 전, 1년 전 값을 읽습니다. 결산기, 연결·별도 기준, FnGuide 표 기준일, 실제 조회시각, 출처 URL을 함께 남깁니다. 차이는 현재값에서 비교값을 빼고, 변화율은 비교값이 양수이고 현재값이 0 이상일 때 산출합니다. 시계열의 당기순이익과 본표에서 사용하는 연결 지배주주순이익은 각 출처의 정의를 따릅니다. [FnGuide 컨센서스 이용안내](https://kwcomp.fnguide.com/Help/Guide)

밸류에이션 본표 AJ열의 **컨센서스 변화**는 시계열 시트에 기록한 결산기의 영업이익 전망을 1개월 전과 비교한 값입니다. 엑셀에서 문구를 클릭하면 해당 종목의 영업이익 상세 행을 엽니다. 변화율이 비어 있는 종목은 `컨센서스 변화 미확인`으로 표시하고, 링크에서 상세 값이나 조회 상태를 확인할 수 있습니다. AH열(영업이익 YoY 델타)과 AI열(순이익 YoY 델타)은 각각 27E YoY에서 26E YoY를 뺀 값(`%p`)을 표시하며, 흑자전환·적자전환·적자지속·손익분기 문구는 정수 1로 치환하지 않고 해당 연도와 문구를 보존합니다.

밸류에이션 본표 탭은 노란색, 시계열 탭은 연두색입니다. 시계열 시트는 J5 기준으로 틀을 고정하며 I열의 현재값과 R열의 1개월 변화율을 노란색으로 강조합니다. Q~T열은 순서대로 3개월, 1개월, 6개월, 1년 전 대비 변화율이며 소수점 두 자리로 표시합니다.

기본 결산기는 기존 연간 페이지 응답을 재사용합니다. 다른 결산기는 화면이 지원하는 범위에서 대상 종목당 한 번 추가 조회합니다. FnGuide 표의 기준일은 보고서 날짜와 다를 수 있습니다. 당시 시계열로 오인하지 않도록 과거 거래일의 재처리에서는 시계열 시트를 생략합니다.

시계열이 포함된 GitHub 예약 엑셀은 확인된 개인 텔레그램 대화로 보냅니다. 공개 artifact에는 기본 밸류에이션 엑셀과 실행 기록을 저장합니다. 로컬에서 검증할 때는 `python -m valuation.run --dry-run --consensus-trend-codes 005930 --consensus-trend-period 2026-12`를 사용합니다.
테스트 전송은 별도 전송키로 기록해 이미 전송된 오늘의 정상 보고서와 충돌하지 않습니다.
전송 문구에 [테스트]를 표시합니다.

### Google Drive와 Notion 자동 보관

정상 종가 실행에서 검증한 엑셀 원본을 텔레그램 단계 이후 두 곳에 보관합니다. Google Drive의 내 드라이브에 전용 폴더를 만들고, Notion의 거래일별 행에 엑셀을 직접 첨부합니다. Drive 업로드도 성공하면 해당 파일 링크를 Notion에 기록합니다. 두 업로드는 각각 시도하며 실패는 Actions의 보관 단계에 기록됩니다. 종가 자료가 검증됐으면 텔레그램 단계 실패 후에도 보관을 시도합니다. 테스트 전송, dry-run, 휴장일, 종가 검증 실패에서는 보관을 건너뜁니다.

본인 계정만 사용하는 장기 운영에는 **Google 개인 모드**를 사용합니다. 개인 모드에는 외부 테스트 모드의 7일 만료가 적용되지 않습니다. 새 개인 모드 프로젝트에서 Drive API를 사용 설정하고, 데스크톱 OAuth 클라이언트에서 로컬 루프백과 PKCE로 `drive.file` 범위에 동의해 refresh token을 얻습니다. `VALUATION_GOOGLE_OAUTH` 형식은 아래와 같습니다. Google 권한을 직접 철회하는 등 토큰이 만료되면 다시 발급해 이 Secret을 교체합니다. [Google 개인 모드 안내](https://support.google.com/cloud/answer/15544987?hl=en#personal_mode) · [데스크톱 인증 안내](https://developers.google.com/identity/protocols/oauth2/native-app)

외부 앱으로 시험 연결하는 경우에는 다음 절차를 사용할 수 있습니다. Notion 연결과 GitHub 등록은 두 방식에서 공통입니다.

1. Google Cloud에서 **Google Drive API**를 사용 설정합니다. Google Auth Platform에서 OAuth 앱을 구성하고 **웹 애플리케이션** 유형의 클라이언트를 만듭니다. 승인된 리디렉션 URI에 `https://developers.google.com/oauthplayground`를 등록합니다.
2. [Google OAuth Playground](https://developers.google.com/oauthplayground/) 설정에서 **Use your own OAuth credentials**를 선택하고 만든 클라이언트 ID와 Secret을 입력합니다. 범위 입력란에 `https://www.googleapis.com/auth/drive.file`을 입력해 보관할 Google 계정으로 인증한 뒤 **Exchange authorization code for tokens**를 누릅니다. refresh token을 사용합니다. 외부 OAuth 앱을 테스트 상태로 두면 이 범위의 refresh token은 7일 후 만료되므로 계속 운영하려면 앱의 게시 상태를 확인합니다. [Google 인증 문서](https://developers.google.com/identity/protocols/oauth2#expiration)
3. [Notion 연결 관리](https://www.notion.so/my-integrations)에서 내부 연결을 만들고 콘텐츠 읽기·삽입·수정 권한을 부여합니다. 비공개 보관함의 **⋯ → 연결**에서 이 연결을 추가합니다. DB는 제목 `보고서`, 날짜 `거래일`, 파일 `엑셀 원본`, URL `Google Drive`, 텍스트 `파일 지문` 속성을 사용합니다. 연결 토큰과 DB의 데이터 소스 ID를 준비합니다. [Notion 연결 안내](https://developers.notion.com/guides/get-started/create-a-notion-integration)
4. [GitHub Actions Secrets](https://github.com/biyosi77/biyosi77/settings/secrets/actions)에 `VALUATION_GOOGLE_OAUTH`, `VALUATION_NOTION_TOKEN`, `VALUATION_NOTION_DATA_SOURCE_ID`를 등록합니다. 첫 번째 값에는 아래 세 필드를 가진 JSON을 입력합니다. 값은 GitHub Secret 입력 화면에서만 다룹니다.

```json
{"client_id":"...", "client_secret":"...", "refresh_token":"..."}
```

5. [GitHub Actions Variables](https://github.com/biyosi77/biyosi77/settings/variables/actions)에서 `VALUATION_ARCHIVE_ENABLED`를 `true`로 설정합니다. 다음 정상 실행의 **Archive the validated report in Drive and Notion** 단계와 두 보관처에서 파일명 및 거래일을 확인합니다.

원본 보관은 최대 5 MiB의 엑셀 파일을 지원합니다. 같은 거래일과 같은 파일은 재실행해도 파일이나 행을 추가하지 않습니다. 이미 저장된 날짜에 바이트가 다른 파일을 넣으면 해당 보관처에서 충돌을 표시합니다. 보관만 재시도할 때는 텔레그램에서 받은 당일 엑셀 원본과 위 세 환경변수를 사용해 `python -m valuation.archive --file "파일경로"`를 실행합니다. 이 명령은 주가나 컨센서스를 다시 조회하지 않습니다.

# 2027 국내주식 밸류에이션 자동화

## 당일 종가 운영

평일 **20:00 KST부터** Google Apps Script가 `workflow_dispatch`로 기본 실행을 요청합니다. GitHub Actions의 **20:30 KST(11:30 UTC)** 복구는 같은 코드를 사용하고 전송 원장을 확인합니다. 작업 제한은 25분입니다. 보고서는 **당일 KRX 정규장 15:30 종가**로 만들고 `@Biyosi_bot`과의 1:1 대화로 보냅니다.

Apps Script는 요청 시 거래일을 지정합니다. GitHub 당일 복구 예약은 지연되어 다음 날 20:30 전에 시작하면 전날 종가만 복구합니다. 토요일에 시작한 당일 복구 예약은 금요일을 확인합니다. 휴장일에는 엑셀 생성과 전송을 건너뜁니다. 이전 날짜를 조회할 때는 KRX 확정 일별매매정보를 사용합니다.

자정부터 오전 8시 전까지 시작한 지연 실행은 KRX 조회를 보류합니다. 복구 워크플로는 **화~토 08:37 KST(월~금 23:37 UTC)** 에도 바로 전날 한 회차의 전송 기록을 확인합니다. 기록이 없는 경우에만 KRX 자료를 조회하므로 금요일 누락분은 토요일 아침에 복구할 수 있습니다. 주말 너머의 날짜까지 자동으로 소급하지 않습니다. 더 오래된 거래일을 재작업하려면 수동 실행에서 날짜를 지정합니다.

KRX Open API의 당일 일별매매정보는 2026-10-30 23:18 KST에도 비어 있었으므로, 당일 가격은 한국투자증권(KIS)의 `J`(KRX) 시장 **정확한 15:30 분봉**으로 확인합니다. 대상 날짜의 `stck_cntg_hour=153000`과 가격을 요구하며, 상장주식 수는 KIS 현재가 응답의 `lstn_stcn`만 사용합니다. 현재가 응답의 가격은 사용하지 않습니다. 2026-10-30 삼성전자에서 KIS 일봉 가격은 220,500원으로 KRX 정규장 확정 종가 225,000원과 달랐고, KIS 15:30 분봉은 225,000원으로 일치했습니다. 따라서 KIS 일봉 `stck_clpr`, NXT, 통합 시세, 시간외, 전일 가격을 대체값으로 사용하지 않습니다. 과거 날짜 재작업 및 직전 거래일 종가는 `VALUATION_HISTORICAL_SOURCE` 설정(기본 `auto`: KRX 코스피·코스닥 일별매매정보 우선 → `DATA_GO_KR_API_KEY`가 설정된 경우 공공데이터포털 `금융위원회_주식시세정보` 일괄 조회 폴백 → KIS 과거 `J` 15:30 분봉 폴백 순, 또는 `data_go_kr` · `kis` · `krx` 단독 지정)을 따릅니다.

2026-10-30 자료의 과거 분봉으로 당시 전체 133종목을 대조했습니다. 15:30 분봉이 확인된 132종목의 가격은 모두 KRX 확정 종가와 일치했습니다. `172670`은 정확한 15:30 분봉이 없어 미확인 처리 대상이었습니다.

[한국투자증권 공식 분봉 API 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_time_itemchartprice/inquire_time_itemchartprice.py) · [KIS 시장 코드 설명](https://github.com/koreainvestment/open-trading-api/blob/main/MCP/Kis%20Trading%20MCP/configs/domestic_stock.json) · [GitHub 예약 문법과 시간대](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule)

### 20시 Apps Script 실행 요청 설정

1. [Apps Script](https://script.google.com/home)에서 본인만 편집할 수 있는 프로젝트에 [Code.gs](apps_script/Code.gs)와 [appsscript.json](apps_script/appsscript.json)을 저장합니다.
2. [GitHub 세분화된 토큰](https://github.com/settings/personal-access-tokens/new)을 이 저장소로 제한해 만들고 저장소 권한의 **Actions: Read and write**를 선택합니다. Apps Script **프로젝트 설정 → 스크립트 속성**에서 `VALUATION_GITHUB_TOKEN`으로 등록합니다. KIS, KRX, 텔레그램 토큰은 기존 GitHub Secrets에서 사용합니다.
3. 편집기에서 `checkValuationConnection`을 실행해 GitHub 워크플로 조회를 확인하고, `installValuationTrigger`를 한 번 실행해 트리거를 등록합니다. 첫 실행의 Google 권한 확인은 계정 소유자가 진행합니다.

트리거는 5분 간격으로 동작하며, 평일 **20:00 이상 20:30 미만 KST**에만 GitHub에 접근합니다. 전송 원장이 있거나 기본·복구 워크플로가 진행 중이면 실행을 요청하지 않습니다. POST 응답이 유실돼 GitHub 접수 여부가 불명확한 경우에는 중복 방지를 위해 당일 재요청하지 않으며, GitHub가 명확한 일시 오류(HTTP 429·5xx)를 반환해 요청이 접수되지 않은 경우에만 당일 잠금(`VALUATION_LAST_DISPATCH_DATE`)을 해제해 다음 5분 트리거에서 재시도합니다. 수동으로 당일 잠금을 초기화해야 할 때는 편집기에서 `clearValuationDispatchLock`을 실행할 수 있고, `Code.gs`를 수정한 뒤에는 반드시 Google Apps Script 편집기에도 동일하게 복사·저장해야 실제 트리거에 반영됩니다. 당일·다음 날 재시도는 GitHub 복구 워크플로가 담당합니다. Apps Script에서 실행 요청을 접수해도 실제 시작은 GitHub 러너 상태에 따라 달라집니다. [Apps Script 시간 트리거](https://developers.google.com/apps-script/reference/script/clock-trigger-builder#everyMinutes(Integer)) · [GitHub 실행 요청 API](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)

## 조회 및 실패 처리

1. `YYYYMMDD_close` 전송 기록에 `sent`, `sending`, `market_closed`가 있으면 시세 API 호출 전에 종료합니다.
2. 당일에는 KIS 휴장일 API를 한 번 확인합니다. 거래일이면 대표 종목 한 개의 당일 KRX 15:30 분봉과 상장주식 수를 확인합니다. 자료가 아직 없으면 20:45 KST를 넘기지 않는 범위에서 5분 간격으로 그 종목만 최대 두 번 더 조회합니다.
3. 대표 종목이 확인되면 나머지 종목의 15:30 분봉, 상장주식 수, 종가 시점 누적 거래량을 각각 조회합니다. 종목 간 0.2초 간격을 두며 한 실행의 토큰을 재사용합니다. 재조회는 가능한 시간 안에서 누락 종목에만 한 번 적용합니다.
4. 당일 날짜·KRX 시장·정확한 15:30 시각·가격·상장주식 수를 검증합니다. 일부 종목만 실패하면 해당 값과 시가총액·PER·POR을 `미확인`/`미산출`로 두고 메시지에 부분 누락을 표시합니다. 전체 실패나 파일 검증 실패면 정상 보고서를 보내지 않고 실패 알림을 보냅니다. HTTP 429·인증 오류는 수집을 중단하고 반복 요청하지 않습니다.
5. 종목코드로 시세와 컨센서스를 연결해 승인된 서식을 유지하고, 생성 후 코드·날짜·가격·출처·계산 결과를 다시 검증합니다. 이익 추정치가 없는 종목은 가격 확인에 성공해도 PER/POR이 미산출일 수 있습니다.

전송 목표 시각은 **21:00 KST**이며 이후 전송에는 `[지연 전송]`을 표시합니다. **Actions → 실행 → Summary**에서 예약 시각, 러너와 보고서 코드 시작 시각, 종가·컨센서스·엑셀 검증, Telegram 응답, Drive와 Notion 보관을 각각 확인할 수 있습니다. `run.json`에는 예약 지연과 목표 시각 준수 여부가, `archive.json`에는 두 보관처의 결과와 처리 시각이 기록됩니다.

기본 실행은 Apps Script가 요청하고 복구 예약은 GitHub 스케줄러가 요청합니다. 워크플로와 러너는 GitHub Actions에서 동작합니다. 실행이 지연되면 [Actions 실행 목록](https://github.com/biyosi77/biyosi77/actions/workflows/valuation.yml)과 전송 대장을 확인합니다. [GitHub 예약 지연 안내](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## 수동 실행과 중복 방지

Actions → **KRX 2027 valuation** → **Run workflow**에서 `trade_date`를 `YYYY-MM-DD`로 지정할 수 있습니다. 기본값 `dry_run=true`는 파일 생성·검증만 합니다. 실제 전송은 `dry_run=false`로 바꾸세요. 테스트 전송은 `test_send=true`로 표시합니다. 이미 보냈거나 전송 결과가 불확실한 회차는 Telegram 1:1 대화와 전송 기록을 확인한 뒤 `resend=true`로 명시적으로 재전송할 수 있습니다.

모든 회차는 `krx-valuation-delivery` 그룹에서 직렬 실행됩니다. `valuation-delivery-ledger` 브랜치의 `valuation-sends/YYYYMMDD_close.json`에 전송 전 `sending`, Telegram 응답 후 메시지 ID와 `sent`를 기록합니다. 문서 전송 응답이 유실되면 자동 재전송하지 않습니다.

기본 `valuation_YYYYMMDD_close.xlsx`, 실행 로그 `run.json`, 생성된 경우 보관 로그 `archive.json`은 Actions artifact에 저장됩니다. 시계열이 포함된 전체 원본은 개인 텔레그램과 비공개 보관처에 저장합니다. 기본 보존기간은 **30일**, 저장소 Variable `VALUATION_ARTIFACT_DAYS`로 조정 가능하며 GitHub 허용 범위는 **1~90일**입니다. 저장소 Secret `KIS_APP_KEY`, `KIS_APP_SECRET`, `KRX_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OVERSEAS_CHAT_ID`가 필요합니다. 마지막 Secret은 이름에 `OVERSEAS`가 들어 있지만 국내·해외 보고서에 같은 개인 대화 ID를 사용합니다. 봇과의 1:1 대화를 한 번 시작하면 국내 보고서와 실패 알림을 이 대화에서 받습니다.

## 테스트

```sh
pip install -r valuation/requirements.txt
python -m pytest valuation/tests -q
node --test valuation/apps_script/dispatch.test.cjs
```

테스트는 당일 시점 선택, 휴장, 날짜·시장 검증, 누락 처리, 종목 매핑·계산, 중복 전송 방지와 Apps Script의 요청 조건을 확인합니다. 기본 수동 실행에서는 Python 테스트를 실행하고, Apps Script와 복구 예약에서는 보고서 작업을 바로 수행합니다.


## 종목 목록 확장 (2026-11-16)
운영 대상은 149종목입니다. 요청한 17종목 중 OCI홀딩스는 기존 목록에 있어 유지하고 16종목을 추가했습니다.
추가 종목: 삼성SDI, LG에너지솔루션, 엘앤에프, 에코프로, 에코프로비엠, 대한광통신, 오이솔루션, 효성중공업, HD현대일렉트릭, 산일전기, LS ELECTRIC, 일진전기, 가온전선, 대한전선, 대원전선, 한솔테크닉스.
종목명·코드는 additions_20261116.json의 네이버 증권 출처로 확인했습니다. 기존 133종목 템플릿은 보존하고 valuation_universe_149.xlsx를 운영 입력으로 사용합니다.
재생성: python -m valuation.template.expand_20261116
원자료의 신규 이익·가격을 임의로 채우지 않으며, 매 실행 시 기존 KIS/KRX 및 FnGuide 조회 경로를 적용합니다. 미확인 값은 기존 정책에 따라 표시합니다. 본표·원자료·894개 YoY 대사 항목과 조건부 서식은 대상 수에 맞춰 확장합니다.

## 승인된 기준일 수익률 및 YoY 델타 (2026-11-23 / 2026-12-15 반영)
예약 보고서 오른쪽 AD~AI열에 다음 수익률과 YoY 델타를 표시합니다.
- AD: 2026/7/30 → 8/28
- AE: 2026/7/30 → 10/6
- AF: 2026/10/6 → 실행일 종가
- AG: 2026/7/30 → 실행일 종가
- AH: 영업이익 YoY 델타 (`27E 영익 YoY − 26E 영익 YoY`, %p)
- AI: 순이익 YoY 델타 (`27E 순익 YoY − 26E 순익 YoY`, %p)

AD~AG는 모두 종료일 종가 / 시작일 종가 − 1로 계산하는 비수정 가격수익률이며 MDD가 아닙니다.
고정 기준일(7/30, 8/28, 10/6)과 `approved_return_closes_2026.json`의 원자료 BN~BQ(4개 고정 기준 종가)는 그대로 보존하고, AF·AG의 종료 가격은 당일 보고서 종가(`원자료!I`)를 사용합니다. 배당 재투자·분할 조정 수익률은 아닙니다.
검증된 KRX 일별매매정보의 4개 날짜 × 149종목 종가를 approved_return_closes_2026.json에 저장해 재사용합니다.
반복 실행 시 같은 과거 가격 API를 다시 호출하지 않습니다. 원자료 BN~BQ에 기준 종가, BR~BU에 출처·최초 조회시각·기준·예외를 남깁니다.
본표의 수식과 캐시 결과를 종목코드로 대조합니다. 새 종목 등 기준 가격이 없으면 미확인으로 표시하며 다른 종목이나 현재가로 대체하지 않습니다.
일별 가격·거래량·컨센서스 수집 및 중복 전송 방지는 기존 경로를 따릅니다.

