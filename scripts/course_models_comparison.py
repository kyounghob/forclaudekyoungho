"""강의 7·10~14주차 내용을 반영한 비교: 딥러닝 추천 모델을 운영안·기존 비교군과 같은 서비스 조건에서 평가한다.

비교 모델(etfrec.course_models):
- 10주차: NeuMF(BCE·BPR)와 10-1의 GMF 단독·MLP 단독
- 11주차: implicit AutoRec(음성 표본 마스크), 11-2의 양성만 마스크 AutoRec, 11-3의 VAE
- 12주차: RNN·LSTM·GRU(12-2), Selective SSM(12-3)
- 13주차: Causal Transformer(13-2), BERT4Rec(13-3)
- 14주차: 맥락 ID 전용·Context Gate(14-1), LightGCN(14-2), ID 내적·다중 모달(14-3)
지표(7주차): NDCG@5·Hit@5에 더해 Precision@5·Recall@5·MRR@5, 커버리지·노출 집중도(지니), 주제 다양성, 선수 단원 위반율,
전체 인기 추천과 겹치는 비율. 목적·현재 단계 정합률(보고서 표 9와 4.3절의 두 조건: 현재 기록 그대로, 공통 기초 이수 가정)도
같은 정의로 함께 계산한다.

절차는 scripts/mf_mlp_comparison.py와 같다.
1. 0~1주 자료로 학습하고 2주차 검증 NDCG@5로 모델별 설정을 고른다.
2. 고른 설정으로 0~2주 자료로 다시 학습해 3주차에서 평가한다. 후보, 수준·선수 단원 필터, 정답(다음 주 퀴즈 통과),
   IDCG는 보고서 표 9와 같다. 평가 주 기록은 학습에 쓰지 않는다(순차·맥락 모델의 학습 기록도 평가 주 이전만).
3. 운영안(목적 단계 규칙)과의 사용자 단위 짝 차이를 부트스트랩 95% 구간으로 낸다.

추가 점검 두 가지:
- 14-1 맥락: Context Gate를 학습자의 평소 시간대로 점수 낸 것과, 일부러 다른 시간대로 점수 낸 것의 NDCG 차이.
- 14-3 새 단원: 단원 16개(약 25%)를 새 단원으로 보고 학습 기록에서 지운 뒤, 3주차 정답에 새 단원이 있는 학습자에게 새 단원
  후보만 순위를 매긴다(강의의 cold 평가). ID 내적, 다중 모달, 4주차 설명 TF-IDF 콘텐츠 점수, 무작위 순위를 비교한다.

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
import scipy.sparse as sp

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

SEQ_GRID = [dict(seq=s, epochs=e) for s in ("attempt", "pass") for e in (3, 6)]
GRIDS = {
    "NeuMF_BCE": [dict(dim=d, epochs=e, loss="bce") for d in (8, 16) for e in (4, 8)],
    "NeuMF_BPR": [dict(dim=d, epochs=e, loss="bpr") for d in (8, 16) for e in (4, 8)],
    "GMF": [dict(dim=d, epochs=e, loss="bce", mode="gmf") for d in (8, 16) for e in (4, 8)],
    "MLP_CF": [dict(dim=d, epochs=e, loss="bce", mode="mlp") for d in (8, 16) for e in (4, 8)],
    "AutoRec": [dict(hidden=h, corruption=c, epochs=80) for h in (16, 32) for c in (0.0, 0.2)],
    "AutoRec_PosOnly": [dict(hidden=h, epochs=e, neg_ratio=0) for h in (16, 32) for e in (40, 80)],
    "VAE": [dict(hidden=h, latent=z, beta=b, epochs=200) for h, z in ((16, 5), (32, 16)) for b in (0.01, 0.1)],
    "RNN": SEQ_GRID,
    "LSTM": SEQ_GRID,
    "GRU": SEQ_GRID,
    "SSM": SEQ_GRID,
    "CausalTransformer": SEQ_GRID,
    "BERT4Rec": SEQ_GRID,
    "Context_ID": [dict(dim=16, epochs=e) for e in (2, 4)],
    "Context_Gate": [dict(dim=16, epochs=e) for e in (2, 4)],
    "LightGCN": [dict(layers=l, epochs=e) for l in (1, 2) for e in (10, 20)],
    "MM_ID": [dict(dim=24, epochs=e) for e in (10, 20)],
    "MM_Gate": [dict(dim=24, epochs=e) for e in (10, 20)],
}
QUICK = {k: v[:1] for k, v in GRIDS.items()}
SEQ_KIND = {"RNN": "rnn", "LSTM": "lstm", "GRU": "gru", "SSM": "ssm", "CausalTransformer": "transformer", "BERT4Rec": "bert4rec"}
LABEL = {"PurposeStageRule": "목적 단계 규칙 운영안", "GlobalPopularity": "전체 인기(3주차)", "BehaviourGroupPopularity": "행동 집단 인기",
         "Content": "콘텐츠 기반(4주차)", "UserCFPure": "사용자 CF(5주차)", "ItemCF": "아이템 CF(5주차)", "LegacyValidatedRule": "검증 선택 규칙(3주차)",
         "NeuMF_BCE": "NeuMF·BCE(10주차)", "NeuMF_BPR": "NeuMF·BPR(10주차)", "GMF": "GMF 단독(10-1)", "MLP_CF": "MLP 단독(10-1)",
         "AutoRec": "AutoRec(11주차)", "AutoRec_PosOnly": "AutoRec 양성만(11-2)", "VAE": "VAE(11-3)",
         "RNN": "RNN 순차(12-2)", "LSTM": "LSTM 순차(12-2)", "GRU": "GRU 순차(12주차)", "SSM": "Selective SSM(12-3)",
         "CausalTransformer": "Causal Transformer 순차(13주차)", "BERT4Rec": "BERT4Rec(13-3)",
         "Context_ID": "맥락 비교용 ID 모델(14-1)", "Context_Gate": "Context Gate 기기·시간대(14-1)", "LightGCN": "LightGCN(14주차)",
         "MM_ID": "ID 내적(14-3)", "MM_Gate": "다중 모달 ID+설명+메타(14-3)"}
COLD_ITEMS = 16                      # 14-3 새 단원 점검: 66개 중 약 25%(강의 예제의 cold 비율 30/120과 같은 수준)
COLD_K = 3


def side_info(catalog, mobile) -> dict:
    meta = np.c_[np.asarray(catalog.X_cat, np.float32), np.asarray(catalog.item_short, np.float32)]   # 주제·수준 + 짧은 단원
    return dict(mobile=np.asarray(mobile), text=sp.csr_matrix(catalog.X_txt), meta=meta)


def fit(family: str, params: dict, phase: dict):
    """phase: Rw(학습 반응 행렬), log(평가 주 이전 기록), n_users, n_items, seed, side(기기·설명·메타), seqs(순서 캐시)."""
    p, seed = dict(params), phase["seed"]
    Rw, n_users, n_items = phase["Rw"], phase["n_users"], phase["n_items"]
    if family.startswith("NeuMF") or family in ("GMF", "MLP_CF"):
        return cm.neumf(Rw, seed=seed, **p)
    if family.startswith("AutoRec"):
        return cm.autorec(Rw, seed=seed, **p)
    if family == "VAE":
        return cm.vae(Rw, seed=seed, **p)
    if family in SEQ_KIND:
        kind = p.pop("seq")
        if kind not in phase["seqs"]:
            phase["seqs"][kind] = cm.build_sequences(phase["log"], n_users, kind)
        return cm.sequence_model(phase["seqs"][kind], n_items, kind=SEQ_KIND[family], seed=seed, **p)
    if family == "LightGCN":
        return cm.lightgcn(Rw, seed=seed, **p)
    if family.startswith("Context_"):
        return cm.context_model(phase["log"], phase["side"]["mobile"], n_users, n_items,
                                kind="id" if family == "Context_ID" else "context", seed=seed, **p)
    if family.startswith("MM_"):
        return cm.multimodal(Rw, phase["side"]["text"], phase["side"]["meta"], kind="id" if family == "MM_ID" else "multimodal",
                             seed=seed, **p)
    raise ValueError(family)


def score_matrix(model, cands) -> np.ndarray:
    S = model.score(np.repeat(cands.user, cands.L), cands.cand0.ravel()).reshape(cands.R, cands.L).astype(np.float64)
    S = S + cands.jitter                      # 다른 기법과 같은 고정 동점 순서
    S[~cands.valid] = -np.inf
    return S


def overlap(items: np.ndarray, ref: np.ndarray, k: int = K) -> np.ndarray:
    """행마다 추천 k개 중 기준 추천(전체 인기)에도 있는 단원의 비율. 적격 후보가 k개 이하인 행은 어느 기법이든 후보를
    전부 보여 주므로, 이 비율은 후보가 k개보다 많은 행에서만 의미가 있다(호출하는 쪽에서 그 행만 평균한다)."""
    same = (items[:, :, None] == ref[:, None, :]) & (items[:, :, None] >= 0)
    return same.any(2).sum(1) / k


def context_check(model, cands, select, catalog, seed) -> dict:
    """14-1: 평소 시간대 대신 다른 시간대(무작위로 고른 나머지 셋 중 하나)를 넣으면 정확도가 떨어지는가."""
    rng = np.random.default_rng(seed)
    other = (model.habitual + rng.integers(1, cm.HOUR_BANDS, size=len(model.habitual))) % cm.HOUR_BANDS
    S_other = np.stack(model.by_band)[other, np.arange(len(other))]
    per = []
    for S in (model.S, S_other):
        nd = row_metrics(select(score_matrix(cm.MatrixScorer(S, {}), cands)), cands, catalog.item_topic, K)[0]
        per.append(cands.per_user(nd))
    diff = per[0] - per[1]
    lo, hi = bootstrap_ci(diff, 500, seed)
    return dict(ndcg_habitual_band=float(per[0].mean()), ndcg_other_band=float(per[1].mean()),
                difference=float(diff.mean()), ci_low=lo, ci_high=hi,
                top5_changes_with_hour_band=model.audit.get("top5_changes_with_hour_band"))


def cold_item_check(Rw, cands, lb, log, week, side, best, seed, n_cold=COLD_ITEMS, k=COLD_K, random_draws=50) -> tuple:
    """14-3 강의의 cold 평가를 이 데이터로 옮긴 것. 강의처럼 새 단원 전체(이미 이해한 단원 제외)에 순위를 매기고,
    정답은 평가 주에 처음 퀴즈를 통과한 새 단원이다. 돌려주는 값: (방법별 행, 새 단원 목록)."""
    rng = np.random.default_rng(seed)
    n_users, n_items = Rw.shape
    cold = np.zeros(n_items, bool)
    cold[rng.choice(n_items, n_cold, replace=False)] = True
    Rc = sp.csr_matrix(Rw).multiply(np.where(cold, 0.0, 1.0)[None, :]).tocsr()
    Rc.eliminate_zeros()
    wk = log[(log.week == week) & log.quiz_pass.astype(bool)]
    passed = np.zeros((n_users, n_items), bool)
    passed[wk.user.to_numpy(), wk.item.to_numpy()] = True
    cand = cold[None, :] & ~np.asarray(lb.und, bool)                     # 행 = 평가 학습자(cands.user와 같은 순서)
    rel = cand & passed[cands.user]
    rows = np.flatnonzero(rel.any(1))
    users = cands.user[rows]
    cand, rel = cand[rows], rel[rows]
    jitter = (np.arange(n_items) * 2654435761 % 1000003) / 1000003 * 1e-7   # 고정 동점 순서
    disc = 1 / np.log2(np.arange(2, k + 2))
    idcg = np.r_[0, np.cumsum(disc)][np.minimum(rel.sum(1), k)]

    def evaluate(S_users):
        S = S_users[users].astype(np.float64) + jitter
        S[~cand] = -np.inf
        top = np.argsort(-S, 1, kind="stable")[:, :k]
        gains = np.take_along_axis(rel, top, 1)
        return float(((gains * disc).sum(1) / idcg).mean()), float(gains.any(1).mean())

    T = sp.csr_matrix(side["text"], dtype=np.float64)
    T = sp.diags(1 / np.maximum(np.sqrt(T.multiply(T).sum(1)).A1, 1e-12)) @ T          # 단원 설명 TF-IDF(행 단위 정규화)
    prof = (Rc > 0).astype(np.float64) @ T                                             # 4주차 사용자 프로필 = 반응한 기존 단원 설명의 합
    pn = np.sqrt(prof.multiply(prof).sum(1)).A1
    content = (prof @ T.T).toarray() / np.maximum(pn, 1e-12)[:, None]
    out = []
    for fam, kind in (("MM_ID", "id"), ("MM_Gate", "multimodal")):
        m = cm.multimodal(Rc, side["text"], side["meta"], kind=kind, cold_items=cold, seed=seed, **best[fam][0])
        nd, hit = evaluate(m.S)
        out.append(dict(method=fam, label=LABEL[fam], ndcg_at_3=nd, hit_at_3=hit, gate_cold=m.audit.get("gate_cold")))
    nd, hit = evaluate(content)
    out.append(dict(method="Content", label="설명 TF-IDF 콘텐츠(4주차)", ndcg_at_3=nd, hit_at_3=hit, gate_cold=None))
    draws = [evaluate(rng.random((n_users, n_items))) for _ in range(random_draws)]
    out.append(dict(method="Random", label=f"무작위 순위({random_draws}회 평균)", ndcg_at_3=float(np.mean([d[0] for d in draws])),
                    hit_at_3=float(np.mean([d[1] for d in draws])), gate_cold=None))
    for r in out:
        r.update(rows=int(len(rows)), mean_cold_candidates=float(cand.sum(1).mean()), mean_targets=float(rel.sum(1).mean()),
                 cold_items=int(n_cold), k=k)
    return out, [int(x) for x in np.flatnonzero(cold)]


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
    phase_v = dict(Rw=F_val.Rw, log=dataset.log[dataset.log.week < cfg.val_week], n_users=F_val.n, n_items=n_items, seed=seed,
                   side=side_info(catalog, F_val.mobile), seqs={})
    grid_rows, best, audits = [], {}, []
    for family, grid in grids.items():
        for params in grid:
            t0 = time.time()
            model = fit(family, params, phase_v)
            nd = row_metrics(select_v(score_matrix(model, cands_v)), cands_v, catalog.item_topic, K)[0]
            v = float(cands_v.per_user(nd).mean())
            grid_rows.append(dict(family=family, params=json.dumps(params), validation_ndcg=v, seconds=round(time.time() - t0, 2),
                                  final_loss=model.audit.get("final_loss")))
            if family not in best or v > best[family][1]:
                best[family] = (params, v)
        print(f"{family}: 검증 최고 NDCG@5 {best[family][1]:.6f} {best[family][0]}", flush=True)

    phase_t = dict(Rw=bundle.store.Rw, log=dataset.log[dataset.log.week < cfg.test_week], n_users=bundle.store.n, n_items=n_items,
                   seed=seed, side=side_info(catalog, bundle.store.mobile), seqs={})
    models = {}
    for fam in grids:
        models[fam] = fit(fam, best[fam][0], phase_t)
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

    rows, per_user, counts, counts2, shown_items = [], {}, {}, {}, {}
    for name in list(existing) + list(grids):
        S = score_algo(existing[name], bank, lb.nu) if name in existing else score_matrix(models[name], cands)
        S2 = score_algo(existing[name], bank2, lb2.nu) if name in existing else score_matrix(models[name], cands2)
        sel = select(S)
        counts2[name] = pse.alignment_counts(row_metrics(select2(S2), cands2, catalog.item_topic, K)[3], masks2, whole2, stages2)
        nd, ht, dv, items = row_metrics(sel, cands, catalog.item_topic, K)
        shown_items[name] = items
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
    choice = cands.valid.sum(1) > K                  # 고를 것이 있는 행: 적격 후보가 5개보다 많다
    for r in rows:                                   # 그 행에서 전체 인기 추천 5개와 겹치는 비율(학습 모델이 인기 순위를 얼마나 따라가는가)
        r["overlap_with_popularity"] = float(overlap(shown_items[r["method"]], shown_items["GlobalPopularity"])[choice].mean())
    paired = []
    for r in rows[1:]:
        m = r["method"]
        diff = per_user["PurposeStageRule"] - per_user[m]
        lo, hi = bootstrap_ci(diff, 500, seed)
        blo, bhi = pse.paired_ratio_ci(counts2["PurposeStageRule"], counts2[m], seed, 500)
        paired.append(dict(reference=m, ndcg_difference=float(diff.mean()), ci_low=lo, ci_high=hi,
                           alignment_after_core_difference=rows[0]["stage_alignment_after_common_core"] - r["stage_alignment_after_common_core"],
                           alignment_after_core_ci_low=blo, alignment_after_core_ci_high=bhi, bootstrap_resamples=500))

    checks = {}
    if "Context_Gate" in models:
        checks["context_hour_band"] = context_check(models["Context_Gate"], cands, select, catalog, seed)
    if "MM_ID" in best and "MM_Gate" in best:
        cold_rows, cold_items = cold_item_check(bundle.store.Rw, cands, lb, dataset.log, cfg.test_week, phase_t["side"], best, seed)
        checks["cold_items"] = dict(items=cold_items, titles=[str(catalog.item_title[i]) for i in cold_items], results=cold_rows)
        pd.DataFrame(cold_rows).to_csv(out / "Course_Models_Cold_Items.csv", index=False, encoding="utf-8-sig")

    pd.DataFrame(grid_rows).to_csv(out / "Course_Models_Validation_Grid.csv", index=False, encoding="utf-8-sig")
    table = pd.DataFrame(rows)
    table.to_csv(out / "Course_Models_Comparison.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(paired).to_csv(out / "Course_Models_Paired.csv", index=False, encoding="utf-8-sig")
    summary = dict(seed=seed, quick=quick, evaluation_users=int(len(cands.users)), positive_target_users=int(positive.sum()),
                   rows_with_more_than_k_candidates=int(choice.sum()),
                   selected={k: dict(params=v[0], validation_ndcg=v[1]) for k, v in best.items()}, grids={k: len(v) for k, v in grids.items()},
                   protocol=("same candidates, level/prerequisite post-filter, fixed targets and IDCG as Table 9; settings chosen on "
                             "week-2 validation NDCG@5; refit on weeks 0-2; tested on week 3; sequences and context rows use only "
                             "records before the cutoff"),
                   model_audit=audits, methods=rows, paired_vs_policy=paired, checks=checks, seconds=round(time.time() - started, 1))
    (out / "course_models_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
    view = table[["label", "ndcg", "hit", "mrr", "coverage", "overlap_with_popularity", "stage_alignment_after_common_core"]]
    print(view.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    if checks:
        print(json.dumps(checks, ensure_ascii=False, indent=1, default=float))
    print(f"소요 {summary['seconds']}초")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="모델마다 첫 설정 하나만(동작 확인용)")
    args = parser.parse_args()
    run(args.bundle, args.out, args.quick)
