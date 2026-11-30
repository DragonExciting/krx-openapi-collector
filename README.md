# KRX Open API → PostgreSQL 수집기

KRX 정보데이터시스템 Open API(`data-dbg.krx.co.kr/svc/apis`) 18종을 기간 단위로 받아 로컬 PostgreSQL(`krx_db`)에 저장한다.

## 실행

```
run.bat            (콘솔 없이 실행)
python app.py      (콘솔에서 실행)
```

1. **연결**: KRX AUTH_KEY, PostgreSQL(localhost:5432 / postgres / krx_db)을 확인하고 `연결 테스트`를 누른다. DB가 없으면 새로 만든다.
2. **수집 기간**: 시작일과 종료일을 입력하거나(`YYYY-MM-DD` 또는 `YYYYMMDD`) 빠른 선택 버튼을 누른다. 당일 데이터는 다음 날 아침에 제공되므로 기본 종료일은 어제다.
3. **수집 API**를 고르고 `▶ 수집 시작`을 누른다. 진행 중에 `■ 중지`를 누르면 이미 받은 데이터까지 저장하고 멈춘다.
4. `DB 현황`을 누르면 테이블별 행 수와 기준일 범위를 로그 창에 보여 준다.
5. `파일 가져오기(기본정보·금투협)…`: 직접 내려받은 파일을 골라(여러 개 가능) 넣는다. 종류는 열 제목으로 자동 판별한다.
   - KRX 정보데이터시스템 전종목 기본정보(`data_XXXX_YYYYMMDD.xlsx`/`.csv`, 기준일 = 파일명 날짜) → 종목당 최신 1행: ETF `etf_master`, 채권 `bond_master`, 주식(유가·코스닥·코넥스) `stock_master`, 선물 `futures_master`, 주식선물 `stock_futures_master`(선물 파일과 열이 같아 기초자산유형 '주권'으로 구분), 배출권 `carbon_credit_master`, 금 `gold_master`, 석유 `oil_master`. 파생결합증권 발행 내역 → `els_dls_issue`(종목명 키, 같은 종목은 최신 값으로 갱신)
   - 금융투자협회 '일자별 거래현황'(채권, `.xls`) → `kofia_bond_daily`, '기관간RP중개매매내역'(`.xls`) → `kofia_repo_daily`. 키는 (거래일·체결일, 파일 안 순번)이고, 파일에 있는 날짜의 기존 행을 지운 뒤 다시 넣으므로 같은 날 파일을 다시 가져와도 중복되지 않는다. 거래종료일이 '-  -'(만기 미정 RP)이면 NULL.
   - 금융투자협회 '채권 시가평가 기준수익률'(평가사 평균, `.xls`) → `kofia_yield_daily`. 파일에 날짜가 없어 가져올 때 기준일을 묻는다(기본값 = 파일을 받은 날, 주말이면 직전 금요일). 행 = 종류·종류명·신용등급, 열 = 만기 3개월~50년(`yield_3m` … `yield_50y`), '-'는 NULL.

설정은 `settings.json`에 저장된다. AUTH_KEY와 DB 비밀번호는 Windows DPAPI로 암호화하므로 이 PC의 이 계정에서만 복호화할 수 있다. 로그 파일은 `logs/krx_collector.log`에 남는다.

## 파일 구성

| 파일 | 역할 |
|---|---|
| `specs.py` | API 명세 18종(`ApiSpec`/`FieldSpec` dataclass), **KRX 필드 → DB 테이블·컬럼 이름 매핑**, 필드별 DB 타입·자릿수, 응답→튜플 변환기(자릿수·범위 검사) |
| `client.py` | HTTP 클라이언트: 스레드별 Session(keep-alive), 공유 RateLimiter, 연결 오류·5xx·429 재시도, 401 구분 |
| `db.py` | 테이블 생성·스키마 동기화·예전 이름 이전, 다건 `INSERT … ON CONFLICT DO UPDATE`(한 문장 안의 같은 키는 미리 하나로 합침), 이미 받은 날짜 조회 |
| `collector.py` | 작업 계획, HTTP 작업자 스레드, DB 저장 스레드, 자동 중지, 진행 이벤트 |
| `master_files.py` | ETF·채권 전종목 기본정보 파일(xlsx/csv) → `etf_master` / `bond_master` |
| `gui.py` | tkinter 화면 (이벤트 큐 폴링) |
| `config.py`, `secure.py` | 설정 저장, DPAPI 암호화 |

