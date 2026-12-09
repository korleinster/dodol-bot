# DB 스키마 명세

SQLite 단일 파일 (`bot.db`). 기존 스케줄/보스/기여 테이블은 유지하며,
M44/W8 keeps the existing tables and additively scopes bridge events, command
audits, and component claims to bot numbers 001–004.

---

## guild_config

봇이 배치된 서버(길드)의 채널 설정.

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `guild_id` | INTEGER | Discord 서버 ID |
| `bot_number` | INTEGER | 봇 번호 (001, 002, ...) |
| `text_channel_id` | INTEGER | 명령/알림 텍스트 채널 ID |
| `voice_channel_id` | INTEGER | TTS 음성 채널 ID (없으면 NULL) |

- PK: `(guild_id, bot_number)`
- `소환 뚠뚠봇001` 명령 시 대상 서버를 UPSERT하고 다른 서버의 같은
  봇 채널 ID를 NULL로 만든다.
- 서버 이동 시 `bosses`, `schedules`, `contributions`, `botam_reset_backup`의 길드 연결을 한
  `BEGIN IMMEDIATE` 트랜잭션에서 대상 서버로 변경한다. 대상에 기존 데이터가
  있거나 기본 보스 동기화·stale 일정 복구가 실패하면 전체 롤백한다.
- 대상 `guild_config`는 기본 보스 동기화와 stale 일정 복구가 성공할 때까지
  비활성(NULL 채널)으로 유지되고, commit 뒤에만 활성 채널 바인딩을 가진다.
- 나가기 명령은 채널 ID만 NULL로 만들고 다른 테이블을 삭제하지 않는다.

---

## bosses

등록된 보스 목록. 기본 보스(is_default=1)는 서버 최초 소환 시 자동 삽입.

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `id` | INTEGER | PK (자동 증가) |
| `guild_id` | INTEGER | 소속 서버 ID |
| `bot_number` | INTEGER | 소속 봇 번호 |
| `name` | TEXT | 보스 이름 |
| `aliases` | TEXT | 별칭 목록 (JSON 배열, 예: `["돌크","크루마"]`) |
| `respawn_seconds` | INTEGER | 리스폰 주기(초). 고정 보스는 NULL |
| `fixed` | INTEGER | 고정 일정 보스 여부 (0/1) |
| `fixed_days` | TEXT | 요일 (콤마 구분, 월=0~일=6). 고정 보스만 사용 |
| `fixed_time` | TEXT | 시각 (콤마 구분 `HH:MM`). 고정 보스만 사용 |
| `spawns_on_open` | INTEGER | 서버오픈 연동 여부 (0/1) |
| `open_delay_seconds` | INTEGER | 서버오픈 후 첫 등장까지 지연(초) |
| `auto_schedule_seconds` | INTEGER | 미입력 자동 예약 유예시간(초). 기본 600(10분) |
| `open_time_seconds` | INTEGER | 미사용 (예약 컬럼) |
| `is_default` | INTEGER | 기본 보스 여부 (소스 수정으로만 변경 가능) |

- UNIQUE: `(guild_id, bot_number, name)`

### fixed_days / fixed_time 예시

| 보스 | fixed_days | fixed_time |
|---|---|---|
| 타이런트 | `"2"` | `"22:30"` |
| 셀리호든 | `"4"` | `"19:00"` |
| 월드 보스 | `"0,1,2,3,4,5,6"` | `"12:00,20:00"` |
| 오만/신념의 탑 보스 | `"0,1,2,3,4,5,6"` | `"19:00"` |

---

## schedules

보스 출현 예약 목록.

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `id` | INTEGER | PK (자동 증가) |
| `guild_id` | INTEGER | 소속 서버 ID |
| `bot_number` | INTEGER | 소속 봇 번호 |
| `boss_name` | TEXT | 연결된 보스 이름. 임의 예약은 NULL |
| `content` | TEXT | 알림 표시 텍스트 |
| `scheduled_at` | TEXT | 예약 시각 (ISO 8601, KST) |
| `is_fixed` | INTEGER | 고정 보스 예약 여부 (0/1) |
| `miss_count` | INTEGER | 누적 미입력 횟수 |
| `warned_5min` | INTEGER | 5분 전 알림 발송 완료 (0/1) |
| `warned_1min` | INTEGER | 1분 전 알림 발송 완료 (0/1) |
| `notified` | INTEGER | 정각 알림 발송 완료 (0/1). 1이면 처리 종료 |
| `delivery_retry_after` | TEXT | 명시적 Discord 5xx의 다음 재시도 가능 시각. 성공/종료 시 NULL |
| `delivery_retry_count` | INTEGER | 현재 전송 단계의 5xx 재시도 횟수 |
| `delivery_error_code` | TEXT | 안전한 전송 종료/대기 코드. 예: `DISCORD_SERVER_ERROR_WINDOW_EXPIRED` |
| `created_at` | TEXT | 생성 시각 |

- UNIQUE 제약 없음 → 중복 방지는 코드 레벨에서 처리
- `notified=1`인 행은 자동 미입력 처리 대상이 됨
- `notified=1`이고 `scheduled_at`이 30일 이상 지난 행은 매일 자동 삭제 (`cleanup_old_schedules` 태스크)
- W15 reconciliation은 `BEGIN IMMEDIATE` 안에서 일반/고정 보스별 earliest
  due/future pending 행만 유지한다. 임의 예약은 서로 다른 사용자 예약이므로
  이 중복 제거 대상이 아니다.
