# 해외주식 밸류에이션

해외주식 394종목을 국내 KRX 작업과 별도로 처리합니다. 종목 목록과 기업 설명은 승인받은 검토본을 따릅니다. 기본 브랜치의 `Overseas valuation`은 월~금 16:47 KST에 시작하며, 16:25 KST까지 완료된 각 시장의 실제 정규장 세션을 사용합니다. 시세 기준일과 현지 거래일을 파일에 표시합니다. 실행되지 않은 GitHub 예약은 보고서를 만들거나 실패 메시지를 보낼 수 없습니다.

## 연결

- 저장소 Settings → Secrets and variables → Actions → Secrets에서 해외 현지 정규장 종가·거래량, 시가총액, 분기 재무비율, 연간 추정치를 사용할 수 있는 **FMP_API_KEY**를 등록합니다. 공개 텔레그램과 공개 저장소의 Actions artifact에 데이터를 제공할 수 있는 FMP 라이선스가 필요합니다. 기존 미리보기의 무료 열람 사이트는 운영에서 조회하지 않습니다. 키가 비어 있으면 예약은 `awaiting_data_connection`을 기록하고 종료합니다.
- 기존 `TELEGRAM_BOT_TOKEN` Secret과 `TELEGRAM_CHAT_ID=@biyosi77` Variable을 사용합니다. 최초 확인은 **Run workflow**에서 `dry_run=true`로 실행해 XLSX와 국가별 현지 거래일을 확인합니다. 실제 테스트 송신은 `dry_run=false`, `test_send=true`를 사용합니다.
- 검증된 보고서와 정제된 로그는 Actions artifact로 보관합니다. 보존기간 기본 30일이며 `VALUATION_ARTIFACT_DAYS`를 적용합니다. 공개 저장소 기본 허용 범위는 1~90일입니다.

## 데이터와 검증

- FMP Stable API의 비수정 일봉을 사용합니다. 달력에 따라 확정된 현지 거래일과 직전 정규장 날짜에 해당하는 행만 채택합니다. 올바른 날짜의 일봉이 누락되면 `미확인`을 표시합니다. 시장별 다른 현지 거래일은 정상입니다. 모든 시장의 대상 세션이 직전 발행 예정일과 같으면 예약 작업은 건너뜁니다.
- 시총은 거래일의 FMP 시가총액을 현지 통화 억 단위로 표시합니다. 종가나 이익이 없거나 통화·ADR·복수 상장 범위가 불명확하면 해당 배수는 `미산출`입니다. BPS는 FMP 분기 비율의 최근 확인 결산값을 사용합니다. 통화와 상장 주식 단위가 확인되는 경우 PBR을 계산합니다.
- FY26~28 값은 FMP의 실행 시점 비GAAP 추정치입니다. EBIT는 FMP 모델값을 포함하며 원자료에 표시합니다. 같은 통화·연속 연도의 동종 추정치만 YoY 계산에 사용합니다. 원자료 시트에 전망 결산일과 조회시각을 기록합니다. 과거 날짜 수동 실행도 컨센서스는 실행 시점 값입니다.
- 종목당 가격·장부가치·추정치는 각각 최대 한 번, 시가총액은 해당일 종가를 검증한 경우에만 한 번 요청합니다. 일시적인 네트워크·서버 오류는 한 번 재시도하고 인증·권한·호출 한도 오류는 중단합니다. 키나 요청 로그를 공개하지 않습니다. 일부 누락 시 메시지에 표시합니다. 전 종목 종가 또는 FY27 전망을 확인하지 못하거나 검증에 실패하면 정상 보고서를 전송하지 않습니다.
- 본표는 C열 기업 요약, D9 틀 고정, 표 9pt, R·S열 노란색, R열 기준 순위를 사용합니다. 열 너비는 매 실행 시 표시되는 셀 값과 가장 긴 줄을 기준으로 자동 계산합니다. 지나치게 긴 참고 열 너비에 상한을 두며, 기업 설명은 줄바꿈으로 표시합니다.

같은 일자의 전송은 기존 `valuation-delivery-ledger`의 `valuation-sends/overseas_YYYYMMDD.json`으로 기록합니다. 테스트는 별도 키를 사용합니다. Telegram 문서 응답 유실 시 자동으로 다시 보내지 않습니다. 채널과 전송 기록을 확인한 후 명시적으로 `resend=true`를 지정할 수 있습니다.

- [FMP 비수정 일봉](https://site.financialmodelingprep.com/developer/docs/stable/historical-price-eod-non-split-adjusted)
- [FMP 추정치](https://site.financialmodelingprep.com/developer/docs/stable/financial-estimates) · [EBIT 산출 방식](https://site.financialmodelingprep.com/developer/docs/changelog)
- [FMP 이용 조건](https://site.financialmodelingprep.com/terms-of-service) · [GitHub 예약 문법](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule)