## 스레드 구조

```
UI 스레드 ─▶ 작업 조정 스레드 ─▶ HTTP 작업자 N개(작업 목록 공유) ─▶ Queue(크기 제한) ─▶ DB 저장 스레드 1개 ─▶ PostgreSQL
   ▲                                                                                        │
   └──────────────────────────── 이벤트 Queue (after() 100ms 폴링) ◀───────────────────────┘
```

- HTTP 요청은 대부분 네트워크 대기 시간이라, 스레드를 여러 개 두면 처리량이 늘어난다. 초당 요청 수는 모든 작업자가 함께 쓰는 RateLimiter 하나로 제한한다.
- 작업자는 작업 목록에서 하나씩 꺼내 처리한다. 작업이 수만 건이어도 조정 비용이 늘지 않는다.
- DB 쓰기는 스레드 하나가 커넥션 하나로 처리한다. 큐에 쌓인 결과를 최대 32건 또는 3만 행까지 묶어 한 번에 커밋한다. 묶음 저장이 실패하면 한 건씩 다시 저장해서 문제가 된 건만 오류로 남긴다.
- 큐 크기에 상한이 있어서 DB가 느려도 응답 데이터가 메모리에 계속 쌓이지 않는다.
- 응답 행은 dataclass 객체로 만들지 않고 미리 만들어 둔 변환기로 곧바로 튜플로 바꾼다. 측정해 보니 변환은 초당 약 15만 행, DB 저장은 초당 약 2만 행이었다.

## 호출을 줄이는 장치

- **주말 제외**: 토요일과 일요일은 요청하지 않는다. KRX는 영업일이 아닌 날 요청도 받는다. 대부분의 API는 빈 응답을 돌려주지만 호출 수는 그대로 쓰인다. ETF는 가격·거래량이 빈 행(NAV 등만 있음)을, 채권지수는 그날 계산한 지수를 돌려준다. 그러니 주말 데이터가 따로 필요하지 않으면 켜 두는 것이 좋다.
- **제공 시작일 반영**: 석유는 2012-03-30, 금은 2014-03-24, 배출권은 2015-01-12 이전 날짜를 요청하지 않는다.
- **이미 받은 날짜 건너뛰기**: 별도 기록 테이블 없이 각 테이블에 데이터가 있는 기준일은 다시 받지 않는다. 종목기본정보는 종목당 최신 1행만 남기므로, 마지막으로 받은 기준일까지는 받은 것으로 본다. 휴장일(빈 응답)은 따로 기억하지 않아서 다시 실행하면 또 호출한다. 다만 주말 제외를 켜 두면 1년에 15일 안팎이라 부담이 작다(2015~2026 전체를 다시 돌릴 때 약 2,600회).
- **401(API 미승인)**: 해당 API의 남은 날짜를 호출하지 않는다.
- **재시도**: 연결 오류, 타임아웃, 5xx, 429는 최대 3번 다시 시도한다. 대기 시간은 1초, 2초, 4초로 늘리고, 429와 503은 Retry-After 헤더 값을 우선한다. 재시도도 초당 요청 제한을 지키고 호출 수에 포함되며, 대기 중에 중지를 누르면 바로 멈춘다.
- **자동 중지**: 다음 경우에는 남은 호출로 일일 한도를 낭비하지 않도록 전체를 멈추고 이유를 대화상자로 알린다.
  - 재시도 후에도 429가 계속될 때
  - 호출이 연속 20건 실패할 때(네트워크 장애 등)
  - PostgreSQL 연결이 끊겼을 때

