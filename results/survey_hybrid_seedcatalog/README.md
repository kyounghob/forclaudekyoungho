# SurveyHybridMLP 비교: 시드별 카탈로그로 다시 계산 (2026-12-13)

`python scripts/survey_hybrid_mlp_and_e2e_bench.py --skip-e2e --skip-sqlite --out results/survey_hybrid_seedcatalog`의 결과다.

## 바로잡은 것

합성 데이터의 짧은 단원(8분) 구분은 시드마다 다르다(`Catalog.default(seed)`).

- seed 42: 짧은 단원 28개
- seed 20261023: 짧은 단원 22개

이전 판 스크립트는 두 시드 모두 기본 카탈로그(seed 42)로 신호를 만들었다.
그래서 seed 20261023에서는 66개 중 24개 단원의 짧은 단원 구분이 데이터와 어긋났다.
이 구분은 '모바일 짧은 단원' 신호에 들어간다.
지금 스크립트는 데이터를 만든 카탈로그를 그대로 쓴다(`seed_data`, `tests/test_survey_hybrid.py`).

- seed 42의 수치는 이전과 같다.
- seed 20261023의 운영안은 NDCG@5 0.122274, 정합률(공통 기초 가정) 50.99%, 원래 단계 정합률 62.12%다.
  저장소의 `results/purpose_stage_seed20261023/`(0.1222739, 62.12%)과 `results/goal_stage_seed20261023/`(50.99%)이 같은 값을 낸다.
  이 두 결과는 번들의 카탈로그로 계산한 것이다.

## 이 판에서 더한 것

- 인기순(인기 신호만) 기준선 행
- 원래 학습 단계의 정합률(공통 기초 이수 가정 없음)
- 평가 주 이전 기록이 없는 학습자(seed 42 928명, seed 20261023 910명)의 NDCG@5와 운영안 대비 95% 구간

## 다른 결과 폴더와의 관계

- `results/survey_hybrid/`: 기말보고서가 인용한 첫 실행(서버 실측 포함). seed 20261023 행은 기본 카탈로그로 계산한 값이다.
- `results/survey_hybrid_recheck/`: 같은 스크립트를 다른 환경에서 다시 돌린 서버 재측정. seed 20261023 행은 같은 이유로 이전 값이다.
- 서버 응답 시간·메모리·SQLite 측정은 카탈로그와 관계없다. 서비스 번들은 seed 42이고 그 카탈로그는 기본 카탈로그와 같다.
