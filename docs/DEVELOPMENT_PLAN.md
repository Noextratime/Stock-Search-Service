# 재무제표 검색 시스템 — 개발 계획서

**문서 버전** v1.0 · 
**작성일** 2026-08-16 · 
**기준 저장소** `https://github.com/Noextratime/Stock-Search-Service` 
**X 포스팅** 'https://x.com/No_Extra_Time/status/2087558369305678318?s=20'

---

## 0. 프로젝트 개요

국내(DART OpenAPI)·해외(SEC EDGAR) 상장기업의 주식 관련 정보를 공식 공시 데이터로
직접 취득하고, 다양한 정보를 취득해 웹 서비스로 제공하는 단일 목적 서비스다.

핵심 설계 원칙 — 지어내지 않는다. 원본 공시에 없는 값은 추정치로 채우지 않고
정직하게 공란(`—`)으로 둔다. 이 원칙은 캐시 설계, 계산 로직, LLM 보조조사 폴백
경로 전반에 일관 적용돼 있다.

배포 모델 — 단일 서버. 이 저장소는 검증계/운영계 구분이 없는 단일 서버 기반
코드다(별도 관리 저장소 `fin-lens-balance-sheet`가 검증계/운영계 분리를 다루며,
이 저장소는 그 대상이 아니다).

---

## 1. 외부 인프라 대응

AWS, Azure 등 외부 서버의 인스턴스를 구축하고, 웹사이트 도메인을 생성해서
연결하는 작업은 이 저장소 범위 밖이며 별도로 진행이 필요하다.
간단한 내용은 해당 X 포스트 참조 
'https://x.com/No_Extra_Time/status/2071616295397884326?s=20'
---

## 2. 현재 범위 — 재무제표 검색·분석 단일 기능

이 시스템은 재무제표 검색·분석 기능을 제공한다. 향후 추가 기능 배포 예정

---

## 3. 시스템 아키텍처

```
[브라우저]
    │ HTTPS
    ▼
┌──────────┐  TLS 종료, 보안헤더, 리버스 프록시
│  Caddy   │
└────┬─────┘
     │ 127.0.0.1
     ▼
┌───────────────────────────┐
│ FastAPI  (webapp/)        │  uvicorn, systemd 샌드박스
│                           │  MemoryMax=512M, 홈 디렉터리 읽기전용
└────┬──────────────┬───────┘
     │               │ finance_jobs에 작업만 등록(직접 호출 안 함)
     ▼               ▼
 PostgreSQL       ┌──────────────────────────────┐
 (peer 인증,       │  worker (별도 프로세스)        │  더 큰 메모리 한도
  비밀번호 없음)    │  큐 폴링 → 실제 데이터 취득      │
     ▲            └────┬─────────────────────────┘
     └─────────────────┤
                       ▼
        DART OpenAPI / SEC EDGAR (무료·공식)
                       │ 두 소스 모두 실패할 때만(옵트인)
                       ▼
        LLM 보조조사 폴백(별도 외부 툴체인, 이 저장소 범위 밖)
```

웹 프로세스와 워커를 분리한 이유: 재무제표 취득은 느리고 메모리 부담이 커서
요청 처리 도중(in-request) 수행하면 안 된다 — 과거 그렇게 했다가 동시 요청이
몰리며 웹 프로세스가 `MemoryMax=512M` 캡을 넘겨 서비스 전체가 멈춘 사고가 있었다.
그래서 요청 경로는 항상 가벼운 두 가지만 한다: `finance_jobs`에 작업 행 등록,
결과 폴링. 실제 무거운 작업(DART/EDGAR 호출, 파생지표 계산, xlsx 생성)은 전부
별도 워커 프로세스(더 큰 메모리 예산)에서 돈다.

---

## 4. 데이터 모델

데이터는 두 계층으로 나뉜다.

### 4.1 PostgreSQL — 상태·이력 데이터 (10개 테이블)

| 스키마.테이블 | 역할 |
|---|---|
| `public.users` | 인증만 — username, 비밀번호 해시, role |
| `customer.profiles` | PII(개인정보) 분리 보관 — email, google_sub, 동의 타임스탬프 |
| `public.sessions` | 세션 |
| `public.finance_cache` | (market, ticker) 단위 분석 결과 캐시 — 실질적 서비스 데이터 |
| `public.finance_jobs` | 재무제표 취득 작업 큐 |
| `public.user_views` | 사용자별 "최근 조회" 이력 |
| `public.deep_usage` | LLM 보조조사 폴백 일일 사용량(24시간 롤링) |
| `public.audit_log` | 감사로그(로그인/분석 등, 비밀번호는 절대 미기록) |
| `public.password_reset_tokens` | 비밀번호 재설정 토큰(SHA-256 해시로만 저장) |
| `public.site_settings` | 운영자 표시정보(약관·개인정보처리방침용) |

캐시 무효화는 두 축이다 — 분기가 바뀌면(`period_key`) 자동 갱신, 계산 로직을
고치면(`CALC_VERSION`, 현재 **18**) 강제 무효화.

### 4.2 파일시스템 — 재생성 가능한 참조 캐시 (DB 아님)

| 파일 | 용도 |
|---|---|
| `corpcode.xml` | DART 전체 상장법인 목록(약 30MB) |
| `listed_corps.json`, `kind_listed.json` | 국내 종목 검색 인덱스 |
| `sec_tickers.json`, `us_listed.json` | 해외(SEC) 종목 검색 인덱스 |

전부 DART/SEC API에서 최초 실행 시 자동 재생성되므로 저장소(git)에 포함하지
않는다.

### 4.3 Excel 산출물

