# 해외주식 밸류에이션

**Overseas valuation**은 평일 16:47 KST에 시작합니다. 승인 목록 394종목 중 미국 나스닥·뉴욕과 일본 도쿄 상장 305종목을 수집합니다. 16:25 KST에 이미 종료된 현지 정규장 거래일과 직전 거래일을 사용합니다. 두 시장 모두 새 세션이 없으면 예약을 건너뜁니다. GitHub 예약은 지연되거나 실행 기록이 생성되지 않을 수 있습니다. [GitHub 예약 문법](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule)

## 시세 및 전송

- 시세에는 기존 Actions Secrets `KIS_APP_KEY`와 `KIS_APP_SECRET`을 사용합니다. KIS 비수정 일봉에서 날짜가 일치하는 종가·전일 종가·거래량만 채택합니다. 종목당 일봉 한 건을 호출하고, 기준일에 종가를 확인한 종목만 현재가상세를 한 번 조회합니다. 조회 간격은 0.35초이며 일시적 오류에 기존 제한된 재시도 규칙을 적용합니다. [KIS 기간별시세](https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/overseas_stock/dailyprice) · [KIS 현재가상세](https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/overseas_stock/price_detail)
- 동일 통화와 회사 전체 범위가 확인되는 종목의 시총은 상장주식수와 검증된 종가를 곱해 현지 통화 억 단위로 표시합니다. 시세 원자료의 참고 PER·PBR은 KIS 현재가상세값으로 표시하거나, 현재가가 정규장 종가와 다르면 확인된 동일 통화의 EPS·BPS와 정규장 종가로 계산합니다. 이 참고 배수에는 FY27 전망이나 결산기 확정이 포함되지 않습니다. 결산 BPS는 확인된 자료가 있을 때만 표시합니다. 과거 날짜를 수동 실행하면 현재가상세 조회를 건너뜁니다.
- 엑셀은 `TELEGRAM_BOT_TOKEN`과 `TELEGRAM_OVERSEAS_CHAT_ID`로 확인한 개인 1:1 대화에 첨부합니다. **공개 GitHub artifact에는 실행 상태 파일만** 저장합니다. 기본 보존기간은 30일이며 `VALUATION_ARTIFACT_DAYS`로 1~90일 사이에서 조정할 수 있습니다.
- 같은 보고일 전송은 `valuation-delivery-ledger`의 `valuation-sends/overseas_YYYYMMDD.json`에 기록합니다. 수동 테스트는 별도 키를 사용합니다. Telegram 응답 유실 시 개인 대화와 전송 기록을 확인한 뒤에만 명시적으로 `resend=true`를 지정합니다.

## 이익 전망 파일 연결

자동 수집과 사용이 허용된 컨센서스 일괄 파일 주소를 Actions Secret `OVERSEAS_CONSENSUS_URL`에 등록합니다. 공급처가 Bearer 인증을 요구하면 `OVERSEAS_CONSENSUS_TOKEN`도 등록합니다. 보고일마다 이 파일을 한 번 받아 승인 목록과 대사한 뒤 미국·일본 보고서에 반영합니다. 예를 들어 일본 IFIS는 일괄 피드를 제공합니다. [IFIS 컨센서스 데이터 서비스](https://www.ifis.co.jp/investment/consensus_data.php)

피드가 없거나 검증에 실패하면 FY26~28 전망과 YoY를 `미확인`, 전망 배수를 `미산출`로 표시합니다. 이때 확인한 시세는 보내며 텔레그램에 `FY27 전망 미확인`을 표시합니다. 미국 또는 일본 어느 한쪽에서도 당일 기준으로 검증된 시세가 없거나 엑셀 검증에 실패하면 보고서 대신 실패 알림을 보냅니다.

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

## 수동 확인

**Actions → Overseas valuation → Run workflow**에서 `kis_preview=off`를 선택하면 예약과 같은 보고서를 실행합니다. `report_date`를 비우면 현재 한국 날짜를 사용합니다. 기본값 `dry_run=true`는 전송 없이 파일을 검사합니다. 개인 대화로 테스트 파일을 받으려면 `dry_run=false`, `test_send=true`, `resend=false`로 실행합니다.

시세만 테스트하려면 `kis_preview=sample`로 6종목, `kis_preview=us_japan`으로 305종목을 선택합니다. 시세 테스트는 전송하지 않습니다. 텔레그램 첨부만 확인하려면 `kis_preview=off`, `telegram_setup=true`, `telegram_test_document=true`를 선택합니다. 이 경우 시세가 없는 연결 테스트 엑셀이 전송됩니다.
