# 섬 전체 자동 곡선 검토 도구

> 기본 작업 축척 **1:10,000,000 = 2,645.83m/CSS px (96 CSS dpi)**. 별도 축척은 `--scale-denominator`로 명시한다. 현재 전용 CLI는 점 수·면적·이격 기준으로 저장을 막거나 여러 안을 선별하지 않고 화면에서 맞춘 첫 결과를 후보로 저장한다. 이전 시험 설정이나 사례 숫자는 과거 결과다. [배치 사용법](world-boundary-batch.md) 참고.

`whole_island_screen.py`는 이미 확인한 작은 섬을 한 덩어리로 작업한다. 현재 폴리곤과 World Polygons 11.4 양쪽에서 같은 내부 좌표로 섬을 찾고, 원자료의 닫힌 윤곽 전체를 목표 화면 축척에 맞춰 곡선으로 근사한다. 원자료 꼭짓점을 먼저 삭제하거나 위성사진을 사용하지 않는다. 저장 좌표는 최종 곡선을 기준으로 줄인다.

## 실행

```powershell
$g = 'D:/dev/PandoLab/.library-data/boundary-edition-20261210/europe-greece'
python tools/gis/lsib/whole_island_screen.py --viewer "$g/greece-velopoula-light.geojson" --gpkg D:/dev/PandoLab/.library-data/lsib-rebuild-world.gpkg --owner GRC --point 24.706 37.611 --compare "$g/natural-curves-review/gyaros-soft-review.geojson" --out "$g/whole-island-review-next"
```

`--point`는 두 자료에서 같은 섬 내부라는 것을 확인한 경도·위도다. `--compare`는 선택이고, 앞선 후보를 같은 투영·범위·배율로 나란히 보려는 경우에만 준다. `--profile`은 선택이며, 이 도구의 시험 설정을 JSON으로 재현하거나 변경할 수 있다. 기본 시험은 200m/CSS px에서 굽이와 저장 오차를 비교한다. 모든 해안의 확정 공통값은 아니다. 기존 Python GIS 환경의 NumPy, SciPy, Shapely가 필요하다.

- `candidate.geojson`: 선택한 섬만 바꾼 전체 객체 후보. 다른 섬은 그대로.
- `comparison.svg`: 원본, 앞선 후보(지정 시), 자동 후보를 같은 배율로 비교.
- `receipt.json`: 입력 해시, 원자료 대응, 설정, 점 수, 꺾임, 면적과 원자료 편차.

공유 LSIB 선을 건드리는 섬, 구멍이 있는 폴리곤, 내부 좌표가 모호한 경우, 기존 형상과 원자료의 겹침이 부족한 경우는 보류한다. 큰 위치 이동으로 내부 좌표를 공유할 수 없는 섬도 자동으로 추정하지 않는다. 후보가 점 수·면적·편차·위상 한도를 못 맞추면 보류하며, 짧은 해안 조각만 고치는 방식으로 대체하지 않는다. 결과 디렉터리는 새로 만들어야 한다. 원본·기본 Viewer·데이터 핀은 건드리지 않는다.
