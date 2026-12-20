# 1912년 외곽 국경 현대 좌표 적용 작업판

사용자의 현대 국경선 기반 외곽선 교체 요청에 따라, 제2차 1912년 작업판의 외곽선을 현대 중국·몽골 합집합의 실제 WGS84 표시 경계와 정렬했다. 현대 중국·몽골 및 대만 도서 형상은 기존 비교 데이터의 형상 버전이 현재 개발 데이터 핀 f99d4eab2eeae70057feef3e78716372c27d755b에서도 동일함을 확인하였다. 중국·몽골의 내부 과거 구획은 유지했다. 금문·마쭈 등 당시 푸젠 귀속 도서는 현대 도서 형상을 반영했다.

- 50km² 이상 차이 면 중 114개 교체, 예외 66개 유지. 50km² 미만 슬리버를 포함하면 교체 6,173개, 예외 280개 연결 형상.
- 실제 추가 25,659.664321 km², 제거 21,795.206119 km².
- 원래 197개 검토 ID 기준 현대선 정렬 120, 역사·분쟁·시대 변경 예외 66, 물리 육지 참조 10, 금문 역사 귀속 별도 적용 1.
- 31개 행정 폴리곤, 목표 영역 잔여 공백 0.00000716 km², 초과 0.00003654 km², 중복 0 km² 수준. 공통 역사 내부 면 배분 차이 0.1413002 km²는 작은 수치/교차점 변화이며 전체 역사 면적 대비 극히 작다.
- 외곽선 변경 면 부여 시 기존 행정면과 가장 길게 맞닿는 면을 우선했고 분리 도서는 가장 가까운 기존 행정면을 참조했다. 예외는 구획을 임의로 자르지 않고 기존 차이 연결면 전체를 유지하는 방식이다.
- 과거 사건과 현대선 차이를 구분할 필요가 있어 투바·파미르·인도/파키스탄/부탄 변경, 버마 북부와 역사 미획정 변경, 아무르/아르군 섬 조정, 백두산·두만강 일부, 홍콩·마카오 조차 및 식민지 시기의 차이, 당시 해안 자료와 불일치하는 이전 후보를 예외로 유지했다. 이 구역의 선이 1912년 실효 지배로 확정됐다는 의미는 없다.
- 로컬 검토 화면에서 31개 폴리곤, 197개 조사 행, 180개 큰 교체/예외 면, 현대선 정렬 120개, 작업판 전환과 12월 표시를 검증했다. 페이지 오류 없음. PandoLab 정식 builtin-world 런타임은 변경하지 않았다.

## 출처

[Virtual Shanghai 행정 구획 CC0](https://www.virtualshanghai.net/Data/Tables?ID=198), [중인 국경 공식 보고 1961](https://nehruarchive.in/documents/report-of-the-officials-of-the-governments-of-india-and-the-peoples-republic-of-china-on-the-boundary-question-14-february-1961-lvxj9k), [중러 국경 협의 및 도서 문제](https://www.cna.org/CNA_files/PDF/DOP-2018-U-018184-Final.pdf#page=18), [중국-버마 변경 연구](https://www.cambridge.org/core/journals/modern-asian-studies/article/legal-mediators-british-consuls-in-tengyue-western-yunnan-and-the-burmachina-frontier-region-18991931/10E2185FF8B753057432E2AA99ECF1A7), [투바 1911–1912](https://www.tuva.asia/journal/issue_19/6514-vasilenko.html), [금문 역사](https://www.kinmen.gov.tw/en/cp.aspx?n=22D15C7FFDA4350D).

이 결과는 현대 좌표 기반 작업용 1912년 지도 판본이며 사료로 검증된 연대별 실효지배 경계 정본과 구별한다.

