# 본토·공유 국경 및 전 세계 후보 병렬 생성

## 1:1,000만 화면에서 작업하고 바로 저장

섬과 본토/공유 국경 전용 도구는 기본 **1:10,000,000 (96 CSS dpi)**으로 실행한다.
환산식은 `10,000,000 × 0.0254 / 96 = 2645.833333 m/CSS px`이다.
96dpi는 CSS 환산 기준이며 실제 모니터의 물리 해상도를 뜻하지 않는다.
기존 프로필의 200m/픽셀을 그대로 쓰지 않는다. 별도 축척은 전용 CLI의 `--scale-denominator`로 명시한다.
저장 기록과 비교 지도에 실제 작업 축척을 표시한다. 비교 지도의 확대는 작업 축척을 바꾸지 않는다.

**기존 폴리곤의 모양, 꼭짓점 위치·개수·밀도를 맞추지 않는다.** 원본 벡터를 먼저 목표 화면 좌표로 옮긴 뒤 그 화면에서 읽히는 선에만 3차 곡선을 맞춘다. 기존 형상은 교체 대상 식별, 고정 접합점, 양쪽 공유선, 변경 범위 밖 보존 및 비교에만 쓴다.
저장용 점은 화면상 곡선 재현 오차를 기준으로 적는다. 기본 설정은 첫 스플라인 강도와 첫 화면 오차값을 사용한다.
결과 형상을 곧바로 로컬 검토 폴더에 저장한다. 기존 점 수, 원본과의 거리, 면적 차이는 기록이며 해당 수치로 저장을 거르지 않는다.
원본 덮어쓰기, 확인되지 않은 개체 교체, 무효 형상 저장, 공유선의 양쪽 불일치는 허용하지 않는다.
전 세계 작업은 `world_boundary_batch.py` 하나로 실행한다. 각 항목은 `kind`를 생략하거나 `screen`으로 두고 입력만 지정한다. `viewer/gpkg/owner/point`는 섬 외곽, `case`는 단일 해안이나 공유선·역사 구간으로 자동 분기한다. 기존 `island`, `mainland`는 이전 작업표 호환용이다. 범용 `modern`, `historical`은 `diagnosticOnly: true`를 명시한 진단에만 실행된다.

`mainland_boundary_screen.py`는 출처와 접합점이 확인된 열린 경계 구간을 목표 화면 축척으로 옮겨 곡선을 맞춘다. 섬 전체 작업은 `whole_island_screen.py`를 사용한다. 두 도구 모두 표시 후보만 별도 폴더에 만든다.

## 본토 작업 파일

```powershell
python tools/gis/lsib/mainland_boundary_screen.py --case case.json --out review-case
```

- `before`: 교체할 연속적인 기존 좌표열. 실제 Viewer 좌표에 들어 있는 끝점만 허용한다. `reference`: 같은 구간의 검증된 원자료 좌표열. 지리적 좌표는 경도, 위도 순이다.
- `owners`는 해안 한 객체 또는 공유 국경 양쪽 두 객체의 배열. `countries`는 객체 ID로 찾을 수 있는 기존 `geometry`의 사전이다. 해당 인접 객체도 넣어야 범위 안에서 겹침을 확인할 수 있다.
- `fixed`는 양 선에서 고정할 지점이다. 삼국 접점, 법정 직선의 꺾임, 중요한 하천·해안 접합점을 넣는다. `protectedWater`에 확인된 수역 폴리곤, `protectedPoints`에 육지·물 분류를 유지할 좌표를 넘길 수 있다. 지정하지 않은 수로의 사실 관계까지 자동으로 증명하지는 않는다.
- `profile`: `metresPerCssPixel`, `smoothingPx`(여러 시험 강도의 배열), `chordErrorPx`, `maxAnchorOffsetM`, `maxMatchOffsetM`, `maxSourceOffsetM`, `maxVertices`. 모든 입력은 확인된 원자료에 대해 후보 검토에만 사용한다.
- `source`: `edition`, `refs`(HTTPS 근거 목록). 실제로 다른 역사 국경은 `historicalPeriod`의 `validFrom`·`validTo`, 같은 시기를 덮는 원자료 날짜, 독립 근거 두 건을 준비한다. 도구는 날짜 범위와 서로 다른 호스트만 검사하므로 출처의 실질적 독립성은 사전에 검증한다.
- 현대와 같은 구간은 `unchangedVariants`에 넣는다. 각 항목의 `id`, 해당 판의 `countries`·`owners`, `geometryBindings`을 제공한다. 기존 공유 좌표열이 정확히 일치할 때만 한 번 만든 좌표를 모든 판에 같이 사용한다. 한 판만 실패해도 해당 묶음을 보류한다.

## 섬과 본토를 같은 작업표에서 병렬 실행

```powershell
python tools/gis/lsib/world_boundary_batch.py --manifest batch.json --out world-review --jobs 4
```

`batch.json`은 `{"schemaVersion":1,"tasks":[...]}` 형식이다. 각 작업은 고유한 `id`와 다음 `kind` 중 하나를 쓴다.

| kind | 입력 |
| --- | --- |
| `island` | `viewer`, `gpkg`, `owner`, `point`. 선택: `compare`, `profile`, `variants`. |
| `mainland` | `case`: 위 본토 해안 또는 공유 국경 작업 파일. |
| `historical` | `case`: 별도로 검증한 역사 표시 형상의 기존 `historical-detail` 매니페스트. |

섬의 선택 입력 `variants`는 `id`, `viewer`, `viewerSha256`, `validFrom`, `validTo`의 목록이다. 현대 섬과 좌표가 정확히 같은 역사 형상에만 같은 결과를 복사한다. 실제로 다른 역사 섬은 현대 WP 데이터로 대체하지 않고 역사 원본을 `historical-detail`로 처리한다.

경로는 매니페스트 파일 기준 상대 경로나 절대 경로다. 입력 해시와 완료 산출물 해시가 같으면 재검사 후 결과를 재사용한다. 전 세계 동시 실행은 겹치지 않는 별도 검토 결과를 병렬 생성한다는 뜻이며, 원본 파일에 병렬로 쓰거나 결과를 자동 병합하지 않는다. 중복 작업 키·동일 좌표의 중복 경계는 거부한다. 중간에 닫아도 완성된 작업의 폴더는 남고, 같은 명령을 다시 실행하면 나머지만 이어진다. 입력이 달라지면 기존 결과를 덮어쓰지 않고 새 출력 폴더를 사용한다. 작업 목록에 없는 구간, 확인되지 않은 대응, 공유선이 한쪽만 있는 입력은 자동으로 만들거나 반영하지 않는다.
