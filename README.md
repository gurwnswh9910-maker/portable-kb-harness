# Portable KB Harness

Codex 대화에서 프로젝트별 Markdown 지식베이스를 관리하는 Python 하네스입니다. 입력 훅이 대화를 접수하고, 예약 작업이 완료된 대화에서 결정·정정·출처를 추출합니다. 문서 단위 처리 모드에서는 같은 주제에 관한 대화를 묶고 관련 주제 문서와 회의 문서를 함께 갱신할 수 있습니다.

## 설치

Python 3.11 이상 및 로그인된 Codex app-server가 필요합니다. 압축된 대화 로그를 읽을 때에는 Python 3.14의 zstd 또는 설치된 `zstandard`가 필요합니다. 기록·조회 모델은 연결한 Codex 계정의 사용량을 씁니다.

1. 저장소를 내려받고 소스 디렉터리에서 `python install.py`를 실행합니다. 설치기는 사용자 Codex 디렉터리에 훅과 스킬을 설치하고 기존 설정을 백업합니다.
2. Codex의 `/hooks`에서 설치된 훅 정의를 확인하고 승인합니다.
3. 적용할 프로젝트 범위를 사용자 Codex 디렉터리의 `kb-scope.json`에서 지정합니다. 형식은 [범위 설정 예시](scope.example.json)를 따르며, `include_roots`에 로컬 프로젝트의 절대 경로를 넣습니다. 빈 목록은 접근 가능한 로컬 프로젝트 전체에 적용됩니다.
4. 프로젝트 루트에 아래 예시를 `.kb-review.json`으로 저장합니다. 사용할 수 있는 모델은 계정 환경에 맞게 설정합니다.

```json
{
  "enabled": true,
  "kb": "knowledge_base",
  "review_mode": "focused",
  "review_batch_turns": 16,
  "timeout": 600,
  "retry_priority_after": 900,
  "settle_seconds": 1800,
  "ingest_external_agents": false
}
```

Windows PowerShell에서 기본 설치 위치의 예약 작업을 켜고 상태를 확인할 수 있습니다. `CODEX_HOME`을 지정한 환경에서는 해당 위치의 스크립트를 사용합니다.

```powershell
python "$env:USERPROFILE/.codex/hooks/portable-kb-hooks/warehouse_scheduler.py" enable
python "$env:USERPROFILE/.codex/hooks/portable-kb-hooks/warehouse_scheduler.py" status
```

예약 처리를 중지하려면 같은 스크립트에 `disable`을 전달합니다. 프로젝트 KB는 지정한 폴더에, 대기열과 작업별 기록은 프로젝트의 `.codex/kb-review/`에 저장됩니다. 대화 원문과 기록 파일에는 프로젝트의 비공개 정보가 들어갈 수 있습니다.

## 업데이트와 재시도

기존 사용자는 최신 소스에서 `python install.py`를 다시 실행하고 `python verify_install.py`로 설치를 확인합니다. 기존 프로젝트의 `.kb-review.json`은 유지됩니다. 예전에 `"timeout": 420`을 지정했다면 위 예시처럼 600으로 바꾸면 됩니다.

| 설정 | 생략했을 때 | 동작 |
| --- | --- | --- |
| `timeout` | 600초 | 검토 요청 한 번에 10~600초를 허용합니다. 접수 단계는 묶음당 최대 150초이며 예약 실행에서는 남은 시간을 고려해 줄입니다. |
| `retry_priority_after` | 900초 | 재시도 가능 시각을 15분 넘긴 실패 대화를 일반 대기보다 먼저 최대 두 건 처리합니다. `0`이면 재시도 가능 시점부터 우선하고 `null`이면 일반 대화를 먼저 처리합니다. |
| `ingest_external_agents` | `true` | Claude Code와 Antigravity 대화를 프로젝트별로 수집합니다. 위 설치 예시는 이 기능을 끕니다. |

예약 작업은 여러 프로젝트를 순회합니다. 재시도 시각이 지나면 다음 처리 기회에 실행합니다. 저장 전 시간 초과는 시도 횟수를 유지하며 묶음을 나눕니다. 저장이 시작된 작업은 기록된 변경 계획에서 재개합니다. 신선도 경보의 대기 건수에는 분할 대기와 실패 건도 포함합니다.

## 문서 갱신

- `focused` 모드에서는 인사·감사를 사전에 거르고 같은 주제의 대화를 묶습니다. 편집 한도나 예약 실행 시간을 초과한 항목은 다음 검토로 돌립니다.
- 같은 이름의 소제목은 `상위 제목 > 소제목`으로 지정할 수 있습니다. 여전히 여러 곳이 일치하면 편집을 보류합니다. 이전 대화를 재검토할 때 이후 사용자 정정과 적용 범위를 대조합니다.
- 산출물을 직접 확인해야 하는 대화는 심층 검토로 넘깁니다. 보고서당 근거는 최대 12개입니다.
- 접수·검토·조회에 사용할 모델은 `intake_model`, `review_model`, `context_model`로 지정합니다. 기본 모델은 `gpt-6.3-astra`입니다. 접수 모델을 생략하면 지정된 검토 모델을 먼저 사용합니다.

모델 호출 없이 저장소의 회귀 테스트를 실행하려면 `python -m unittest discover -s tests`를 사용합니다.
