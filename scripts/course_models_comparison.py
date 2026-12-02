"""강의 7·10~14주차 내용을 반영한 비교: 딥러닝 추천 모델을 운영안·기존 비교군과 같은 서비스 조건에서 평가한다.

비교 모델(etfrec.course_models): NeuMF(BCE·BPR, 10주차), implicit AutoRec(11주차), GRU 순차 추천(12주차),
Causal Transformer 순차 추천(13주차), LightGCN(14주차).
지표(7주차): NDCG@5·Hit@5에 더해 Precision@5·Recall@5·MRR@5, 커버리지·노출 집중도(지니), 주제 다양성, 선수 단원 위반율.
목적·현재 단계 정합률(보고서 표 9와 4.3절의 두 조건: 현재 기록 그대로, 공통 기초 이수 가정)도 같은 정의로 함께 계산한다.

절차는 scripts/mf_mlp_comparison.py와 같다.
1. 0~1주 자료로 학습하고 2주차 검증 NDCG@5로 모델별 설정을 고른다.
2. 고른 설정으로 0~2주 자료로 다시 학습해 3주차에서 평가한다. 후보, 수준·선수 단원 필터, 정답(다음 주 퀴즈 통과),
   IDCG는 보고서 표 9와 같다. 평가 주 기록은 학습에 쓰지 않는다(순차 모델의 학습 순서도 평가 주 이전 기록만).
3. 운영안(목적 단계 규칙)과의 사용자 단위 짝 차이를 부트스트랩 95% 구간으로 낸다.

운영 정책은 바꾸지 않는다. 이 결과는 기말보고서의 기법 비교와 다음 운영 루프의 후보 검토에 쓴다.

실행: python scripts/course_models_comparison.py --bundle runs/seed42 --out runs/course_models_seed42 [--quick]
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import time

import numpy as np
import pandas as pd

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

from etfrec import course_models as cm
from etfrec.config import K, GuardrailConfig
from etfrec.data import Dataset
from etfrec.evaluation import bootstrap_ci, exposure_stats, make_select, primary_eval, row_metrics, topk_metrics
from etfrec.features import feature_store
from etfrec.pipeline import Bundle
from etfrec.purpose_policy import purpose_stage_algorithm
from etfrec.roadmap import _closure, _units
from etfrec.signals import SignalBank, build_signals
from etfrec.taxonomy import COMMON_CORE
from etfrec.zoo import score_algo

import purpose_stage_evaluation as pse

GRIDS = {
    "NeuMF_BCE": [dict(dim=d, epochs=e, loss="bce") for d in (8, 16) for e in (4, 8)],
    "NeuMF_BPR": [dict(dim=d, epochs=e, loss="bpr") for d in (8, 16) for e in (4, 8)],
    "AutoRec": [dict(hidden=h, corruption=c, epochs=80) for h in (16, 32) for c in (0.0, 0.2)],
    "GRU": [dict(seq=s, epochs=e) for s in ("attempt", "pass") for e in (3, 6)],
    "CausalTransformer": [dict(seq=s, epochs=e) for s in ("attempt", "pass") for e in (3, 6)],
    "LightGCN": [dict(layers=l, epochs=e) for l in (1, 2) for e in (10, 20)],
}
QUICK = {k: v[:1] for k, v in GRIDS.items()}
LABEL = {"PurposeStageRule": "목적 단계 규칙 운영안", "GlobalPopularity": "전체 인기(3주차)", "BehaviourGroupPopularity": "행동 집단 인기",
         "Content": "콘텐츠 기반(4주차)", "UserCFPure": "사용자 CF(5주차)", "ItemCF": "아이템 CF(5주차)", "LegacyValidatedRule": "검증 선택 규칙(3주차)",
         "NeuMF_BCE": "NeuMF·BCE(10주차)", "NeuMF_BPR": "NeuMF·BPR(10주차)", "AutoRec": "AutoRec(11주차)", "GRU": "GRU 순차(12주차)",
         "CausalTransformer": "Causal Transformer 순차(13주차)", "LightGCN": "LightGCN(14주차)"}


def fit(family: str, params: dict, Rw, log_before: pd.DataFrame, n_users: int, n_items: int, seed: int):
    p = dict(params)
    if family.startswith("NeuMF"):
        return cm.neumf(Rw, seed=seed, **p)
    if family == "AutoRec":
        return cm.autorec(Rw, seed=seed, **p)
    if family in ("GRU", "CausalTransformer"):
        seqs = cm.build_sequences(log_before, n_users, p.pop("seq"))
        return cm.sequence_model(seqs, n_items, kind="gru" if family == "GRU" else "transformer", seed=seed, **p)
    if family == "LightGCN":
        return cm.lightgcn(Rw, seed=seed, **p)
    raise ValueError(family)


def score_matrix(model, cands) -> np.ndarray:
    S = model.score(np.repeat(cands.user, cands.L), cands.cand0.ravel()).reshape(cands.R, cands.L).astype(np.float64)
    S = S + cands.jitter                      # 다른 기법과 같은 고정 동점 순서
    S[~cands.valid] = -np.inf
    return S


def run(bundle_path: Path, out: Path, quick: bool = False) -> dict:
    started = time.time()
    out.mkdir(parents=True, exist_ok=True)
    bundle = Bundle.load(str(bundle_path))
    cfg, catalog = bundle.config, bundle.catalog
    seed = int(cfg.seed)
    dataset = Dataset.synthetic(cfg)
    assert dataset.summary()["study_attempts"] == bundle.dataset_summary["study_attempts"]
    guard = GuardrailConfig(prereq_block=True)
    n_items, grids = catalog.n_items, (QUICK if quick else GRIDS)

    F_val = feature_store(dataset.profiles, dataset.log, catalog, cfg.val_week)
    cands_v, lb_v = primary_eval(cfg.val_week, F_val, dataset.log, catalog, guard)
    select_v = make_select(cands_v, lb_v, catalog, K, guard)
    log_v = dataset.log[dataset.log.week < cfg.val_week]
    grid_rows, best, audits = [], {}, []
    for family, grid in grids.items():
        for params in grid:
            t0 = time.time()
            model = fit(family, params, F_val.Rw, log_v, F_val.n, n_items, seed)
            nd = row_metrics(select_v(score_matrix(model, cands_v)), cands_v, catalog.item_topic, K)[0]
            v = float(cands_v.per_user(nd).mean())
            grid_rows.append(dict(family=family, params=json.dumps(params), validation_ndcg=v, seconds=round(time.time() - t0, 2),
                                  final_loss=model.audit.get("final_loss")))
            if family not in best or v > best[family][1]:
                best[family] = (params, v)
        print(f"{family}: 검증 최고 NDCG@5 {best[family][1]:.6f} {best[family][0]}", flush=True)

    log_t = dataset.log[dataset.log.week < cfg.test_week]
    models = {}
    for fam in grids:
        models[fam] = fit(fam, best[fam][0], bundle.store.Rw, log_t, bundle.store.n, n_items, seed)
        audits.append(dict(family=fam, **models[fam].audit))
    existing = {"PurposeStageRule": purpose_stage_algorithm(), **pse.selected_comparators(bundle)}
    needed = {sig for algo in existing.values() for sig in algo.signals}
    cands, lb = primary_eval(cfg.test_week, bundle.store, dataset.log, catalog, guard)
    assert np.array_equal(cands.users, bundle.test_users)
    select = make_select(cands, lb, catalog, K, guard)
    bank = SignalBank(cands)
    build_signals(bank, bundle.reference, lb, catalog, bundle.models, needed=needed)
    masks, stages, whole = pse.stage_membership(catalog, lb)
    # 4.3절 조건: 평가 대상 전원이 공통 기초를 이수했다고 가정(행동 기록은 그대로)
    core = sorted(_closure(catalog, _units(catalog, COMMON_CORE)))
    und = bundle.store.und.copy()
    und[np.asarray(bundle.test_users), :] |= np.isin(np.arange(n_items), core)[None, :]
    cands2, lb2 = primary_eval(cfg.test_week, replace(bundle.store, und=und), dataset.log, catalog, guard)
    select2 = make_select(cands2, lb2, catalog, K, guard)
    bank2 = SignalBank(cands2)
    build_signals(bank2, bundle.reference, lb2, catalog, bundle.models, needed=needed)
    masks2, stages2, whole2 = pse.stage_membership(catalog, lb2)
    missing = catalog.missing_prereq_count(lb.und)
    positive = cands.per_user(np.asarray(cands.full_relevant_count, float)) > 0

    rows, per_user, counts, counts2 = [], {}, {}, {}
    for name in list(existing) + list(grids):
        S = score_algo(existing[name], bank, lb.nu) if name in existing else score_matrix(models[name], cands)
        S2 = score_algo(existing[name], bank2, lb2.nu) if name in existing else score_matrix(models[name], cands2)
        sel = select(S)
        counts2[name] = pse.alignment_counts(row_metrics(select2(S2), cands2, catalog.item_topic, K)[3], masks2, whole2, stages2)
        nd, ht, dv, items = row_metrics(sel, cands, catalog.item_topic, K)
        prec, rec, rr = topk_metrics(sel, cands, K)
        per_user[name] = cands.per_user(nd)
        shown = items >= 0
        viol = (missing[np.arange(len(items))[:, None], np.maximum(items, 0)] > 0) & shown
        ex = exposure_stats(items, cands.n_pool)
        counts[name] = pse.alignment_counts(items, masks, whole, stages)
        pu = {k: cands.per_user(v) for k, v in dict(hit=ht, precision=prec, recall=rec, mrr=rr, diversity=dv).items()}
        rows.append(dict(method=name, label=LABEL[name],
                         selected_params=(json.dumps(best[name][0]) if name in best else "기존 비교군(검증 선택) 또는 고정 운영안"),
                         validation_ndcg=(best[name][1] if name in best else None),
                         ndcg=float(per_user[name].mean()), ndcg_positive_target_users=float(per_user[name][positive].mean()),
                         hit=float(pu["hit"].mean()), precision=float(pu["precision"].mean()), recall=float(pu["recall"].mean()),
                         mrr=float(pu["mrr"].mean()), diversity=float(pu["diversity"].mean()), coverage=ex["coverage"],
                         exposure_gini=ex["exposure_gini"], top1_exposure_share=ex["top1_share"],
                         short_list_rate=float((shown.sum(1) < K).mean()),
                         prerequisite_violation_rate=float(viol.sum() / max(shown.sum(), 1)),
                         stage_alignment_common_core=pse.aggregate(counts[name])["alignment_rate"],
                         stage_alignment_after_common_core=pse.aggregate(counts2[name])["alignment_rate"]))
    paired = []
    for r in rows[1:]:
        m = r["method"]
        diff = per_user["PurposeStageRule"] - per_user[m]
        lo, hi = bootstrap_ci(diff, 500, seed)
        blo, bhi = pse.paired_ratio_ci(counts2["PurposeStageRule"], counts2[m], seed, 500)
        paired.append(dict(reference=m, ndcg_difference=float(diff.mean()), ci_low=lo, ci_high=hi,
                           alignment_after_core_difference=rows[0]["stage_alignment_after_common_core"] - r["stage_alignment_after_common_core"],
                           alignment_after_core_ci_low=blo, alignment_after_core_ci_high=bhi, bootstrap_resamples=500))

    pd.DataFrame(grid_rows).to_csv(out / "Course_Models_Validation_Grid.csv", index=False, encoding="utf-8-sig")
    table = pd.DataFrame(rows)
    table.to_csv(out / "Course_Models_Comparison.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(paired).to_csv(out / "Course_Models_Paired.csv", index=False, encoding="utf-8-sig")
    summary = dict(seed=seed, quick=quick, evaluation_users=int(len(cands.users)), positive_target_users=int(positive.sum()),
                   selected={k: dict(params=v[0], validation_ndcg=v[1]) for k, v in best.items()}, grids={k: len(v) for k, v in grids.items()},
                   protocol=("same candidates, level/prerequisite post-filter, fixed targets and IDCG as Table 9; settings chosen on "
                             "week-2 validation NDCG@5; refit on weeks 0-2; tested on week 3; sequences use only records before the cutoff"),
                   model_audit=audits, methods=rows, paired_vs_policy=paired, seconds=round(time.time() - started, 1))
    (out / "course_models_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
    view = table[["label", "ndcg", "hit", "precision", "recall", "mrr", "coverage", "exposure_gini", "stage_alignment_after_common_core"]]
    print(view.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(f"소요 {summary['seconds']}초")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="모델마다 첫 설정 하나만(동작 확인용)")
    args = parser.parse_args()
    run(args.bundle, args.out, args.quick)