## 테이블

테이블·컬럼 이름은 KRX 약어 대신 읽히는 영문을 쓴다(KIS·Crypto 파이프라인과 같은 규칙). 한글 설명은 각 컬럼의 COMMENT(`COMMENT ON COLUMN`)에 있다. 모든 테이블에 저장/갱신 시각 `loaded_at`이 있다.

| 테이블 | 내용 (KRX API) | 기본키 |
|---|---|---|
| `index_daily` | KRX·KOSPI·KOSDAQ 시리즈 지수 일별시세 (index_group 으로 구분) | trade_date, index_group, index_name |
| `index_bond_daily` | 채권지수 시세 | trade_date, index_name |
| `index_derivative_daily` | 파생상품지수 시세 | trade_date, index_group, index_name |
| `stock_daily` | 유가증권·코스닥 일별매매 (market 으로 구분) | trade_date, ticker |
| `stock_master` | 유가증권·코스닥 종목기본정보 (종목당 최신 1행) | isin_code |
| `etf_daily` | ETF 일별매매 | trade_date, ticker |
| `etf_master` | ETF 전종목 기본정보 (정보데이터시스템 파일, 종목당 최신 1행) | isin_code |
| `bond_master` | 채권 전종목 기본정보 (정보데이터시스템 파일, 종목당 최신 1행) | bond_code |
| `futures_daily` | 선물 일별매매 (주식선물外) | trade_date, contract_code, trading_session |
| `stock_futures_daily` | 주식선물(유가) 일별매매 | trade_date, contract_code, trading_session |
| `options_daily` | 옵션 일별매매 (주식옵션外) | trade_date, contract_code |
| `bond_treasury_daily` / `bond_general_daily` | 국채전문유통·일반채권 일별매매 | trade_date, bond_code, market |
| `oil_daily` | 석유 일별매매 | trade_date, oil_type |
| `gold_daily` / `carbon_credit_daily` | 금·배출권 일별매매 | trade_date, item_code |

### 주요 컬럼 (KRX 필드 → 컬럼)

| 컬럼 | KRX 필드 | 뜻 |
|---|---|---|
| trade_date | BAS_DD | 기준일자 (종목기본정보는 `as_of_date` = 마지막으로 확인한 날) |
| ticker / stock_name | ISU_CD(단축) / ISU_NM | 종목코드·종목명 (ETF는 `etf_name`) |
| contract_code / contract_name | ISU_CD / ISU_NM | 선물·옵션 종목코드·종목명 |
| bond_code / bond_name, item_code / item_name | ISU_CD / ISU_NM | 채권, 금·배출권 종목코드·종목명 |
| isin_code | ISU_CD(표준) | 종목기본정보의 표준코드 |
| open_price / high_price / low_price / close_price | TDD_OPNPRC… / OPNPRC_IDX… / OPNPRC… | 시가·고가·저가·종가 |
| change_amt / change_rate | CMPPREVDD_PRC(IDX) / FLUC_RT | 전일 대비 / 등락률(%) |
| volume / trading_value | ACC_TRDVOL / ACC_TRDVAL | 거래량 / 거래대금 |
| market_cap / listed_shares | MKTCAP / LIST_SHRS | 시가총액 / 상장주식수 (ETF는 `listed_units` = 상장좌수) |
| market / market_section | MKT_NM / SECT_TP_NM | 시장구분 / 소속부 |
| trading_session | MKT_NM (선물) | 정규 / 야간 |
| index_group / index_name | IDX_CLSS / IDX_NM | 지수 계열 / 지수명 |
| open_interest | ACC_OPNINT_QTY | 미결제약정 |
| close_yield … low_yield | CLSPRC_YD … | 채권 종가·시가·고가·저가 수익률(%) |

