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

## 현재 문서 처리 범위

대상 문서를 특정하기 어렵거나 산출물 원본을 읽어야 하는 대화는 기존 검토 방식으로 넘깁니다. 이 공개 스냅샷의 문서 단위 모드는 한 작업의 수정 목록 중 처음 20개를 반영합니다. 인사·감사의 사전 필터는 두 모드에서 공통으로 동작합니다.