실제 `.xlsx` 파일은 디스크에 쓰고, PostgreSQL에는 경로(`finance_cache.xlsx_path`)만 문자열로 저장한다 — 파일 실물이 DB 안에 들어있지 않다.

---

## 5. 기능 명세

`webapp/finance.py`에 선언된 표 구조(`ANNUAL_ROWS`/`CASHFLOW_ROWS`/`QUARTERLY_ROWS`/
`QUARTERLY_CF_ROWS`/`SHAREHOLDER_ROWS`/`VALUATION_ROWS`/`SUMMARY_ROWS`) 기준.

- 5개년 연간 + 12분기 재무제표(손익계산서·재무상태표)
- 현금흐름 세분화: 영업/투자/재무/환율효과
- 배당, 자사주, 유통주식수
- 밸류에이션: PER, PBR, PSR, FCF Yield
- 투자 스코어카드(5축, 축당 0~2점, 총 10점)
- Rule of 40(매출성장률 + FCF마진) — 은행·보험·지주 등 이 지표가 무의미한 업종은
  자동 판별해 미표시
- 전체 분석 결과의 Excel(.xlsx) 다운로드

인증·계정 관련(재무분석 기능이 의존하는 최소 스캐폴딩): 로그인, 회원가입, 비밀번호
찾기/재설정, Google OAuth 로그인(자격증명 미설정 시 자동 숨김), `/terms`,
`/privacy`.

---

## 6. 기술 스택 및 의존성

| 구분 | 내용 |
|---|---|
| 웹 프레임워크 | FastAPI + Jinja2, uvicorn |
| DB | PostgreSQL(peer 인증, 비밀번호 없음) |
| 리버스 프록시 | Caddy(자동 HTTPS) |
| 레이트리밋 | slowapi |
| 비밀번호 해시 | argon2-cffi |
| 국내 데이터 | DART OpenAPI(무료 키 필요) |
| 해외 데이터 | SEC EDGAR(키 불필요, User-Agent에 실연락처 필수) |
| 국내 시세(옵션) | 공공데이터포털 금융위원회 API(`DATA_GO_KR_KEY`), 미설정 시 스크래핑 폴백(§8 한계 참고) |
| 메일 발송(옵션) | AWS SES(boto3, `python3-boto3` 시스템 패키지로 별도 실행 — venv 아님) |
| LLM 보조조사(옵션) | 외부 에이전트 툴체인(`/home/ubuntu/.hermes/` 경로 참조) — 이 저장소 범위 밖 |

전체 목록은 `requirements.txt` 참고.

---

## 7. 배포 구성 — 단일 서버 모델

현재 시스템 구성은 별도 검증계 없이 단일 서버 배포를 전제로 한다.

```bash
sudo apt install postgresql-17 caddy python3-venv python3-boto3 git
git clone <this-repo> /opt/webui/app
python3 -m venv /opt/webui/venv
/opt/webui/venv/bin/pip install -r requirements.txt
sudo -u postgres createuser ubuntu
sudo -u postgres createdb -O ubuntu webui
psql -U ubuntu -d webui -f schema/001_init.sql
# deploy/systemd/*.service 를 /etc/systemd/system/ 로 복사 후 활성화
# deploy/caddy/Caddyfile.example 을 참고해 도메인 반영
```

상세 절차는 `README.md`의 Setup 섹션을 참고.

---

## 8. 환경 변수

| 변수 | 필수 여부 | 미설정 시 | 역할 |
|---|---|---|---|
| `APP_BASE_URL` | 아니오 | `http://localhost:8000` | OAuth 리디렉션, security.txt, 비밀번호 재설정 링크에 쓰이는 배포 주소 |
| `SEC_USER_AGENT` | 실사용 시 필수 | 플레이스홀더 | SEC fair-access 정책상 실연락처 이메일 필수 — 없으면 SEC가 차단할 수 있음 |
| `DART_API_KEY` | 국내 데이터 필수 | 없음 | opendart.fss.or.kr 무료 발급 키 |
| `DATA_GO_KR_KEY` | 아니오(권장) | 없음 | 미설정 시 국내 시세가 스크래핑 폴백으로 전환됨(§9 참고) |
| `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` | 아니오 | 없음 | 미설정 시 구글 로그인 버튼 자체가 숨겨짐(비활성이 아니라 미노출) |
| `SES_FROM_EMAIL`/`EMAIL_RECIPIENTS`/`AWS_REGION`/`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` | 아니오 | 없음 | 메일 발송·운영 알림. 미설정 시 발송만 생략(기능 자체는 계속 동작) |

전체 예시는 `deploy/env/app.env.example` 참고.

---

## 9. 현재 코드 한계 

- 소규모 배포 전제. 소수 사용자 기준으로 운영되던 코드다 — 대량 트래픽 대비
  부하테스트·하드닝이 되어 있지 않고, 커넥션 풀·메모리 캡·작업 큐 크기도 그
  규모에 맞춰져 있다.
- LLM 보조조사 폴백은 외부 툴체인 의존. DART·EDGAR 경로(전체 조회의 절대다수)는
  이 저장소만으로 완결되지만, 두 소스 모두에 없는 종목의 옵트인 "심층분석" 경로는
  `worker/finance_worker.py`가 참조하는 외부 에이전트 스킬 체계 없이는 동작하지
  않는다.
- 한국어 코드 주석 + 영어 공개 문서. 코드 주석·커밋 메시지는 한국어, README 등
  공개 스캐폴딩은 영어로 작성돼 있다(이 개발 계획서는 예외 — 한국어 작업 이력을
  기준으로 남기는 내부 참고 문서 성격이라 한국어로 작성했다).

---

## 10. 향후 과제 (제안, 확정된 계획 아님)


- 검토중