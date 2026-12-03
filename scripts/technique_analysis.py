"""강의 기법별 성과 분석의 보조 자료: 운영안 구성 요소 제거 실험, 무작위·최선 기준, 탐색 칸 비용, 데이터 특성.

보고서 표 9·course_models_comparison.py와 같은 평가 틀(3주차, 같은 후보·수준·선수 필터·정답·IDCG)을 쓴다.

출력(--out):
- Policy_Ablation.csv     운영안에서 점수 항 하나씩(또는 선수 차단 안전장치)을 뺐을 때 NDCG@5·Hit@5·정합률·선수 위반율·
                          커버리지와, 운영안 대비 사용자 단위 짝 차이의 부트스트랩 95% 구간.
- Reference_Bounds.csv    같은 후보·안전장치에서 무작위 순위(20회 평균)와 정답을 아는 최선 순위의 NDCG@5(지표의 눈금).
- technique_analysis.json 위 두 표, 탐색 칸(ε=0.1)의 기대 NDCG 비용, 데이터 특성:
                          규모·희소성·학습 순서 길이·인기 집중도·평가 후보 수, 이전 단원이 다음 단원에 주는 정보량(12·13주차),
                          시간대–단원 독립성 검정(14-1)과 같은 검정의 양성 대조(기기–짧은 단원, 투자 목적–주제).

실행: python scripts/technique_analysis.py --bundle runs/seed42 --out runs/technique_analysis_seed42
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
from scipy.stats import chi2_contingency

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

from etfrec import course_models as cm
from etfrec.config import K, GuardrailConfig
from etfrec.data import Dataset
from etfrec.evaluation import bootstrap_ci, exposure_stats, make_select, primary_eval, row_metrics
from etfrec.ops.exploration import ExplorationConfig
from etfrec.pipeline import Bundle
from etfrec.purpose_policy import POLICY_WEIGHTS, purpose_stage_algorithm
from etfrec.roadmap import _closure, _units
from etfrec.signals import SignalBank, build_signals
from etfrec.taxonomy import COMMON_CORE
from etfrec.zoo import Algo, score_algo

import purpose_stage_evaluation as pse

TERM_LABEL = {"pop": "인기", "r:policy_pref": "관심 주제", "r:lvl": "수준 일치", "r:dev": "모바일 짧은 단원",
              "r:goal": "투자 목적", "r:roadmap": "로드맵 단계"}
TERM_LECTURE = {"pop": "3-1 인기", "r:policy_pref": "3-3 개인화·4주차 프로필", "r:lvl": "3-2 규칙", "r:dev": "3-2 규칙·14-1 기기 맥락",
                "r:goal": "프로젝트 설계(목적)", "r:roadmap": "프로젝트 설계(로드맵)"}


def policy_variant(drop=()) -> Algo:
    base = purpose_stage_algorithm()
    terms = [(n, ("c", w)) for n, w in POLICY_WEIGHTS if n not in drop]
    return Algo(-1, base.family, base.name, terms, (), base.lecture, dict(base.params, ablation=list(drop)))


def setup(bundle, dataset, catalog, guard, needed, store=None) -> SimpleNamespace:
    cfg = bundle.config
    cands, lb = primary_eval(cfg.test_week, store or bundle.store, dataset.log, catalog, guard)
    bank = SignalBank(cands)
    build_signals(bank, bundle.reference, lb, catalog, bundle.models, needed=needed)
    masks, stages, whole = pse.stage_membership(catalog, lb)
    return SimpleNamespace(cands=cands, lb=lb, select=make_select(cands, lb, catalog, K, guard), bank=bank, masks=masks,
                           stages=stages, whole=whole, missing=catalog.missing_prereq_count(lb.und), guard=guard, catalog=catalog)


def measure(S, S2, env, env2, catalog) -> dict:
    """점수표(현재 기록 S, 공통 기초 이수 가정 S2) → 사용자별 NDCG와 지표."""
    cands = env.cands
    nd, ht, dv, items = row_metrics(env.select(S), cands, catalog.item_topic, K)
    shown = items >= 0
    viol = (env.missing[np.arange(len(items))[:, None], np.maximum(items, 0)] > 0) & shown
    counts = pse.alignment_counts(items, env.masks, env.whole, env.stages)
    counts2 = pse.alignment_counts(row_metrics(env2.select(S2), env2.cands, catalog.item_topic, K)[3], env2.masks, env2.whole, env2.stages)
    ex = exposure_stats(items, cands.n_pool)
    return dict(per_user=cands.per_user(nd), counts2=counts2,
                metrics=dict(ndcg=float(cands.per_user(nd).mean()), hit=float(cands.per_user(ht).mean()), coverage=ex["coverage"],
                             exposure_gini=ex["exposure_gini"], prerequisite_violation_rate=float(viol.sum() / max(shown.sum(), 1)),
                             short_list_rate=float((shown.sum(1) < K).mean()),
                             stage_alignment_common_core=pse.aggregate(counts)["alignment_rate"],
                             stage_alignment_after_common_core=pse.aggregate(counts2)["alignment_rate"]))


def exploration_cost(S, env, epsilon: float) -> dict:
    """마지막 칸을 확률 ε로 나머지 적격 단원(균등) 하나로 바꿀 때의 기대 NDCG 변화(ops/exploration.py와 같은 규칙)."""
    cands = env.cands
    order = make_select(cands, env.lb, env.catalog, cands.L, env.guard)(S)        # 안전장치를 통과한 전체 순위
    n_ok = (order >= 0).sum(1)
    k_eff = np.minimum(K, n_ok)
    disc = 1 / np.log2(np.arange(2, K + 2))
    nrel = np.minimum(np.asarray(cands.full_relevant_count), K).astype(int)
    idcg = np.r_[0, np.cumsum(disc)][nrel]
    delta = np.zeros(cands.R)
    for r in np.flatnonzero((k_eff >= 1) & (n_ok > k_eff) & (idcg > 0)):
        slot = k_eff[r] - 1
        exploit = cands.rel[r, order[r, slot]]
        pool = cands.rel[r, order[r, k_eff[r]:n_ok[r]]]
        delta[r] = epsilon * (pool.mean() - exploit) * disc[slot] / idcg[r]
    per = cands.per_user(delta)
    lo, hi = bootstrap_ci(per, 500, 42)
    return dict(epsilon=epsilon, expected_ndcg_change=float(per.mean()), ci_low=lo, ci_high=hi,
                rows_with_pool=int(((k_eff >= 1) & (n_ok > k_eff)).sum()))


def cramers_v(table: np.ndarray) -> dict:
    table = table[table.sum(1) > 0][:, table.sum(0) > 0]
    chi2, p, dof, _ = chi2_contingency(table)
    n = table.sum()
    return dict(chi2=float(chi2), dof=int(dof), p_value=float(p), cramers_v=float(np.sqrt(chi2 / (n * (min(table.shape) - 1)))),
                n=int(n))


def entropy(p: np.ndarray) -> float:
    p = p[p > 0] / p.sum()
    return float(-(p * np.log2(p)).sum())


def data_characteristics(bundle, dataset, catalog, env) -> dict:
    cfg, log = bundle.config, dataset.log
    n, n_items = bundle.store.n, catalog.n_items
    before = log[log.week < cfg.test_week]
    pairs = before[["user", "item"]].drop_duplicates()
    per_user = pairs.groupby("user").size().reindex(range(n), fill_value=0).to_numpy()
    item_users = pairs.groupby("item").size().reindex(range(n_items), fill_value=0).to_numpy()
    srt = np.sort(item_users)
    gini = float((2 * np.arange(1, n_items + 1) - n_items - 1).dot(srt) / (n_items * srt.sum()))
    seqs = cm.build_sequences(before, n, "attempt")
    lens = np.array([len(s) for s in seqs])
    hist = lens[lens > 0]
    trans = np.array([(s[t - 1], s[t]) for s in seqs for t in range(1, len(s))])
    joint = np.zeros((n_items, n_items))
    np.add.at(joint, (trans[:, 0], trans[:, 1]), 1)
    h_next = entropy(joint.sum(0))
    h_cond = float(sum(joint[a].sum() / joint.sum() * entropy(joint[a]) for a in range(n_items) if joint[a].sum() > 0))
    topic, level = catalog.item_topic, catalog.item_level
    same_topic = float((topic[trans[:, 0]] == topic[trans[:, 1]]).mean())
    next_level = float(((topic[trans[:, 0]] == topic[trans[:, 1]]) & (level[trans[:, 1]] == level[trans[:, 0]] + 1)).mean())
    # 독립성 검정(학습 시도 단위). 시간대 × 단원(14-1 맥락)과, 같은 검정의 양성 대조 두 가지.
    prof = dataset.profiles.set_index("user")
    hour_item = np.zeros((cm.HOUR_BANDS, n_items))
    np.add.at(hour_item, (np.clip(before.hour.to_numpy(), 0, cm.HOUR_BANDS - 1), before.item.to_numpy()), 1)
    hour_topic = np.zeros((cm.HOUR_BANDS, catalog.n_topics))
    np.add.at(hour_topic, (np.clip(before.hour.to_numpy(), 0, cm.HOUR_BANDS - 1), topic[before.item.to_numpy()]), 1)
    mob = prof.loc[before.user, "mobile"].to_numpy().astype(int)
    short = np.asarray(catalog.item_short, bool)[before.item.to_numpy()].astype(int)
    dev_short = np.zeros((2, 2)); np.add.at(dev_short, (mob, short), 1)
    goals = prof.loc[before.user, "goal"].astype(str).to_numpy()
    g_codes, g_idx = np.unique(goals, return_inverse=True)
    goal_topic = np.zeros((len(g_codes), catalog.n_topics)); np.add.at(goal_topic, (g_idx, topic[before.item.to_numpy()]), 1)
    cands = env.cands
    has_hist = per_user[cands.user] > 0
    return dict(
        scale=dict(learners=int(n), units=int(n_items), topics=int(catalog.n_topics), attempts_before_test_week=int(len(before)),
                   learner_unit_pairs=int(len(pairs)), density=float(len(pairs) / (n * n_items)),
                   units_per_learner_mean=float(per_user.mean()), units_per_learner_median=float(np.median(per_user)),
                   learners_without_history=float((per_user == 0).mean())),
        popularity=dict(top10_share_of_pairs=float(np.sort(item_users)[::-1][:10].sum() / item_users.sum()), item_gini=gini,
                        min_users_per_unit=int(item_users.min()), max_users_per_unit=int(item_users.max())),
        sequences=dict(learners_with_history=int(len(hist)), length_mean=float(hist.mean()), length_median=float(np.median(hist)),
                       length_p90=float(np.percentile(hist, 90)), share_length_at_most_3=float((hist <= 3).mean()),
                       transitions=int(len(trans)), next_unit_entropy_bits=h_next, conditional_entropy_bits=h_cond,
                       information_from_previous_unit=float((h_next - h_cond) / h_next), same_topic_next=same_topic,
                       same_topic_next_level=next_level),
        evaluation=dict(rows=int(cands.R), eligible_candidates_mean=float(cands.valid.sum(1).mean()),
                        eligible_candidates_median=float(np.median(cands.valid.sum(1))),
                        rows_with_at_most_k_candidates=float((cands.valid.sum(1) <= K).mean()),
                        # 후보가 K개보다 많은 행에서 무작위 K개가 고정된 K개(예: 인기 상위)와 겹치는 기대 비율 = K / 후보 수.
                        # course_models_comparison의 overlap_with_popularity와 같은 행에서 비교하는 기준선이다.
                        candidates_mean_rows_more_than_k=float(cands.valid.sum(1)[cands.valid.sum(1) > K].mean()),
                        random_overlap_rows_more_than_k=float((K / cands.valid.sum(1)[cands.valid.sum(1) > K]).mean()),
                        targets_mean_among_positive=float(np.asarray(cands.full_relevant_count)[np.asarray(cands.full_relevant_count) > 0].mean()),
                        rows_with_target=float((np.asarray(cands.full_relevant_count) > 0).mean()),
                        rows_without_history=float((~has_hist).mean())),
        independence=dict(hour_band_x_unit=cramers_v(hour_item), hour_band_x_topic=cramers_v(hour_topic),
                          control_device_x_short_unit=cramers_v(dev_short), control_goal_x_topic=cramers_v(goal_topic),
                          short_unit_share=dict(mobile=float(dev_short[1, 1] / dev_short[1].sum()), pc=float(dev_short[0, 1] / dev_short[0].sum())),
                          hour_band_share=[float(x) for x in hour_item.sum(1) / hour_item.sum()]),
    )


def run(bundle_path: Path, out: Path) -> dict:
    started = time.time()
    out.mkdir(parents=True, exist_ok=True)
    bundle = Bundle.load(str(bundle_path))
    cfg, catalog = bundle.config, bundle.catalog
    seed = int(cfg.seed)
    dataset = Dataset.synthetic(cfg)
    assert dataset.summary()["study_attempts"] == bundle.dataset_summary["study_attempts"]
    needed = set(purpose_stage_algorithm().signals)
    n_items = catalog.n_items
    core = sorted(_closure(catalog, _units(catalog, COMMON_CORE)))
    und = bundle.store.und.copy()
    und[np.asarray(bundle.test_users), :] |= np.isin(np.arange(n_items), core)[None, :]
    store2 = replace(bundle.store, und=und)
    envs = {}
    for name, guard in (("on", GuardrailConfig(prereq_block=True)), ("off", GuardrailConfig(prereq_block=False))):
        envs[name] = (setup(bundle, dataset, catalog, guard, needed), setup(bundle, dataset, catalog, guard, needed, store2))
    env, env2 = envs["on"]
    assert np.array_equal(env.cands.users, bundle.test_users)

    variants = [("full", "운영안(전체)", (), "on")]
    variants += [(f"minus_{t}", f"− {TERM_LABEL[t]}", (t,), "on") for t, _ in POLICY_WEIGHTS]
    variants += [("minus_goal_roadmap", "− 투자 목적·로드맵", ("r:goal", "r:roadmap"), "on"),
                 ("popularity_only", "인기만", tuple(t for t, _ in POLICY_WEIGHTS if t != "pop"), "on"),
                 ("prereq_block_off", "선수 차단 끔", (), "off")]
    res, rows = {}, []
    for key, label, drop, g in variants:
        e, e2 = envs[g]
        algo = policy_variant(drop)
        S, S2 = score_algo(algo, e.bank, e.lb.nu), score_algo(algo, e2.bank, e2.lb.nu)
        res[key] = measure(S, S2, e, e2, catalog)
        if key == "full":
            full_scores = S
    for key, label, drop, g in variants:
        r = dict(variant=key, label=label, removed=" + ".join(drop) if drop else "", guardrail_prereq_block=(g == "on"),
                 lecture=" · ".join(TERM_LECTURE[t] for t in drop), **res[key]["metrics"])
        if key != "full":
            diff = res["full"]["per_user"] - res[key]["per_user"]
            lo, hi = bootstrap_ci(diff, 500, seed)
            blo, bhi = pse.paired_ratio_ci(res["full"]["counts2"], res[key]["counts2"], seed, 500)
            r.update(ndcg_loss_vs_full=float(diff.mean()), ndcg_ci_low=lo, ndcg_ci_high=hi,
                     alignment_loss_vs_full=res["full"]["metrics"]["stage_alignment_after_common_core"] - r["stage_alignment_after_common_core"],
                     alignment_ci_low=blo, alignment_ci_high=bhi)
        rows.append(r)

    # 지표의 눈금: 같은 후보·안전장치에서 무작위 순위와 정답을 아는 최선 순위
    rng = np.random.default_rng(seed)
    cands = env.cands
    rand = []
    for _ in range(20):
        S = rng.random((cands.R, cands.L)) + cands.jitter
        S[~cands.valid] = -np.inf
        S2 = rng.random((env2.cands.R, env2.cands.L)) + env2.cands.jitter
        S2[~env2.cands.valid] = -np.inf
        rand.append(measure(S, S2, env, env2, catalog)["metrics"])
    oracle_S, oracle_S2 = (c.rel.astype(float) + c.jitter for c in (cands, env2.cands))
    oracle_S[~cands.valid] = -np.inf
    oracle_S2[~env2.cands.valid] = -np.inf
    oracle = measure(oracle_S, oracle_S2, env, env2, catalog)["metrics"]
    bounds = [dict(reference="random", label="무작위 순위(20회 평균)", ndcg=float(np.mean([m["ndcg"] for m in rand])),
                   hit=float(np.mean([m["hit"] for m in rand])),
                   stage_alignment_after_common_core=float(np.mean([m["stage_alignment_after_common_core"] for m in rand]))),
              dict(reference="oracle", label="정답을 아는 최선 순위", ndcg=oracle["ndcg"], hit=oracle["hit"],
                   stage_alignment_after_common_core=None),
              dict(reference="policy", label="운영안", ndcg=res["full"]["metrics"]["ndcg"], hit=res["full"]["metrics"]["hit"],
                   stage_alignment_after_common_core=res["full"]["metrics"]["stage_alignment_after_common_core"])]
    explore = exploration_cost(full_scores, env, ExplorationConfig().epsilon)
    data = data_characteristics(bundle, dataset, catalog, env)

    pd.DataFrame(rows).to_csv(out / "Policy_Ablation.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(bounds).to_csv(out / "Reference_Bounds.csv", index=False, encoding="utf-8-sig")
    summary = dict(seed=seed, evaluation_users=int(len(cands.users)), policy_weights=dict(POLICY_WEIGHTS), ablation=rows,
                   reference_bounds=bounds, exploration_cost=explore, data=data, seconds=round(time.time() - started, 1))
    (out / "technique_analysis.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
    view = pd.DataFrame(rows)[["label", "ndcg", "stage_alignment_after_common_core", "prerequisite_violation_rate", "coverage"]]
    print(view.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(json.dumps(dict(bounds=bounds, exploration=explore, data=data), ensure_ascii=False, indent=1, default=float))
    print(f"소요 {summary['seconds']}초")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.bundle, args.out)