전체 매핑은 `specs.py`의 필드 정의 `(KRX 응답 필드명, DB 컬럼명, 한글 설명)`에 있다.

### etf_master (파일 열 → 컬럼)

| 파일 열 | 컬럼 | | 파일 열 | 컬럼 |
|---|---|---|---|---|
| 표준코드 | isin_code | | 복제방법 | replication_method |
| 단축코드 | ticker (`etf_daily.ticker`와 연결) | | 기초시장분류 | underlying_market |
| 한글종목명 / 한글종목약명 | etf_name / short_name | | 기초자산분류 | asset_class |
| 영문종목명 | english_name | | 상장좌수 | listed_units |
| 상장일 | listing_date | | 운용사 | asset_manager |
| 기초지수명 | underlying_index | | CU수량 | creation_unit |
| 지수산출기관 | index_provider | | 총보수 | total_fee (연 %, 0.15 = 0.15%) |
| 추적배수 | leverage_type | | 과세유형 | tax_type |

- `as_of_date`는 파일명의 날짜(`..._20261025` → 2026-10-25)이고, 날짜가 없으면 파일 수정일을 쓴다. 더 오래된 파일을 나중에 가져와도 최신 값을 덮지 않고, 상장폐지된 ETF는 마지막으로 확인된 값으로 남는다.
- 열은 제목으로 찾으므로 순서가 바뀌어도 된다. 필요한 열이 없으면 다른 파일로 보고 가져오지 않는다. 문자 값 앞뒤의 공백·탭은 지운다.

### bond_master (파일 열 → 컬럼)

| 파일 열 | 컬럼 | | 파일 열 | 컬럼 |
|---|---|---|---|---|
| 표준코드 | bond_code (`bond_treasury_daily`·`bond_general_daily`의 `bond_code`와 연결) | | 상장일 / 발행일 / 상환일 | listing_date / issue_date / maturity_date |
| 단축코드 | short_code | | 표면금리 | coupon_rate (%, 3.625 = 3.625%) |
| 한글종목명 / 한글종목약명 | bond_name / short_name | | 발행금액 / 상장금액 | issue_amount / listed_amount (원) |
| 영문종목명 | english_name | | (국채)만기년수 | maturity_years (국채만) |
| 발행기관 | issuer | | (국채)종목구분 | issue_type (국채만: 지표/경과) |
| 채권유형 / 채권분류 | bond_type / bond_class | | | |

- 신종자본증권 같은 영구채는 원본 파일대로 상환일이 9999-12-31이다.
- `as_of_date`와 최신값 유지 규칙은 `etf_master`와 같다. 상환·상장폐지된 채권도 마지막으로 확인된 값으로 남는다.

### 값 변환 규칙

| 종류 | PostgreSQL 타입 | 대상 |
|---|---|---|
| 가격 | DECIMAL(24,6) | 종가·시가·고가·저가·대비·지수·NAV·정산가·듀레이션 등 |
| 비율 | DECIMAL(16,6) | 등락률·수익률·내재변동성·YTM. **% 단위 그대로** 저장한다(예: -0.49 = -0.49%). COMMENT에 `(%)` 표기 |
| 수량·금액 | BIGINT | 거래량·거래대금·시가총액·상장주식수·미결제약정 |
| 채권 수량·금액 | DECIMAL(28,4) | 국채전문유통·일반채권의 거래량·거래대금 |
| 날짜 | DATE | 기준일·상장일 |