- reconciliation 기준 시각 `r`에서 `scheduled_at < r - 15초`인 pending 행은
  무음 완료된다. 정확히 15초 전 행은 정각 전달 유예 창에 남는다.

### 예약 상태 흐름

```
INSERT (notified=0, warned_5min=0, warned_1min=0)
  → warned_5min=1  (scheduled_at까지 90~330초 남았을 때)
  → warned_1min=1  (60~90초 남았을 때)
  → notified=1     (60초 이내 또는 경과 후)
```

명시적 Discord 5xx만 조건부 claim을 되돌리고 `delivery_retry_after`를 기록한다.
retry는 최대 5회이며, 다음 retry 시각이 `scheduled_at + 15초`를 넘으면
`notified=1`을 유지하고 window-expired 오류 코드로 종료한다. 결과가 불명확한
전송 오류는 중복 방지를 위해 claim을 되돌리지 않는다.

---

## contributions

컷 처리자 기여 기록. `초기화` 명령 시 일반·임의 예약과 함께 백업 후 삭제됨.

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `id` | INTEGER | PK (자동 증가) |
| `guild_id` | INTEGER | 소속 서버 ID |
| `bot_number` | INTEGER | 소속 봇 번호 |
| `user_id` | INTEGER | Discord 유저 ID |
| `username` | TEXT | 처리 시점의 표시 이름 (닉네임 변경 대비) |
| `boss_name` | TEXT | 컷 처리한 보스 이름 |
| `cut_at` | TEXT | 컷 처리 시각 (ISO 8601, KST) |

- 텍스트 명령(`체르 컷`) 및 버튼(`✅ 컷`) 모두 기록됨
- 시즌/기간 구분 없음 — 초기화 전까지 누적

---

## botam_reset_backup

공유 `bot.db`에 보관하는 최신 초기화 직전 백업이다.

| 컬럼 | 타입 | 설명 |
|---|---|---|
| `guild_id` | INTEGER | Discord 서버 ID |
| `bot_number` | INTEGER | 봇 번호 |
| `saved_at` | INTEGER | 백업 시점의 Unix 타임스탬프(초) |
| `payload` | TEXT | 일반·임의 예약 및 이력과 컷 기여 기록의 JSON |

- PK는 `(guild_id, bot_number)`이며 초기화마다 같은 행을 갱신한다.
- 백업 갱신과 운영 기록 삭제는 하나의 `BEGIN IMMEDIATE` 트랜잭션에서 커밋된다.
- 복원도 같은 방식으로 현재 기록 삭제와 백업 기록 삽입을 함께 커밋한다. 스케줄러가 가지고 있는 이전 예약 ID와 겹치지 않도록 새 ID를 발급한다.

---

## web_broadcast_event (additive)

The append-only web mirror is isolated by `bot_number + guild_id`.

| Column | Type | Description |
|---|---|---|
| `event_type` | TEXT | `generic`, `boss_warning_5m`, `boss_warning_1m`, `boss_spawn`, or `reservation` |
| `boss_name` | TEXT | Bounded boss name for structured boss events; otherwise NULL |

These fields support Web Push filtering without changing Discord message
content. Existing rows migrate to `event_type='generic'`; they remain visible
in the normal web feed but are never treated as push-worthy boss events.

---

## M44 component action claims (additive)

The component-action dispatcher uses a separate idempotency record so a web
retry or a Discord double-click cannot repeat a state change. Exact column names
are implementation-owned, but each row must retain the following bounded
fields:

| Field | Purpose |
|---|---|
| request/action ID | Client retry identity and Discord interaction correlation |
| guild/message/custom-ID claim key | Message-level cut/miss claim or default `message_id + custom_id` claim |
| actor type/reference | `web_guest`, `owner`, or Discord actor reference; never raw credentials |
| status | queued, succeeded, failed, or already processed |
| safe result/error fields | Bounded user-facing outcome and retry guidance |
| created/updated timestamps | Retention and audit ordering |

The claim key is unique. A duplicate request with the same payload returns the
recorded outcome; a conflicting payload is rejected. The table must never store
passwords, cookies, bridge signatures, HMAC secrets, or traceback text.

Button registration metadata is not inferred from this SQLite history. The
running dispatcher remains the source of truth for `custom_id`, handler,
`style`, `disabled`, `actionable`, and mandatory `allowNonAdmin`; an unknown or
policy-less component is inert.

Botam access profiles are the credential boundary. Each profile stores one
`bot_number` (1–4), one guild, and a scrypt password hash/salt. Passwords are
bot-specific and are never stored in bridge or component records. Bridge event,
command, and component rows include bot scope so a guest authenticated for one
profile cannot read or mutate another bot's state.

---

## 테이블 간 관계

```
guild_config (guild_id, bot_number)
    ↑ JOIN
bosses (guild_id, bot_number, name)
    ↑ boss_name 참조 (외래키 제약 없음)
schedules (guild_id, bot_number, boss_name)
contributions (guild_id, bot_number)
```

- 외래키 제약은 설정되지 않음 — 보스 삭제 시 관련 예약은 자동 삭제되지 않음

---

## 마이그레이션

`init_db()` 호출 시 실행. `ALTER TABLE ... ADD COLUMN`을 try/except로 감싸 이미 존재하는 컬럼은 무시.

적용 대상:
- `bosses.is_default`
- `bosses.fixed_days`
- `bosses.fixed_time`
- `schedules.warned_5min`
- `schedules.warned_1min`
