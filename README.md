# KRX Open API Collector

KRX 정보데이터시스템 [Open API](https://openapi.krx.co.kr)의 일별 시세 API 18종을 기간 단위로 수집해 로컬 MySQL에 적재하는 Windows용 GUI 수집기.

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![MySQL](https://img.shields.io/badge/MySQL-8%2B-4479A1?logo=mysql&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

## Features

- **18개 API 수집**: 지수(KRX·KOSPI·KOSDAQ·채권·파생), 주식, ETF, 선물·옵션, 채권(국채전문·일반), 일반상품(석유·금·배출권)
- **Multi-thread 수집**: HTTP worker N개와 공유 RateLimiter, 단일 DB writer로 구성해 batch upsert(`INSERT … ON DUPLICATE KEY UPDATE`)한다
- **호출 절약**: 주말 제외, API별 데이터 제공 시작일 반영, 이미 적재한 날짜 skip, 401 API 자동 제외, 429·연속 실패 시 자동 중지
- **엄격한 값 변환**: 자릿수 초과 시 `ROUND_HALF_UP`, 범위 초과 값은 해당 셀만 NULL 처리하고 경고 로그를 남긴다
- **자동 스키마 동기화**: `specs.py`에 명세 한 줄을 추가하면 테이블 생성, GUI 체크박스, 수집까지 자동으로 반영된다
- **파일 Import**: KRX 전종목 기본정보(xlsx/csv), 금융투자협회 채권 거래·RP·시가평가 수익률(xls)
- **인증정보 보호**: `AUTH_KEY`와 DB 비밀번호를 Windows DPAPI로 암호화해 저장한다

## Requirements

| 항목 | 버전 / 비고 |
|---|---|
| OS | Windows (DPAPI 사용) |
| Python | 3.10+ (3.13에서 개발) |
| DB | MySQL 8.0.19+ (26.7에서 개발) |
| KRX | Open API 인증키와 **API별 이용신청 승인** |

```bash
pip install pymysql cryptography requests openpyxl xlrd
```

> KRX Open API는 인증키를 발급받은 뒤 **API마다 따로 이용신청을 하고 승인을 받아야** 호출할 수 있다. 승인되지 않은 API는 `401 Unauthorized API Call`을 반환하고, 수집기는 해당 API의 남은 날짜를 건너뛴다.

## Quick Start

```bash
git clone https://github.com/<your-id>/krx-openapi-collector.git
cd krx-openapi-collector
python app.py      # 콘솔에서 실행
run.bat            # 콘솔 창 없이 실행 (pythonw)
```

1. **연결**: KRX `AUTH_KEY`와 MySQL 접속 정보(기본 `localhost:3306 / root / krx_db`)를 입력하고 `연결 테스트`를 누른다. DB가 없으면 새로 만든다.
2. **수집 기간**: 시작일과 종료일(`YYYY-MM-DD` 또는 `YYYYMMDD`)을 입력하거나 빠른 선택 버튼을 누른다. 당일 데이터는 다음 날 아침에 제공되므로 기본 종료일은 어제다.
3. **수집 API**를 선택하고 `▶ 수집 시작`을 누른다. `■ 중지`를 누르면 이미 받은 데이터까지 저장하고 멈춘다.
4. `DB 현황`을 누르면 테이블별 행 수와 기준일 범위를 볼 수 있다.
5. `파일 가져오기(기본정보·금투협)…`로 직접 받은 파일을 적재한다(→ [File Import](#file-import)).

설정은 실행 폴더의 `settings.json`에 저장되고, 로그는 `logs/krx_collector.log`에 쌓인다. 두 파일은 `.gitignore` 대상이다.

## Project Structure

| 파일 | 역할 |
|---|---|
| `app.py` | Entry point: logging 설정, GUI 실행 |
| `batch.py`, `scripts/run_daily.ps1` | 일일 배치 (GUI 없이 수집·검증, 스케줄러용 래퍼) |
| `specs.py` | API 명세(`ApiSpec`/`FieldSpec`), KRX 필드 → DB 테이블·컬럼 매핑, 타입·자릿수, 응답 → tuple 변환기 |
| `client.py` | HTTP client: thread별 Session(keep-alive), 공유 RateLimiter, 연결 오류·5xx·429 재시도, 401 구분 |
| `db.py` | 테이블 생성, 스키마 동기화, 구 테이블명 이전, batch upsert, 적재 완료 날짜 조회 |
| `collector.py` | 작업 계획, HTTP worker thread, DB writer thread, 자동 중지, 진행 이벤트 |
| `master_files.py` | KRX 전종목 기본정보 및 금융투자협회 파일 import |
| `gui.py` | tkinter UI (이벤트 큐 polling) |
| `config.py`, `secure.py` | 설정 저장, DPAPI 암호화 |

## Architecture

```
UI thread ─▶ Job coordinator ─▶ HTTP workers ×N (공유 작업 목록) ─▶ Queue(bounded) ─▶ DB writer ×1 ─▶ MySQL
    ▲                                                                                       │
    └──────────────────────────── Event Queue (after() 100ms polling) ◀────────────────────┘
```

- HTTP 요청은 대부분 I/O 대기라 worker를 늘리면 처리량이 늘어난다. 초당 요청 수는 모든 worker가 공유하는 RateLimiter 하나로 제한한다(GUI에서 worker 1~16개, 초당 요청 수 설정).
- DB 쓰기는 thread 1개, connection 1개로 처리한다. 큐에 쌓인 결과를 최대 32건 또는 3만 행 단위로 묶어 commit한다. batch가 실패하면 한 건씩 다시 저장해 문제가 된 건만 오류로 남긴다.
- 큐에 상한이 있어서 DB가 느려져도 응답 데이터가 메모리에 무한정 쌓이지 않는다.
- 응답 행은 객체를 거치지 않고 미리 컴파일한 변환기로 곧바로 tuple로 바꾼다. 측정치는 변환 약 15만 행/초, DB 저장 약 2만 행/초다.

## Call Optimization

| 장치 | 동작 |
|---|---|
| 주말 제외 | 토·일은 요청하지 않는다. KRX는 비영업일 요청에도 호출 수를 차감한다(ETF는 NAV만 있는 행, 채권지수는 당일 계산값을 반환) |
| 제공 시작일 | 석유 2012-03-30, 금 2014-03-24, 배출권 2015-01-12 이전 날짜는 요청하지 않는다 |
| 적재 날짜 skip | 별도 이력 테이블 없이, 테이블에 이미 있는 기준일은 다시 받지 않는다. 휴장일(빈 응답)은 기억하지 않는다. 주말 제외 기준으로 연 15일 안팎이다 |
| 401 | 해당 API의 남은 날짜는 호출하지 않는다 |
| 재시도 | 연결 오류·timeout·5xx·429는 최대 3회, 1→2→4초 backoff로 재시도한다. 429·503은 `Retry-After`를 우선하고, 재시도도 RateLimiter를 따른다 |
| 자동 중지 | 재시도 후에도 429가 계속될 때, 20건 연속 실패할 때, DB 연결이 끊겼을 때 전체를 멈추고 사유를 알린다 |

## Daily Batch

GUI 없이 `batch.py`로 수집한다. 설정·인증정보는 GUI가 저장한 `settings.json`을 같이 쓰므로, **GUI에서 저장한 Windows 계정으로 실행**해야 한다(DPAPI).

```powershell
scripts\run_daily.bat                          # 어제까지 최근 7일 중 빠진 영업일
scripts\run_daily.bat -BaseDate 20261211       # 기준일 하루
scripts\run_daily.bat -StartDate 20261201 -EndDate 20261211   # 기간 백필
```

- 주말 제외, 휴장일은 KOSPI 지수 API 1회 호출로 판정해 나머지 API를 호출하지 않는다. 공개 전 날짜도 건너뛰고 다음 실행에서 다시 본다.
- 이미 적재한 날짜는 건너뛰고 upsert하므로 재실행해도 결과가 같다. 하루 단위 실패는 60초 뒤 2회 재시도한다.
- 수집 후 영업일 × 일별 API마다 행이 있는지 검증한다.
- 중복 실행은 named mutex로 막는다. 로그는 `logs/batch/krx_batch_YYYYMMDD.log`(90일 보관).
- 종료 코드: 0 성공, 1 실패, 2 인자 오류.

작업 스케줄러 등록(매일 09:00, 놓친 실행은 PC가 켜지면 실행):

```powershell
$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "<repo>\scripts\run_daily.ps1"' -WorkingDirectory '<repo>'
$t = New-ScheduledTaskTrigger -Daily -At 09:00
$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskPath '\KRX\' -TaskName 'DailyBatch' -Action $a -Trigger $t -Settings $s
```

## Database Schema

테이블·컬럼명은 KRX 약어 대신 읽히는 영문을 쓰고, 한글 설명은 `COMMENT ON COLUMN`에 둔다. 모든 테이블에 저장/갱신 시각 `loaded_at TIMESTAMP(0)`이 있다.

### API 수집 테이블

| 테이블 | 내용 | Primary Key |
|---|---|---|
| `index_daily` | KRX·KOSPI·KOSDAQ 시리즈 지수 일별시세 | trade_date, index_group, index_name |
| `index_bond_daily` | 채권지수 시세 | trade_date, index_name |
| `index_derivative_daily` | 파생상품지수 시세 | trade_date, index_group, index_name |
| `stock_daily` | 유가증권·코스닥 일별매매 | trade_date, ticker |
| `stock_master` | 유가증권·코스닥 종목기본정보 (종목당 최신 1행) | isin_code |
| `etf_daily` | ETF 일별매매 | trade_date, ticker |
| `futures_daily` | 선물 일별매매 (주식선물 외) | trade_date, contract_code, trading_session |
| `stock_futures_daily` | 주식선물(유가) 일별매매 | trade_date, contract_code, trading_session |
| `options_daily` | 옵션 일별매매 (주식옵션 외) | trade_date, contract_code |
| `bond_treasury_daily` / `bond_general_daily` | 국채전문유통·일반채권 일별매매 | trade_date, bond_code, market |
| `oil_daily` | 석유 일별매매 | trade_date, oil_type |
| `gold_daily` / `carbon_credit_daily` | 금·배출권 일별매매 | trade_date, item_code |

일별 테이블에는 종목별 시계열 조회용 보조 인덱스 `ix_{table}_{key}` = (종목키…, trade_date)가 있다.

### 주요 컬럼 매핑

| 컬럼 | KRX 필드 | 의미 |
|---|---|---|
| trade_date | BAS_DD | 기준일자 (기본정보 테이블은 `as_of_date`) |
| ticker / stock_name | ISU_CD(단축) / ISU_NM | 종목코드·종목명 |
| contract_code / contract_name | ISU_CD / ISU_NM | 선물·옵션 종목코드·종목명 |
| isin_code | ISU_CD(표준) | 표준코드 |
| open/high/low/close_price | TDD_OPNPRC … | 시가·고가·저가·종가 |
| change_amt / change_rate | CMPPREVDD_PRC / FLUC_RT | 전일 대비 / 등락률(%) |
| volume / trading_value | ACC_TRDVOL / ACC_TRDVAL | 거래량 / 거래대금 |
| market_cap / listed_shares | MKTCAP / LIST_SHRS | 시가총액 / 상장주식수 |
| trading_session | MKT_NM (선물) | 정규 / 야간 |
| open_interest | ACC_OPNINT_QTY | 미결제약정 |
| close_yield … low_yield | CLSPRC_YD … | 채권 수익률(%) |

전체 매핑은 `specs.py`의 필드 정의 `(KRX 필드명, DB 컬럼명, 한글 설명)`에 있다.

### 타입 및 변환 규칙

| 종류 | MySQL 타입 | 대상 |
|---|---|---|
| 가격 | `NUMERIC(24,6)` | 가격·지수·NAV·정산가·듀레이션 |
| 비율 | `NUMERIC(16,6)` | 등락률·수익률·내재변동성. **% 단위 그대로** 저장한다(-0.49 = -0.49%) |
| 수량·금액 | `BIGINT` | 거래량·거래대금·시가총액·상장주식수·미결제약정 |
| 채권 수량·금액 | `NUMERIC(28,4)` | 국채전문유통·일반채권 거래량·거래대금 |
| 날짜 | `DATE` | 기준일·상장일 |

- 쉼표는 제거하고, `-`나 빈 값은 NULL로 저장한다.
- 소수 자릿수가 초과하면 `ROUND_HALF_UP`으로 반올림한다. Python의 banker's rounding이나 DB의 암묵적 반올림에 맡기지 않는다.
- 범위를 넘거나 숫자가 아닌 값은 해당 셀만 NULL로 저장한다. 값 하나 때문에 그날 batch 전체가 실패하는 것을 막기 위해서다. 길이를 초과한 문자열은 잘라서 저장한다. 이런 경우 (API, 필드, 종류)마다 한 번 경고를 남긴다.
- 요청일과 기준일이 다른 행은 버린다. 응답 안에서 기본키가 중복되면 경고하고 마지막 행을 저장한다.
- 종목기본정보는 응답에 기준일이 없어서 요청일을 `as_of_date`로 쓰고, 종목당 최신 값만 유지한다. 상장폐지 종목은 마지막으로 확인된 값으로 남는다.

## File Import

API로 제공되지 않는 데이터는 직접 받은 파일로 적재한다. 파일 종류는 열 제목으로 자동 판별하므로 열 순서는 상관없다.

| 출처 | 파일 | 테이블 |
|---|---|---|
| KRX 정보데이터시스템 전종목 기본정보 (`data_XXXX_YYYYMMDD.xlsx/.csv`) | ETF / 채권 / 주식 / 선물 / 주식선물 / 배출권 / 금 / 석유 | `etf_master`, `bond_master`, `stock_master`, `futures_master`, `stock_futures_master`, `carbon_credit_master`, `gold_master`, `oil_master` |
| KRX 정보데이터시스템 | 파생결합증권 발행 내역 | `els_dls_issue` |
| 금융투자협회 (`.xls`) | 채권 일자별 거래현황 | `kofia_bond_daily` |
| 금융투자협회 (`.xls`) | 기관간 RP 중개매매내역 | `kofia_repo_daily` |
| 금융투자협회 (`.xls`) | 채권 시가평가 기준수익률 (평가사 평균) | `kofia_yield_daily` |

- **Master 테이블**: `as_of_date`는 파일명의 날짜를 쓰고, 날짜가 없으면 파일 수정일을 쓴다. 더 오래된 파일을 나중에 넣어도 최신 값을 덮어쓰지 않는다. 주식선물은 선물 파일과 열 구성이 같아서 기초자산유형 '주권'으로 구분한다.
- **금투협 거래·RP**: 키는 (거래일, 파일 내 순번)이다. 파일에 있는 날짜의 기존 행을 지우고 다시 넣으므로, 같은 파일을 재적재해도 중복되지 않는다. 만기가 미정인 RP는 종료일이 NULL이다.
- **금투협 수익률**: 파일에 날짜가 없어서 import할 때 기준일을 묻는다(기본값은 받은 날, 주말이면 직전 금요일). 행은 종류·신용등급, 열은 만기 3M~50Y(`yield_3m` … `yield_50y`)다.

## Extending

`specs.py`의 `SPECS`에 아래 한 줄을 추가하면 된다.

```python
ApiSpec("분류/api_path", "table_name", "제목", fields, primary_keys, since=date(YYYY, M, D))
```

수집을 시작할 때마다 기존 테이블을 명세와 비교해 동기화한다.

- 구 KRX 약어 테이블명(`sto_stk_bydd_trd` 등)이 있으면 `RENAME`한다(메타데이터만 바뀐다).
- 새 컬럼은 추가한다.
- 타입은 빈 테이블이거나 손실이 없는 확장(`VARCHAR`/`NUMERIC` 확장)일 때만 변경한다.
- COMMENT와 보조 인덱스를 맞춘다.
- 그 밖의 차이(타입 축소, 기본키 변경)는 경고만 남긴다.

## Security

- `AUTH_KEY`와 DB 비밀번호는 Windows DPAPI(`CryptProtectData`)로 암호화해 `settings.json`에 저장한다. 같은 PC의 같은 Windows 계정에서만 복호화된다.
- `settings.json`, `logs/`, `__pycache__/`는 저장소에 포함하지 않는다.

```gitignore
settings.json
__pycache__/
*.pyc
logs/
*.log
~$*
```

## Disclaimer

- 이 프로젝트는 KRX와 관계없는 개인 프로젝트다.
- 수집한 데이터의 저작권과 이용 조건은 KRX Open API 및 금융투자협회 약관을 따른다. 데이터 자체는 저장소에 포함하지 않는다.

## License

[MIT](LICENSE) © 2026 Yongik Jeon

## 자세한 설명

테이블·컬럼 매핑, 값 변환 규칙, 호출 절약 방식 등 자세한 내용은 [docs/README_상세.md](docs/README_상세.md)를 보세요.
