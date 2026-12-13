# SurveyHybridMLP 재측정 (2026-12-13, 클라우드 컨테이너)

`results/survey_hybrid/`는 기말보고서가 인용한 실행의 결과다(SQLite 3.45.1 환경, 서버 측정 1회).
이 폴더는 보고서를 검증하면서 다른 클라우드 컨테이너에서 같은 스크립트를 다시 돌린 결과다.
스크립트는 서버 측정을 3회 반복하고 torch 없이 1회 더 재도록 고친 판이다.
실행 명령은 `python scripts/survey_hybrid_mlp_and_e2e_bench.py`(기본 출력 폴더)이고, 결과 파일을 이 폴더로 옮겼다.

- 모델 비교 수치(NDCG·정합률·95% 구간·검증 격자)는 두 실행이 완전히 같다. 학습 시간 열만 다르다.
- 서버 추천 응답 p95는 3회 측정에서 19.21·20.83·20.17 ms였다. 보고서 실행은 21.19 ms였다.
- 서버 메모리(VmRSS)는 준비 직후 683 MB였다. 보고서 실행은 677 MB였다.
- torch 가져오기를 막고 같은 명령으로 띄우면 서버 메모리는 213 MB였고, 추천 목록은 같았다.
- 메모리 구성으로 보면 약 470 MB가 torch다. 서비스는 torch 없이 돈다(`requirements-web.txt`).
- 환경: Python 3.13.18, NumPy 2.5.5, pandas 3.1.1, SciPy 1.18.1, scikit-learn 1.9.1, PyTorch 2.15.0, FastAPI 0.165.0, uvicorn 0.54.0, SQLite 3.53.1, CPU 4개.

주의: 이 재측정은 시드별 카탈로그 수정 전의 스크립트로 돌렸다.
그래서 seed 20261023 행은 기본 카탈로그로 계산한 이전 값이다.
시드별 카탈로그로 다시 계산한 모델 비교는 `results/survey_hybrid_seedcatalog/`에 있다.
서버·메모리·SQLite 측정은 카탈로그와 관계없다.

같은 검증에서 보고서 4.6의 재현 명령(학습, `reproduce_report.py`, `reproduce_extensions.py`, `course_models_comparison.py`)도 깨끗한 복제본에서 다시 돌렸다.
네 명령 모두 정상 종료했고, 커밋된 결과와 지표 값이 모두 같았다. 실행 시간, 생성 시각, 환경 버전 기록만 달랐다.