- 쉼표는 지우고, `-`나 빈 값은 NULL로 저장한다.
- 소수 자릿수가 컬럼보다 많으면 사사오입(ROUND_HALF_UP)하고, 정수 컬럼에 소수가 오면 정수로 사사오입한다. 파이썬 기본 반올림(2.5 → 2)이나 DB의 조용한 반올림에 맡기지 않는다.
- 컬럼 범위를 넘거나 숫자가 아닌 값은 그 값만 NULL로 저장한다. PostgreSQL에서는 이런 값 하나 때문에 그날 저장 전체가 실패하기 때문이다. 길이를 넘는 문자열은 잘라서 저장한다.
- 위 경우가 생기면 (API, 필드, 종류)마다 한 번씩 로그 창에 경고를 남긴다.
- 응답 검증: 요청일과 기준일이 다른 행은 저장하지 않는다. 같은 기본키가 응답 안에서 반복되면 경고를 남긴다(마지막 행이 저장됨).
- 시각 컬럼 `loaded_at`은 TIMESTAMP(0)(시간대 없음)이다. PostgreSQL에는 `ON UPDATE CURRENT_TIMESTAMP`가 없어 upsert의 `DO UPDATE`에서 직접 갱신한다.
- 종목기본정보 응답에는 기준일이 없다. 그래서 요청일을 `as_of_date`에 넣고, 종목마다 가장 최근 기준일의 값만 남긴다. 기간을 넓게 잡아 수집하면 그 기간 안에 상장폐지된 종목도 마지막으로 확인된 값으로 남는다.
- 일별 테이블에는 종목별 시계열 조회에 쓰는 보조 인덱스 `ix_{테이블}_{종목키}`(PostgreSQL 인덱스 이름은 스키마 안에서 유일해야 함) = (종목키…, trade_date)가 있다.

## 새 API 추가와 스키마 동기화

`specs.py`의 `SPECS`에 `ApiSpec(경로, 테이블명, 제목, 필드, 기본키)`를 한 줄 추가하면 테이블 생성, 화면 체크박스, 수집이 모두 자동으로 처리된다.

수집을 시작할 때마다 기존 테이블을 명세와 비교해 맞춘다.
- **예전 이름**: `sto_stk_bydd_trd`, `tdd_clsprc` 같은 KRX 약어 이름의 테이블이 있으면, RENAME으로 새 이름으로 바꾼다. 메타데이터만 바뀌므로 데이터는 그대로이고 바로 끝난다.
- **컬럼 추가**: 명세에 새로 생긴 컬럼은 추가한다.
- **타입 변경**: 빈 테이블이거나 데이터 손실이 없는 변경(VARCHAR 확장, DECIMAL 확장, TIMESTAMP→DATETIME)일 때만 고친다.
- **설명·인덱스**: 한글 설명과 보조 인덱스 이름도 맞춘다.
- 그 밖의 차이(타입 축소, 기본키 변경)는 경고만 남긴다.

## 참고

- KRX Open API는 인증키를 발급받은 뒤 **API마다 따로 이용신청을 하고 승인을 받아야** 호출할 수 있다. 승인되지 않은 API는 `401 Unauthorized API Call`을 반환한다.

## MySQL → PostgreSQL 이관

2026-11 에 저장소를 MySQL 에서 PostgreSQL 18 로 옮겼다. `migrate_mysql_to_pg.py` 가 1회성 이관 도구다.

- `python migrate_mysql_to_pg.py` — 명세대로 PostgreSQL 테이블을 만들고, 대상 테이블을 비운 뒤 MySQL 의 모든 행을 COPY 로 옮긴다(보조 인덱스는 적재 후 생성). 끝나면 검증한다.
- `python migrate_mysql_to_pg.py --verify` — 검증만: 테이블별 행 수, 기준일 최소/최대/개수, 숫자 컬럼 합계, 문자열 길이 합계를 양쪽에서 비교.
- 원본 MySQL 접속은 환경변수 `MYSQL_HOST/MYSQL_PORT/MYSQL_USER/MYSQL_PASSWORD/MYSQL_DB`(기본 localhost:3306 root krx_db), 대상은 settings.json 또는 `PG_*` 환경변수.
- 필요 패키지: `pip install "psycopg[binary]"` (이관 도구만 `pymysql` 도 필요).
