# 해외주식 밸류에이션

해외주식 394종목을 국내 KRX 작업과 별도로 처리합니다. 종목 목록과 기업 설명은 승인받은 검토본을 따릅니다. 기본 브랜치의 `Overseas valuation`은 월~금 16:47 KST에 시작하며, 16:25 KST까지 완료된 각 시장의 실제 정규장 세션을 사용합니다. 시세 기준일과 현지 거래일을 파일에 표시합니다. 실행되지 않은 GitHub 예약은 보고서를 만들거나 실패 메시지를 보낼 수 없습니다.

## 연결

- 저장소 **Settings → Secrets and variables → Actions → Secrets**에 **FMP_API_KEY**를 등록합니다. 현지 정규장 시세와 재무 항목은 실행에 사용하는 요금제의 제공 범위에 따릅니다. FMP 개인용 허용 범위는 본인의 비업무·비상업적 이용입니다. 키가 비어 있으면 예약은 `awaiting_data_connection`을 기록하고 종료합니다.
- 해외주식 엑셀의 보관 위치는 기존 텔레그램 봇과의 **1:1 대화**입니다. 봇과의 대화를 시작한 뒤 숫자 대화 ID를 GitHub Secret **TELEGRAM_OVERSEAS_CHAT_ID**에 저장합니다. 해외 예약은 ID가 비어 있으면 `awaiting_private_telegram`으로 종료합니다. 실행은 Telegram에서 설정된 ID와 1:1 대화 유형이 모두 일치하는지 확인합니다. 국내주식과 해외주식 보고서는 이 Secret에 지정된 같은 1:1 대화로 전송됩니다.
- 봇 이름이나 개인 대화 연결 확인은 **Run workflow**에서 `telegram_setup=true`로 실행합니다. 설정 코드를 사용하려면 먼저 본인이 봇에게 `/start <설정 코드>`를 보낸 뒤 `telegram_start_code`에 같은 코드를 지정합니다. ID 안내는 일치한 1:1 대화로만 전달됩니다. 숫자를 Secret에 저장한 뒤 코드 없이 연결 확인을 실행합니다.
- 문서 첨부를 확인하려면 `telegram_setup=true`와 `telegram_test_document=true`를 함께 선택합니다. 이 실행은 확인된 1:1 대화에 시세가 없는 `[테스트]` 엑셀 한 개를 보냅니다.
- 엑셀은 GitHub 러너의 임시 경로에서 생성·검증하고 개인 텔레그램에 전달합니다. **공개 GitHub artifact에는 실행 상태 파일만** 저장합니다. 보존기간 기본 30일이며 `VALUATION_ARTIFACT_DAYS`로 1~90일 사이에서 조정할 수 있습니다. 수동 `dry_run=true`도 파일을 임시 생성해 검증하며, 결과 파일을 받는 실행은 `dry_run=false`를 사용합니다.

## 데이터와 검증

- FMP Stable API의 비수정 일봉을 사용합니다. 달력에 따라 확정된 현지 거래일과 직전 정규장 날짜에 해당하는 행만 채택합니다. 올바른 날짜의 일봉이 누락되면 `미확인`을 표시합니다. 시장별 다른 현지 거래일은 정상입니다. 모든 시장의 대상 세션이 직전 발행 예정일과 같으면 예약 작업은 건너뜁니다.
- 시총은 거래일의 FMP 시가총액을 현지 통화 억 단위로 표시합니다. 종가나 이익이 없거나 통화·ADR·복수 상장 범위가 불명확하면 해당 배수는 `미산출`입니다. BPS는 FMP 분기 비율의 최근 확인 결산값을 사용합니다. 통화와 상장 주식 단위가 확인되는 경우 PBR을 계산합니다.
- FY26~28 값은 FMP의 실행 시점 비GAAP 추정치입니다. EBIT는 FMP 모델값을 포함하며 원자료에 표시합니다. 같은 통화·연속 연도의 동종 추정치만 YoY 계산에 사용합니다. 원자료 시트에 전망 결산일과 조회시각을 기록합니다. 과거 날짜 수동 실행도 컨센서스는 실행 시점 값입니다.
- 종목당 가격·장부가치·추정치는 각각 최대 한 번, 시가총액은 해당일 종가를 검증한 경우에만 한 번 요청합니다. 일시적인 네트워크·서버 오류는 한 번 재시도하고 인증·권한·호출 한도 오류는 중단합니다. 키나 요청 로그를 공개하지 않습니다. 일부 누락 시 메시지에 표시합니다. 전 종목 종가 또는 FY27 전망을 확인하지 못하거나 검증에 실패하면 정상 보고서를 전송하지 않습니다.
- 본표는 C열 기업 요약, D9 틀 고정, 표 9pt, R·S열 노란색, R열 기준 순위를 사용합니다. 열 너비는 매 실행 시 표시되는 셀 값과 가장 긴 줄을 기준으로 자동 계산합니다. 지나치게 긴 참고 열 너비에 상한을 두며, 기업 설명은 줄바꿈으로 표시합니다.

같은 일자의 전송은 기존 `valuation-delivery-ledger`의 `valuation-sends/overseas_YYYYMMDD.json`으로 기록합니다. 테스트는 별도 키를 사용합니다. Telegram 문서 응답 유실 시 자동으로 다시 보내지 않습니다. 개인 대화와 전송 기록을 확인한 뒤 명시적으로 `resend=true`를 지정할 수 있습니다.

- [FMP 비수정 일봉](https://site.financialmodelingprep.com/developer/docs/stable/historical-price-eod-non-split-adjusted)
- [FMP 추정치](https://site.financialmodelingprep.com/developer/docs/stable/financial-estimates) · [EBIT 산출 방식](https://site.financialmodelingprep.com/developer/docs/changelog)
- [FMP 이용 조건](https://site.financialmodelingprep.com/terms-of-service) · [GitHub 예약 문법](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule)

## 대체 컨센서스 피드

자동 수집과 해당 이용 목적이 허용된 일별 파일을 사용할 때 `OVERSEAS_CONSENSUS_URL`을 Actions Secret으로 등록합니다. 공급처가 Bearer 인증을 요구하면 `OVERSEAS_CONSENSUS_TOKEN`도 등록합니다. 피드가 설정된 경우 연간 추정치 FMP 호출을 생략합니다. 현재 종가·거래량·시총·BPS 연결은 계속 `FMP_API_KEY`를 사용합니다.

피드는 UTF-8 JSON입니다. 보고일의 KST 조회일과 승인 목록의 종목코드를 검사하고, 종목·FY 중복을 거부합니다. `fiscal_period`에는 공급처에 명시된 `YYYY-MM` 또는 `YYYY-MM-DD`를 사용합니다. 금액은 보고 통화 기본 단위이고, YoY는 20%를 0.20으로 표시합니다. 전년 금액은 같은 출처의 같은 이익 항목을 사용합니다. `source`에는 키나 쿼리 문자열이 없는 HTTPS 참고 주소를 기록합니다. 아래는 형식 확인용 샘플입니다.

```json
{
  "version": 1,
  "checked_at": "2026-12-03T16:30:00+09:00",
  "rows": [
    {
      "symbol": "NVDA",
      "fiscal_period": "2027-01",
      "currency": "USD",
      "kind": "consensus",
      "source": "https://example.com/earnings/nvda",
      "net": 120000000,
      "net_previous": 100000000,
      "net_yoy": 0.20,
      "operating": 140000000,
      "operating_metric": "EBIT"
    }
  ]
}
```

`kind`는 `consensus` 또는 `actual`이고, 영업손익이 있는 경우 `operating_metric`은 `operating_income` 또는 `EBIT`입니다. `eps`, `revenue`, `net`, `operating` 중 확인된 값을 기록합니다. `operating_previous`, `operating_yoy`는 출처에서 같은 지표가 확인될 때 기록합니다. 이 피드의 확정 실적은 전망 배수에 사용하지 않습니다. EBIT만 확인된 항목의 POR는 미산출입니다. `대체출처 대사` 시트에서 공개 YoY와 재계산 YoY의 차이를 확인할 수 있습니다.
## FMP 없이 미국·일본 시세 테스트

**Actions → Overseas valuation → Run workflow**에서 `kis_preview`를 선택합니다. `sample`은 나스닥·뉴욕·도쿄 상장 종목 6개를 조회합니다. `us_japan`은 승인 목록에서 같은 거래소의 전체 종목(현재 305개)을 조회합니다. `report_date`를 비우면 한국 시간으로 오늘을 기준일로 사용합니다. 이 옵션은 수동 시세 테스트를 실행합니다.

한국투자증권 공식 해외주식 기간별시세 API에서 종목마다 한 요청으로 완료된 두 정규장 날짜의 비수정 종가와 최신 거래량을 확인합니다. API의 일시적인 오류에는 기존 제한된 재시도 규칙을 적용합니다. 미국·일본 외 시장은 호출 대상에서 제외합니다. 기존 `KIS_APP_KEY`와 `KIS_APP_SECRET`을 사용하며 FMP나 외부 사이트를 호출하지 않습니다. [한국투자증권 해외주식 기간별시세 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/dailyprice/chk_dailyprice.py)

거래소 달력에 따라 16:25 KST에 이미 종료된 현지 정규장만 구분하여 기록합니다. 보고서 기준일에 실행하면 종가가 확인된 종목에만 KIS 현재가상세를 한 번 추가 조회해 참고 PER·PBR을 시세 원자료에 기록합니다. 현재가가 종가와 다르면 동일 통화의 양수 EPS·BPS로 다시 계산합니다. 과거일에는 현재가상세 조회를 생략합니다. 컨센서스·시총·결산 BPS는 `미확인`, 입력이 필요한 전망 배수는 `미산출`로 표시합니다. [한국투자증권 해외주식 현재가상세 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/price_detail/chk_price_detail.py)

테스트 엑셀을 임시로 만들어 검증하며, GitHub에는 종목 수·시장별 시세 확인 수·호출 횟수 등 실행 상태만 남습니다. 실제 텔레그램 전송은 정규 리포트 실행에서 이루어집니다.
