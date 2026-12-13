#!/usr/bin/env python3
"""설문·로드맵 신호 결합 잔차 하이브리드 신경망(SurveyHybridMLP) 비교와 서비스 실측.

1. 모델 비교(seed 42, 20261023)
   - 자유형(free)·PGD형(pgd): 제출된 구현 그대로(GMF 임베딩 8차원 + 6개 비인구통계 신호 → 2층 MLP, BPR, Adam).
     PGD형은 매 스텝 목적·로드맵 가중치를 0.65 이상으로 투영한다.
   - 정합 보정형(aligned): 운영안의 선형 가중치(PurposeStageRule과 같은 비율)를 고정하고, 비선형 잔차를
     ±bound 안으로 묶는다(y = w_운영안ᵀ s + bound · tanh(w₂ᵀ h)). 잔차가 운영안의 순서를 크게 뒤집지 못하게 하는 설계다.
   - 절차는 저장소의 다른 기법과 같다(scripts/course_models_comparison.py): 1주차 정답으로 학습해 2주차 검증 NDCG@5로
     설정을 고르고(정합 보정형은 검증 정합률이 운영안보다 1%p 넘게 낮지 않은 설정 가운데에서), 1~2주차 정답으로 다시
     학습해 3주차에서 한 번 평가한다. 지표 정의(NDCG@5·Hit@5·MRR·커버리지·공통 기초 이수 가정 정합률·대응 부트스트랩
     500회)도 같은 함수를 쓴다.
   - 제출본의 고정 설정(검증 없이 1~2주차로 학습)도 그대로 다시 돌려 '제출본 재현' 행으로 남긴다.
   - 카탈로그는 각 시드의 데이터를 만든 것을 쓴다(seed_data). 짧은 단원 구분이 시드마다 다르기 때문이다.
   - 인기순(인기 신호만) 기준선, 원래 학습 단계의 정합률(공통 기초 가정 없음), 평가 주 이전 기록이 없는 학습자의
     NDCG@5와 운영안 대비 95% 구간도 함께 남긴다.
2. 추론 실측: 후보 한 줄(한 요청) 점수 계산 시간(계측기 없이)과 그 계산의 최대 힙(tracemalloc, 따로 잰다).
3. 종단간 HTTP 실측: 실제 서버(python -m etfrec serve --public)를 띄워 루프백 HTTP로 회원가입·프로필·추천·로드맵·
   학습 기록 요청 시간을 재고, 서버 프로세스의 VmRSS·VmHWM(/proc/<pid>/status)을 잰다. 실행마다 값이 흔들리므로 서버를
   새로 띄워 3번 반복하고(--e2e-runs), torch 가져오기를 막은 같은 명령으로 한 번 더 잰다(서비스는 torch 없이 돈다).
   라이브러리·번들 메모리 구성도 torch 포함/제외로 따로 잰다.
4. SQLite 동시 쓰기: 20스레드 × 10건. 제출본 설정(DELETE 0.05초 대기 · WAL 5초 대기), 같은 대기 시간(5초) 비교,
   서비스가 실제로 쓰는 경로(WebStore: WAL, 대기 15초)를 각각 3번 잰다.

사용법(저장소 루트에서):
    python scripts/survey_hybrid_mlp_and_e2e_bench.py              # 전체 → results/survey_hybrid/
    python scripts/survey_hybrid_mlp_and_e2e_bench.py --skip-e2e   # 서버 실측 없이
"""
from __future__ import annotations

import argparse
import csv
import http.cookiejar
import json
import os
import platform
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tracemalloc
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

from etfrec.catalog import RADIX  # noqa: E402
from etfrec.config import GuardrailConfig, K, TrainConfig  # noqa: E402
from etfrec.data import Dataset  # noqa: E402
from etfrec.evaluation import bootstrap_ci, exposure_stats, make_select, primary_eval, row_metrics, topk_metrics  # noqa: E402
from etfrec.features import feature_store  # noqa: E402
from etfrec.purpose_policy import POLICY_WEIGHTS, purpose_stage_algorithm  # noqa: E402
from etfrec.roadmap import _closure, _units  # noqa: E402
from etfrec.signals import Reference, SignalBank, build_signals  # noqa: E402
from etfrec.taxonomy import COMMON_CORE  # noqa: E402
from etfrec.zoo import score_algo  # noqa: E402
import purpose_stage_evaluation as pse  # noqa: E402

SIGNAL_NAMES = [name for name, _ in POLICY_WEIGHTS]  # 6 non-demographic signals
INIT_W = np.array([w for _, w in POLICY_WEIGHTS], dtype=np.float64)
SEEDS = (42, 20261023)
BOOT = 500
PGD_MIN_GOAL_W = 0.65
ALIGN_MARGIN = 0.01                                  # 운영 게이트의 정합률 비열등 한계(GateConfig.alignment_margin)과 같다
SUBMITTED = dict(hidden=32, lr=0.008, wd=1e-3, epochs=12)
GRID = [dict(hidden=h, lr=lr, wd=wd, epochs=ep) for h in (16, 32) for lr in (0.004, 0.008) for wd in (1e-4, 1e-3) for ep in (6, 12, 20)]
ALIGNED_GRID = [dict(hidden=32, lr=0.008, wd=1e-3, epochs=ep, bound=b) for ep in (6, 12) for b in (0.02, 0.05, 0.1, 0.2, 0.4)]

# Optional PyTorch nn.Module equivalent for seamless integration with etfrec/course_models.py
try:
    import torch
    import torch.nn as nn

    class SurveyHybridMLPTorch(nn.Module):
        """PyTorch nn.Module equivalent of SurveyHybridMLP (with PGD constraint support)."""
        def __init__(self, n_users: int, n_items: int = 66, emb_dim: int = 8, hidden: int = 32):
            super().__init__()
            self.u_emb = nn.Embedding(n_users, emb_dim)
            self.i_emb = nn.Embedding(n_items, emb_dim)
            self.fc1 = nn.Linear(emb_dim + len(SIGNAL_NAMES), hidden)
            self.fc2 = nn.Linear(hidden, 1, bias=False)
            self.w_skip = nn.Parameter(torch.tensor(INIT_W / 5.0, dtype=torch.float32))

        def forward(self, u: torch.Tensor, i: torch.Tensor, s: torch.Tensor) -> torch.Tensor:
            gmf = self.u_emb(u) * self.i_emb(i)
            h = torch.relu(self.fc1(torch.cat([gmf, s], dim=-1)))
            return (s * self.w_skip).sum(dim=-1) + self.fc2(h).squeeze(-1)

        @torch.no_grad()
        def project_stage_weights(self, min_goal_w: float = 0.65) -> None:
            self.w_skip.data.clamp_(min=0.05)
            self.w_skip.data[4:6].clamp_(min=min_goal_w)
except ImportError:
    SurveyHybridMLPTorch = None


def extract_signal_tensor(bank: SignalBank) -> np.ndarray:
    R, L = bank.cands.R, bank.cands.L
    feats = np.zeros((R, L, len(SIGNAL_NAMES)), dtype=np.float64)
    for k, name in enumerate(SIGNAL_NAMES):
        feats[:, :, k] = np.nan_to_num(bank.sig[name], nan=0.0, posinf=0.0, neginf=0.0)
    return feats


class SurveyHybridMLP:
    """
    Survey-Conditioned Residual Neural Recommender:
      z_ui = [p_u * q_i (dim=8), s_ui (dim=6)] -> 14-dim input
      h_ui = ReLU(W1 @ z_ui + b1)              -> hidden=32
      y_ui = w_skip^T s_ui + w2^T h_ui                         (free / PGD)
      y_ui = w_policy^T s_ui + bound * tanh(w2^T h_ui)         (aligned: w_skip frozen at the policy ratios)
    Supports Projected Gradient Descent (PGD) on goal/roadmap weights at every Adam step.
    """
    def __init__(self, n_users: int, n_items: int, emb_dim: int = 8, hidden: int = 32, seed: int = 42,
                 bound: float | None = None, freeze_skip: bool = False):
        rng = np.random.default_rng(seed)
        self.emb_dim = emb_dim
        self.hidden = hidden
        in_dim = emb_dim + len(SIGNAL_NAMES)
        self.P = rng.normal(0, 0.05, size=(n_users, emb_dim))
        self.Q = rng.normal(0, 0.05, size=(n_items, emb_dim))
        self.W1 = rng.normal(0, np.sqrt(2.0 / in_dim) * 0.2, size=(in_dim, hidden))
        self.b1 = np.zeros(hidden)
        self.w2 = rng.normal(0, 0.05, size=(hidden,))
        self.w_skip = INIT_W.copy() / 5.0
        self.bound = bound
        self.freeze_skip = freeze_skip
        self.epoch_loss = []

    def param_count(self) -> int:
        return self.P.size + self.Q.size + self.W1.size + self.b1.size + self.w2.size + self.w_skip.size

    def _residual(self, h: np.ndarray):
        """MLP 경로의 출력과(묶은 경우) 그 미분 배율."""
        o = h @ self.w2
        if self.bound is None:
            return o, None
        t = np.tanh(o)
        return self.bound * t, self.bound * (1.0 - t * t)

    def pair_grads(self, u, ip, jn, sp, sn, wd: float):
        """한 배치의 평균 BPR 손실과 매개변수별 기울기(가중 감쇠 포함). 순서: P, Q, W1, b1, w2, w_skip."""
        B = len(u)
        pu, qi, qj = self.P[u], self.Q[ip], self.Q[jn]
        zp = np.concatenate([pu * qi, sp], axis=1)
        zn = np.concatenate([pu * qj, sn], axis=1)
        hp_pre = zp @ self.W1 + self.b1
        hn_pre = zn @ self.W1 + self.b1
        hp = np.maximum(0.0, hp_pre)
        hn = np.maximum(0.0, hn_pre)
        rp, dp = self._residual(hp)
        rn, dn = self._residual(hn)
        yp = sp @ self.w_skip + rp
        yn = sn @ self.w_skip + rn

        diff = np.clip(yp - yn, -30.0, 30.0)
        loss = float(np.mean(np.logaddexp(0.0, -diff)))
        g_diff = -(1.0 / (1.0 + np.exp(diff))) / B

        if self.freeze_skip:
            g_w_skip = np.zeros_like(self.w_skip)
        else:
            g_w_skip = (sp - sn).T @ g_diff + wd * (self.w_skip - INIT_W / 5.0)
        if dp is None:
            g_w2 = (hp - hn).T @ g_diff + wd * self.w2
            g_hp = np.outer(g_diff, self.w2) * (hp_pre > 0)
            g_hn = np.outer(-g_diff, self.w2) * (hn_pre > 0)
        else:
            gp, gn = g_diff * dp, -g_diff * dn
            g_w2 = hp.T @ gp + hn.T @ gn + wd * self.w2
            g_hp = np.outer(gp, self.w2) * (hp_pre > 0)
            g_hn = np.outer(gn, self.w2) * (hn_pre > 0)
        g_W1 = zp.T @ g_hp + zn.T @ g_hn + wd * self.W1
        g_b1 = (g_hp + g_hn).sum(axis=0)

        g_gmf_p = (g_hp @ self.W1.T)[:, :self.emb_dim]
        g_gmf_n = (g_hn @ self.W1.T)[:, :self.emb_dim]

        g_P = np.zeros_like(self.P)
        g_Q = np.zeros_like(self.Q)
        np.add.at(g_P, u, g_gmf_p * qi + g_gmf_n * qj)
        np.add.at(g_Q, ip, g_gmf_p * pu)
        np.add.at(g_Q, jn, g_gmf_n * pu)
        g_P += wd * self.P
        g_Q += wd * self.Q
        return loss, [g_P, g_Q, g_W1, g_b1, g_w2, g_w_skip]

    def fit_pairs(
        self,
        u_idx: np.ndarray,
        pos_i: np.ndarray,
        neg_j: np.ndarray,
        s_pos: np.ndarray,
        s_neg: np.ndarray,
        epochs: int = 12,
        lr: float = 0.008,
        wd: float = 1e-3,
        batch_size: int = 2048,
        min_goal_w: float | None = None,
        seed: int = 42,
    ):
        rng = np.random.default_rng(seed)
        N = len(u_idx)
        params = [self.P, self.Q, self.W1, self.b1, self.w2, self.w_skip]
        m = [np.zeros_like(p) for p in params]
        v = [np.zeros_like(p) for p in params]
        beta1, beta2, eps = 0.9, 0.999, 1e-8
        step = 0

        if min_goal_w is not None:
            self.w_skip[4:6] = np.maximum(self.w_skip[4:6], min_goal_w)

        for _ in range(epochs):
            perm = rng.permutation(N)
            losses = []
            for start in range(0, N, batch_size):
                idx = perm[start:start + batch_size]
                loss, grads = self.pair_grads(u_idx[idx], pos_i[idx], neg_j[idx], s_pos[idx], s_neg[idx], wd)
                losses.append(loss)

                step += 1
                for k_p, grad in enumerate(grads):
                    m[k_p] = beta1 * m[k_p] + (1 - beta1) * grad
                    v[k_p] = beta2 * v[k_p] + (1 - beta2) * (grad ** 2)
                    m_hat = m[k_p] / (1 - beta1 ** step)
                    v_hat = v[k_p] / (1 - beta2 ** step)
                    params[k_p] -= lr * m_hat / (np.sqrt(v_hat) + eps)

                # Projected Gradient Descent (PGD) step
                self.w_skip[:] = np.maximum(0.05, self.w_skip)
                if min_goal_w is not None:
                    self.w_skip[4:6] = np.maximum(min_goal_w, self.w_skip[4:6])
            self.epoch_loss.append(float(np.mean(losses)) if losses else None)
        return self

    def score_rows(self, users: np.ndarray, items: np.ndarray, sig: np.ndarray) -> np.ndarray:
        """users(R,), items(R, L), sig(R, L, 6) → 점수(R, L)."""
        R, L = items.shape
        u_rep = np.repeat(users, L)
        i_flat = np.maximum(items.ravel(), 0)
        gmf = self.P[u_rep] * self.Q[i_flat]
        s_flat = sig.reshape(R * L, -1)
        h = np.maximum(0.0, np.concatenate([gmf, s_flat], axis=1) @ self.W1 + self.b1)
        r, _ = self._residual(h)
        return (s_flat @ self.w_skip + r).reshape(R, L)

    def score_candidates(self, cands, sig_tensor: np.ndarray) -> np.ndarray:
        S = self.score_rows(np.asarray(cands.user), cands.cand0, sig_tensor) + cands.jitter
        S[~cands.valid] = -np.inf
        return S


def build_training_pairs(dataset, catalog, guard, target_week: int, seed: int):
    F_prev = feature_store(dataset.profiles, dataset.log, catalog, target_week)
    cands, lb = primary_eval(target_week, F_prev, dataset.log, catalog, guard)
    bank = SignalBank(cands)
    build_signals(bank, Reference.from_store(F_prev, catalog, RADIX), lb, catalog, None, needed=set(SIGNAL_NAMES))
    sig = extract_signal_tensor(bank)

    rng = np.random.default_rng(seed + target_week)
    u_l, p_l, n_l, sp_l, sn_l = [], [], [], [], []
    for r in range(cands.R):
        pos = np.where(cands.valid[r] & cands.rel[r])[0]
        neg = np.where(cands.valid[r] & (~cands.rel[r]))[0]
        if len(pos) == 0 or len(neg) == 0:
            continue
        u = int(cands.user[r])
        for pi in pos:
            for ni in rng.choice(neg, size=min(3, len(neg)), replace=False):
                u_l.append(u)
                p_l.append(int(cands.cand0[r, pi]))
                n_l.append(int(cands.cand0[r, ni]))
                sp_l.append(sig[r, pi])
                sn_l.append(sig[r, ni])
    return (
        np.array(u_l, dtype=np.int64),
        np.array(p_l, dtype=np.int64),
        np.array(n_l, dtype=np.int64),
        np.array(sp_l, dtype=np.float64),
        np.array(sn_l, dtype=np.float64),
    )


def concat_pairs(*pairs):
    return tuple(np.concatenate(parts) for parts in zip(*pairs))


# ---------------------------------------------------------------- one evaluation week (same definitions as course_models_comparison)
@dataclass
class WeekView:
    week: int
    cands: object
    lb: object
    select: object
    sig: np.ndarray
    policy_S: np.ndarray
    cands2: object
    lb2: object
    select2: object
    sig2: np.ndarray
    policy_S2: np.ndarray
    masks2: np.ndarray
    stages2: object
    whole2: np.ndarray
    positive: np.ndarray
    missing: np.ndarray
    masks1: np.ndarray            # 원래 학습 상태(공통 기초 가정 없음)의 목적별 현재 단계
    stages1: object
    whole1: np.ndarray
    no_history: np.ndarray        # 평가 주 이전 시도 기록이 없는 평가 대상(사용자 단위)


def _bank(cands, lb, F, catalog):
    bank = SignalBank(cands)
    build_signals(bank, Reference.from_store(F, catalog, RADIX), lb, catalog, None, needed=set(SIGNAL_NAMES))
    return extract_signal_tensor(bank), score_algo(purpose_stage_algorithm(), bank, lb.nu)


def week_view(dataset, catalog, guard, week: int) -> WeekView:
    F = feature_store(dataset.profiles, dataset.log, catalog, week)
    cands, lb = primary_eval(week, F, dataset.log, catalog, guard)
    sig, pol = _bank(cands, lb, F, catalog)
    # 공통 기초 이수 가정(행동 기록은 그대로): 정합률은 목적별 핵심 단계로 옮긴 세계에서 잰다
    core = sorted(_closure(catalog, _units(catalog, COMMON_CORE)))
    und2 = F.und.copy()
    und2[np.asarray(cands.users), :] |= np.isin(np.arange(catalog.n_items), core)[None, :]
    F2 = replace(F, und=und2)
    cands2, lb2 = primary_eval(week, F2, dataset.log, catalog, guard)
    sig2, pol2 = _bank(cands2, lb2, F2, catalog)
    masks2, stages2, whole2 = pse.stage_membership(catalog, lb2)
    masks1, stages1, whole1 = pse.stage_membership(catalog, lb)
    seen = np.zeros(len(dataset.profiles), bool)
    seen[dataset.log.loc[dataset.log.week < week, "user"].unique()] = True
    return WeekView(week=week, cands=cands, lb=lb, select=make_select(cands, lb, catalog, K, guard), sig=sig, policy_S=pol,
                    cands2=cands2, lb2=lb2, select2=make_select(cands2, lb2, catalog, K, guard), sig2=sig2, policy_S2=pol2,
                    masks2=masks2, stages2=stages2, whole2=whole2,
                    positive=cands.per_user(np.asarray(cands.full_relevant_count, float)) > 0,
                    missing=catalog.missing_prereq_count(lb.und),
                    masks1=masks1, stages1=stages1, whole1=whole1,
                    no_history=cands.per_user((~seen[np.asarray(cands.user)]).astype(float)) > 0)


def popularity_scores(cands, sig: np.ndarray) -> np.ndarray:
    """인기 신호만으로 매긴 점수(인기순 기준선)."""
    S = sig[:, :, SIGNAL_NAMES.index("pop")] + cands.jitter
    S[~cands.valid] = -np.inf
    return S


def evaluate(view: WeekView, S: np.ndarray, S2: np.ndarray, catalog) -> tuple:
    sel = view.select(S)
    nd, ht, dv, items = row_metrics(sel, view.cands, catalog.item_topic, K)
    prec, rec, rr = topk_metrics(sel, view.cands, K)
    pu = view.cands.per_user
    nd_u = pu(nd)
    items2 = row_metrics(view.select2(S2), view.cands2, catalog.item_topic, K)[3]
    counts2 = pse.alignment_counts(items2, view.masks2, view.whole2, view.stages2)
    counts1 = pse.alignment_counts(items, view.masks1, view.whole1, view.stages1)
    shown = items >= 0
    viol = (view.missing[np.arange(len(items))[:, None], np.maximum(items, 0)] > 0) & shown
    ex = exposure_stats(items, view.cands.n_pool)
    out = dict(ndcg=float(nd_u.mean()), ndcg_positive_target_users=float(nd_u[view.positive].mean()),
               hit=float(pu(ht).mean()), mrr=float(pu(rr).mean()), recall=float(pu(rec).mean()), precision=float(pu(prec).mean()),
               coverage=float(ex["coverage"]),
               stage_alignment_after_common_core=pse.aggregate(counts2)["alignment_rate"],
               stage_alignment_user_mean=float(counts2["macro"].mean()),
               stage_alignment_original=pse.aggregate(counts1)["alignment_rate"],
               ndcg_no_history_users=float(nd_u[view.no_history].mean()),
               prerequisite_violation_rate=float(viol.sum() / max(shown.sum(), 1)),
               short_list_rate=float((shown.sum(1) < K).mean()))
    return out, nd_u, counts2


def make_model(variant: str, params: dict, n_users: int, n_items: int, seed: int) -> SurveyHybridMLP:
    if variant == "aligned":
        return SurveyHybridMLP(n_users, n_items, emb_dim=8, hidden=params["hidden"], seed=seed, bound=params["bound"], freeze_skip=True)
    return SurveyHybridMLP(n_users, n_items, emb_dim=8, hidden=params["hidden"], seed=seed)


def fit_model(variant: str, params: dict, pairs, n_users: int, n_items: int, seed: int) -> tuple:
    model = make_model(variant, params, n_users, n_items, seed)
    t0 = time.perf_counter()
    model.fit_pairs(*pairs, epochs=params["epochs"], lr=params["lr"], wd=params["wd"],
                    min_goal_w=(PGD_MIN_GOAL_W if variant == "pgd" else None), seed=seed)
    return model, time.perf_counter() - t0


def scoring_latency(model: SurveyHybridMLP, view: WeekView, n: int = 1000) -> dict:
    """후보 한 줄(한 요청)의 점수 계산. 시간은 계측기 없이, 최대 힙은 따로 잰다."""
    users, items, sig = np.asarray(view.cands.user)[:1], view.cands.cand0[:1], view.sig[:1]
    model.score_rows(users, items, sig)
    lat = []
    for _ in range(n):
        t0 = time.perf_counter()
        model.score_rows(users, items, sig)
        lat.append((time.perf_counter() - t0) * 1000.0)
    tracemalloc.start()
    for _ in range(100):
        model.score_rows(users, items, sig)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return dict(mean=round(float(np.mean(lat)), 4), p50=round(float(np.median(lat)), 4), p95=round(float(np.percentile(lat, 95)), 4),
                peak_heap_kb=round(peak / 1024.0, 1), candidates_in_row=int(view.cands.L))


def seed_data(seed: int, **overrides) -> tuple:
    """시드의 설정·합성 데이터·카탈로그. 카탈로그는 데이터를 만든 것을 그대로 쓴다.
    짧은 단원 구분은 시드마다 다르다(Catalog.default(seed)). seed 20261023에 기본 카탈로그(seed 42)를 쓰면
    66개 중 24개 단원의 짧은 단원 구분이 어긋나 '모바일 짧은 단원' 신호가 데이터와 맞지 않는다."""
    cfg = TrainConfig(seed=seed, **overrides)
    dataset = Dataset.synthetic(cfg)
    return cfg, dataset, dataset.catalog


def run_seed(seed: int, log=print) -> dict:
    cfg, dataset, catalog = seed_data(seed)
    guard = GuardrailConfig(prereq_block=True)
    n_items, n_users = catalog.n_items, len(dataset.profiles)
    assert cfg.val_week == 2 and cfg.test_week == 3

    pairs_w1 = build_training_pairs(dataset, catalog, guard, 1, seed)
    pairs_w2 = build_training_pairs(dataset, catalog, guard, 2, seed)
    pairs_refit = concat_pairs(pairs_w1, pairs_w2)
    val = week_view(dataset, catalog, guard, cfg.val_week)
    test = week_view(dataset, catalog, guard, cfg.test_week)

    pol_val, _, _ = evaluate(val, val.policy_S, val.policy_S2, catalog)
    pol_test, pol_nd, pol_counts = evaluate(test, test.policy_S, test.policy_S2, catalog)
    log(f"seed {seed}: 학습 쌍 1주차 {len(pairs_w1[0]):,} · 1~2주차 {len(pairs_refit[0]):,} · "
        f"운영안 검증 NDCG {pol_val['ndcg']:.6f} 정합 {pol_val['stage_alignment_after_common_core']:.4f} · "
        f"테스트 NDCG {pol_test['ndcg']:.6f} 정합 {pol_test['stage_alignment_after_common_core']:.4f}")

    # 1) 2주차 검증으로 설정 고르기(1주차 정답으로 학습)
    grid_rows, chosen = [], {}
    for variant, grid in (("free", GRID), ("pgd", GRID), ("aligned", ALIGNED_GRID)):
        best = None
        for params in grid:
            model, secs = fit_model(variant, params, pairs_w1, n_users, n_items, seed)
            res, _, _ = evaluate(val, model.score_candidates(val.cands, val.sig), model.score_candidates(val.cands2, val.sig2), catalog)
            ok = (variant != "aligned" or
                  res["stage_alignment_after_common_core"] >= pol_val["stage_alignment_after_common_core"] - ALIGN_MARGIN)
            grid_rows.append(dict(seed=seed, variant=variant, params=json.dumps(params), validation_ndcg=res["ndcg"],
                                  validation_alignment=res["stage_alignment_after_common_core"], eligible=ok, fit_seconds=round(secs, 2)))
            if ok and (best is None or res["ndcg"] > best[1]):
                best = (params, res["ndcg"])
        if best is None:                                # 정합 조건을 만족하는 설정이 없으면 잔차가 가장 작은 설정
            best = (min(grid, key=lambda p: (p.get("bound", 0), p["epochs"])), None)
        chosen[variant] = dict(params=best[0], validation_ndcg=best[1])
        log(f"  {variant}: 검증 선택 {best[0]} (검증 NDCG {best[1]})")

    # 2) 1~2주차로 다시 학습해 3주차 한 번 평가 + 제출본 고정 설정 재현
    runs = [("SurveyHybridMLP", "free", chosen["free"]["params"], "validated"),
            ("SurveyHybridMLP-PGD", "pgd", chosen["pgd"]["params"], "validated"),
            ("SurveyHybridMLP-Aligned", "aligned", chosen["aligned"]["params"], "validated"),
            ("SurveyHybridMLP (제출본 고정 설정)", "free", SUBMITTED, "as_submitted"),
            ("SurveyHybridMLP-PGD (제출본 고정 설정)", "pgd", SUBMITTED, "as_submitted")]
    rows = [dict(seed=seed, method="PurposeStageRule (운영안)", variant="policy", protocol="fixed", params="", **pol_test,
                 ndcg_diff_vs_policy=0.0, ci_low=None, ci_high=None, alignment_diff_vs_policy=0.0, align_ci_low=None, align_ci_high=None)]
    cold = test.no_history

    def compare(res, nd_u, counts):
        """운영안 대비 차이: 전체 NDCG·정합률(공통 기초 가정)과 이력 없는 학습자의 NDCG(대응 부트스트랩 95% 구간)."""
        lo, hi = bootstrap_ci(nd_u - pol_nd, BOOT, seed)
        alo, ahi = pse.paired_ratio_ci(counts, pol_counts, seed, BOOT)
        clo, chi = bootstrap_ci((nd_u - pol_nd)[cold], BOOT, seed)
        return dict(ndcg_diff_vs_policy=res["ndcg"] - pol_test["ndcg"], ci_low=lo, ci_high=hi,
                    alignment_diff_vs_policy=res["stage_alignment_after_common_core"] - pol_test["stage_alignment_after_common_core"],
                    align_ci_low=alo, align_ci_high=ahi,
                    no_history_ndcg_diff_vs_policy=res["ndcg_no_history_users"] - pol_test["ndcg_no_history_users"],
                    no_history_ci_low=clo, no_history_ci_high=chi)

    res, nd_u, counts = evaluate(test, popularity_scores(test.cands, test.sig), popularity_scores(test.cands2, test.sig2), catalog)
    rows.append(dict(seed=seed, method="인기순(인기 신호만)", variant="popularity", protocol="baseline", params="", **res,
                     **compare(res, nd_u, counts)))
    latency = None
    for name, variant, params, protocol in runs:
        model, secs = fit_model(variant, params, pairs_refit, n_users, n_items, seed)
        res, nd_u, counts = evaluate(test, model.score_candidates(test.cands, test.sig), model.score_candidates(test.cands2, test.sig2), catalog)
        cmp = compare(res, nd_u, counts)
        lo, hi = cmp["ci_low"], cmp["ci_high"]
        rows.append(dict(seed=seed, method=name, variant=variant, protocol=protocol, params=json.dumps(params), **res, **cmp,
                         fit_seconds=round(secs, 2), param_count=model.param_count(),
                         size_kb_float32=round(model.param_count() * 4 / 1024.0, 1),
                         size_kb_float64=round(model.param_count() * 8 / 1024.0, 1),
                         learned_skip_w=json.dumps([round(float(x), 3) for x in model.w_skip]),
                         final_epoch_loss=model.epoch_loss[-1]))
        if variant == "free" and protocol == "validated":
            latency = scoring_latency(model, test)
        log(f"  {name}: NDCG {res['ndcg']:.6f} ({res['ndcg'] - pol_test['ndcg']:+.6f} [{lo:+.6f}, {hi:+.6f}]) "
            f"정합 {res['stage_alignment_after_common_core']:.4f} 커버리지 {res['coverage']:.3f}")
    return dict(seed=seed, evaluation_users=int(len(pol_nd)), positive_target_users=int(test.positive.sum()),
                no_history_users=int(cold.sum()), short_units=int(np.sum(catalog.item_short)),
                training_pairs=dict(week1=int(len(pairs_w1[0])), weeks1_2=int(len(pairs_refit[0]))),
                policy_validation=pol_val, chosen=chosen, rows=rows, grid=grid_rows, scoring_latency_ms=latency)


# ---------------------------------------------------------------- SQLite concurrency
def _sqlite_round(mode: str, timeout: float, threads: int = 20, writes: int = 10) -> tuple:
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "stress.db")
        conn = sqlite3.connect(db)
        conn.execute(f"PRAGMA journal_mode={mode};")
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, u TEXT, item INT, ts REAL);")
        conn.commit()
        conn.close()

        def worker(tid: int):
            errs, lats = 0, []
            for k in range(writes):
                t0 = time.perf_counter()
                try:
                    c = sqlite3.connect(db, timeout=timeout)
                    c.execute("INSERT INTO events(u, item, ts) VALUES (?, ?, ?)", (f"u{tid}", k, time.time()))
                    c.commit()
                    c.close()
                    lats.append((time.perf_counter() - t0) * 1000.0)
                except sqlite3.OperationalError:
                    errs += 1
            return errs, lats

        with ThreadPoolExecutor(max_workers=threads) as ex:
            res = list(ex.map(worker, range(threads)))
    return sum(r[0] for r in res), [x for r in res for x in r[1]]


def _webstore_round(threads: int = 20, writes: int = 10) -> tuple:
    from etfrec.web.store import WebStore
    with tempfile.TemporaryDirectory() as tmp:
        store = WebStore(str(Path(tmp) / "web.db"))
        uid = store.create_user("bench_user", "bench-password-123")["id"]

        def worker(tid: int):
            errs, lats = 0, []
            for k in range(writes):
                t0 = time.perf_counter()
                try:
                    store.add_event(uid, (tid * writes + k) % 66, "complete", "bench")
                    lats.append((time.perf_counter() - t0) * 1000.0)
                except sqlite3.OperationalError:
                    errs += 1
            return errs, lats

        with ThreadPoolExecutor(max_workers=threads) as ex:
            res = list(ex.map(worker, range(threads)))
        mode = sqlite3.connect(str(Path(tmp) / "web.db")).execute("PRAGMA journal_mode").fetchone()[0]
    return sum(r[0] for r in res), [x for r in res for x in r[1]], mode


def benchmark_sqlite(reps: int = 3) -> list:
    configs = [("제출본 설정", "DELETE", 0.05), ("제출본 설정", "WAL", 5.0), ("같은 대기 시간", "DELETE", 5.0), ("같은 대기 시간", "WAL", 5.0)]
    out = []
    for label, mode, timeout in configs:
        errs, lats = 0, []
        for _ in range(reps):
            e, la = _sqlite_round(mode, timeout)
            errs += e
            lats += la
        out.append(dict(setting=label, journal_mode=mode, busy_timeout_s=timeout, rounds=reps, writes=200 * reps, lock_errors=errs,
                        mean_ms=round(float(np.mean(lats)), 2) if lats else None, p95_ms=round(float(np.percentile(lats, 95)), 2) if lats else None,
                        max_ms=round(float(np.max(lats)), 2) if lats else None))
    errs, lats, mode = 0, [], None
    for _ in range(reps):
        e, la, mode = _webstore_round()
        errs += e
        lats += la
    out.append(dict(setting="서비스 실제 경로(WebStore.add_event)", journal_mode=mode.upper(), busy_timeout_s=15.0, rounds=reps,
                    writes=200 * reps, lock_errors=errs, mean_ms=round(float(np.mean(lats)), 2), p95_ms=round(float(np.percentile(lats, 95)), 2),
                    max_ms=round(float(np.max(lats)), 2)))
    return out


# ---------------------------------------------------------------- end-to-end HTTP against the real server
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _proc_mem(pid) -> dict:
    vals = {}
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith(("VmRSS:", "VmHWM:")):
                vals[line.split(":")[0]] = round(int(line.split()[1]) / 1024.0, 1)
    return dict(vm_rss_mb=vals.get("VmRSS"), vm_hwm_mb=vals.get("VmHWM"))


def _stats(xs) -> dict:
    xs = np.asarray(xs, float)
    return dict(n=int(len(xs)), mean=round(float(xs.mean()), 2), p50=round(float(np.median(xs)), 2), p95=round(float(np.percentile(xs, 95)), 2),
                p99=round(float(np.percentile(xs, 99)), 2), max=round(float(xs.max()), 2))


# torch가 설치돼 있어도 없는 것처럼 만든다(서비스는 torch 없이 돈다: requirements-web.txt). sys.modules에 None을 넣으면
# scipy가 torch 배열 여부를 검사하다 깨지므로, 가져오기 단계에서 막는다.
_NO_TORCH = ("import sys\n"
             "class _NoTorch:\n"
             "    def find_spec(self, name, path=None, target=None):\n"
             "        if name == 'torch' or name.startswith('torch.'):\n"
             "            raise ModuleNotFoundError(\"No module named '%s' (blocked for measurement)\" % name)\n"
             "        return None\n"
             "sys.meta_path.insert(0, _NoTorch())\n")


def memory_breakdown(bundle_dir: str, block_torch: bool = False) -> dict:
    """서버가 불러오는 것을 단계별로 더하며 잰 VmRSS(MB). block_torch=True면 torch 없이 잰다."""
    code = ((_NO_TORCH if block_torch else "") +
            "import json, sys\n"
            "def rss():\n"
            "    for l in open('/proc/self/status'):\n"
            "        if l.startswith('VmRSS:'): return round(int(l.split()[1]) / 1024, 1)\n"
            "out = dict(python_mb=rss())\n"
            "import numpy, scipy, pandas, sklearn\n"
            "out['numeric_libs_mb'] = rss()\n"
            "import fastapi, uvicorn\n"
            "out['web_libs_mb'] = rss()\n"
            "import etfrec.api, etfrec.web.app\n"
            "out['etfrec_mb'] = rss()\n"
            "from etfrec.pipeline import Bundle\n"
            "Bundle.load(sys.argv[1])\n"
            "out['after_bundle_mb'] = rss()\n"
            "out['torch_loaded'] = 'torch' in sys.modules\n"
            "print(json.dumps(out))\n")
    r = subprocess.run([sys.executable, "-c", code, bundle_dir], cwd=PROJECT, capture_output=True, text=True, timeout=600)
    return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else dict(error=r.stderr[-500:])


def _torch_mapped(pid) -> bool:
    """서버 프로세스에 torch 공유 라이브러리가 올라와 있는가(/proc/<pid>/maps)."""
    with open(f"/proc/{pid}/maps") as f:
        return any("libtorch" in line for line in f)


def benchmark_e2e(bundle_dir: str, n_rec: int = 200, n_other: int = 50, block_torch: bool = False) -> dict:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, ETFREC_INVITE_CODE="bench-only-invite")
        serve = ["serve", "--public", "--bundle", bundle_dir, "--db", str(Path(tmp) / "web.db"),
                 "--host", "127.0.0.1", "--port", str(port), "--cookies", "insecure"]
        if block_torch:                                                 # 같은 명령을 torch 없이(python -m etfrec과 같은 진입점)
            launcher = _NO_TORCH + "import runpy\nsys.argv = ['etfrec'] + sys.argv[1:]\nrunpy.run_module('etfrec', run_name='__main__', alter_sys=True)\n"
            cmd = [sys.executable, "-c", launcher] + serve
        else:
            cmd = [sys.executable, "-m", "etfrec"] + serve
        logf = open(Path(tmp) / "server.log", "w")
        proc = subprocess.Popen(cmd, cwd=PROJECT, env=env, stdout=logf, stderr=subprocess.STDOUT)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def call(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json", "x-requested-with": "etfrec"})
            t0 = time.perf_counter()
            with opener.open(req, timeout=60) as r:
                payload = r.read()
                status = r.status
            return (time.perf_counter() - t0) * 1000.0, status, payload

        try:
            t0 = time.time()
            while True:
                if proc.poll() is not None:
                    raise RuntimeError("서버가 시작하지 못했습니다: " + (Path(tmp) / "server.log").read_text()[-800:])
                try:
                    if call("GET", "/")[1] == 200:
                        break
                except OSError:
                    pass
                if time.time() - t0 > 300:
                    raise RuntimeError("서버 시작 대기 시간 초과")
                time.sleep(0.5)
            startup_s = time.time() - t0
            mem_ready = _proc_mem(proc.pid)
            signup_ms, st, _ = call("POST", "/api/auth/signup", dict(username="bench_e2e", password="bench-password-123", consent=True,
                                                                    invite_code="bench-only-invite"))
            assert st == 200
            profile_ms, st, _ = call("PUT", "/api/me/profile", dict(goal="pension", horizon="long", risk=1, exp=0, interests=[], mobile=1))
            assert st == 200
            for _ in range(5):                                          # 데우기(첫 요청의 지연 초기화 제외)
                _, _, payload = call("GET", "/api/me/recommendations")
            rec_items = [it["item"] for it in json.loads(payload)["items"]]           # 같은 프로필이면 실행마다 같아야 한다
            items = rec_items or list(range(5))
            rec = [call("GET", "/api/me/recommendations")[0] for _ in range(n_rec)]
            road = [call("GET", "/api/me/roadmap")[0] for _ in range(n_other)]
            prog = [call("POST", f"/api/me/units/{items[k % len(items)]}/progress", dict(action="complete"))[0] for k in range(n_other)]
            mem_after = _proc_mem(proc.pid)
            torch_in_server = _torch_mapped(proc.pid)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
            logf.close()
    return dict(transport="루프백 HTTP(실제 uvicorn 서버 프로세스, 요청마다 새 연결)", bundle=_rel(bundle_dir),
                torch_blocked=block_torch, torch_in_server=torch_in_server, recommended_items=rec_items, startup_seconds=round(startup_s, 1),
                signup_ms=round(signup_ms, 2), profile_ms=round(profile_ms, 2),
                get_recommendations_ms=_stats(rec), get_roadmap_ms=_stats(road), post_progress_ms=_stats(prog),
                memory_ready=mem_ready, memory_after_requests=mem_after,
                note="운영 루프(--ops-dir) 없이 띄운 공개 모드. 추천은 미리보기 경로(탐색·노출 기록 없음).")


def _rel(path: str) -> str:
    """결과 파일에 남길 경로: 저장소 안이면 저장소 기준 상대 경로."""
    p = Path(path).resolve()
    return str(p.relative_to(PROJECT)) if p.is_relative_to(PROJECT) else str(path)


# ---------------------------------------------------------------- outputs
def environment() -> dict:
    """실측 환경. 보고서가 인용할 수 있도록 서버가 쓰는 패키지 버전을 모두 남긴다."""
    from importlib.metadata import PackageNotFoundError, version
    env = dict(python=platform.python_version(), os=platform.platform(), cpus=os.cpu_count(), sqlite=sqlite3.sqlite_version)
    for pkg in ("numpy", "pandas", "scipy", "scikit-learn", "fastapi", "uvicorn", "pydantic", "torch"):
        try:
            env[pkg] = version(pkg)
        except PackageNotFoundError:
            env[pkg] = None
    return env


def _f(x, nd=6):
    return "" if x is None else f"{x:.{nd}f}"


def write_outputs(out: Path, summary: dict):
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    rows = [r for s in summary["seeds"] for r in s["rows"]]
    keys = list(dict.fromkeys(k for r in rows for k in r))             # 처음 나온 순서(실행마다 같은 열 순서)
    with open(out / "SurveyHybrid_Test_Comparison.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    grid = [g for s in summary["seeds"] for g in s["grid"]]
    with open(out / "SurveyHybrid_Validation_Grid.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(grid[0]))
        w.writeheader()
        w.writerows(grid)
    if summary.get("sqlite"):
        with open(out / "SQLite_Concurrency.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(summary["sqlite"][0]))
            w.writeheader()
            w.writerows(summary["sqlite"])

    L = ["# SurveyHybridMLP 비교와 서비스 실측", "", "`python scripts/survey_hybrid_mlp_and_e2e_bench.py`가 만든 값이다.", "",
         f"환경: {json.dumps(summary['environment'], ensure_ascii=False)}", "",
         "## 3주차 테스트 (2주차 검증으로 설정 선택, 1~2주차로 재학습, 한 번 평가)", ""]
    for s in summary["seeds"]:
        head = f"### seed {s['seed']} (평가 {s['evaluation_users']:,}명, 정답 보유 {s['positive_target_users']:,}명"
        if "no_history_users" in s:
            head += f", 이력 없는 학습자 {s['no_history_users']:,}명, 짧은 단원 {s['short_units']}개"
        L += [head + ")", "",
              "| 방법 | 절차 | NDCG@5 | 운영안 대비 [95% 구간] | 정답 보유자 NDCG | Hit@5 | MRR | 커버리지 | 정합률(공통 기초 이수 가정) | 운영안 대비 [95% 구간] "
              "| 정합률(원래 단계) | 이력 없는 학습자 NDCG | 운영안 대비 [95% 구간] |",
              "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | --- |"]
        for r in s["rows"]:
            ci = "" if r["ci_low"] is None else f"{r['ndcg_diff_vs_policy']:+.6f} [{r['ci_low']:+.6f}, {r['ci_high']:+.6f}]"
            aci = "" if r["align_ci_low"] is None else f"{r['alignment_diff_vs_policy'] * 100:+.1f}%p [{r['align_ci_low'] * 100:+.1f}, {r['align_ci_high'] * 100:+.1f}]"
            cci = ("" if r.get("no_history_ci_low") is None else
                   f"{r['no_history_ndcg_diff_vs_policy']:+.5f} [{r['no_history_ci_low']:+.5f}, {r['no_history_ci_high']:+.5f}]")
            orig = "" if r.get("stage_alignment_original") is None else f"{r['stage_alignment_original'] * 100:.2f}%"
            cold = "" if r.get("ndcg_no_history_users") is None else _f(r["ndcg_no_history_users"], 5)
            proto = {"fixed": "고정 운영안", "baseline": "고정 기준선", "validated": "검증 선택", "as_submitted": "제출본 고정 설정"}[r["protocol"]]
            L.append(f"| {r['method']} | {proto} | {_f(r['ndcg'])} | {ci} | {_f(r['ndcg_positive_target_users'], 4)} | {_f(r['hit'], 4)} | "
                     f"{_f(r['mrr'], 4)} | {r['coverage'] * 100:.1f}% | {r['stage_alignment_after_common_core'] * 100:.2f}% | {aci} | "
                     f"{orig} | {cold} | {cci} |")
        L += ["", "선택 설정: " + "; ".join(f"{k} {json.dumps(v['params'])}" for k, v in s["chosen"].items()), ""]
    if summary.get("scoring_latency_ms"):
        L += ["## 추론(후보 한 줄 점수 계산)", "", f"{json.dumps(summary['scoring_latency_ms'], ensure_ascii=False)}", ""]
    if summary.get("e2e"):
        e = summary["e2e"]
        first = e["runs"][0]
        L += ["## 종단간 HTTP(실제 서버)", "",
              f"- 전송: {first['transport']} · 번들 `{first['bundle']}` · 5회 데우기 뒤 추천 200회, 로드맵·학습 기록 각 50회",
              f"- {first['note']}",
              "- 1~3회는 같은 서버 명령을 새로 띄워 반복한 것이고, 'torch 없이'는 torch 가져오기를 막고 같은 명령으로 띄운 것이다.",
              "- 같은 프로필의 추천 목록이 모든 회차에서 " + ("같았다" if len({tuple(r["recommended_items"]) for r in e["runs"] + [e["without_torch"]]}) == 1
                                                     else "달랐다") + f": {first['recommended_items']}", "",
              "| 회차 | 서버의 torch | 시작(초) | 가입 ms | 프로필 ms | 추천 평균 / p50 / p95 / p99 ms | 로드맵 평균 / p95 ms | 학습 기록 평균 / p95 ms | VmRSS 준비 직후 → 요청 뒤 MB | VmHWM MB |",
              "| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- | ---: |"]
        for i, r in enumerate(e["runs"] + [e["without_torch"]], 1):
            rec, road, prog = r["get_recommendations_ms"], r["get_roadmap_ms"], r["post_progress_ms"]
            L.append(f"| {'torch 없이' if r['torch_blocked'] else i} | {'불러옴' if r['torch_in_server'] else '없음'} | {r['startup_seconds']} | "
                     f"{r['signup_ms']} | {r['profile_ms']} | {rec['mean']} / {rec['p50']} / {rec['p95']} / {rec['p99']} | "
                     f"{road['mean']} / {road['p95']} | {prog['mean']} / {prog['p95']} | "
                     f"{r['memory_ready']['vm_rss_mb']} → {r['memory_after_requests']['vm_rss_mb']} | {r['memory_after_requests']['vm_hwm_mb']} |")
        mb = e["memory_breakdown"]
        L += ["", "메모리 구성(별도 프로세스에서 서버가 불러오는 것을 단계별로 더하며 잰 VmRSS, MB):", "",
              "| 단계 | torch 설치된 그대로 | torch 없이 |", "| --- | ---: | ---: |"]
        for key, name in (("python_mb", "파이썬 시작"), ("numeric_libs_mb", "+ numpy·scipy·pandas·scikit-learn"),
                          ("web_libs_mb", "+ FastAPI·uvicorn"), ("etfrec_mb", "+ etfrec 서비스 모듈(torch가 있으면 etfrec.neural이 불러온다)"),
                          ("after_bundle_mb", "+ 서빙 번들(runs/seed42)")):
            L.append(f"| {name} | {mb['with_torch'].get(key)} | {mb['without_torch'].get(key)} |")
        L.append("")
    if summary.get("sqlite"):
        L += ["## SQLite 20스레드 동시 쓰기(200건 × 3회)", "", "| 설정 | 저널 | 대기(초) | 쓰기 | 잠금 오류 | 평균 ms | p95 ms | 최대 ms |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for r in summary["sqlite"]:
            L.append(f"| {r['setting']} | {r['journal_mode']} | {r['busy_timeout_s']} | {r['writes']} | {r['lock_errors']} | {r['mean_ms']} | {r['p95_ms']} | {r['max_ms']} |")
    (out / "survey_hybrid_numbers.md").write_text("\n".join(L) + "\n", encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(PROJECT / "results" / "survey_hybrid"))
    ap.add_argument("--seeds", type=int, nargs="*", default=list(SEEDS))
    ap.add_argument("--bundle", default=str(PROJECT / "runs" / "seed42"), help="종단간 실측에 쓸 서빙 번들")
    ap.add_argument("--skip-e2e", action="store_true")
    ap.add_argument("--skip-sqlite", action="store_true")
    ap.add_argument("--e2e-runs", type=int, default=3, help="종단간 실측 반복 횟수(그 뒤 torch 없이 한 번 더)")
    a = ap.parse_args(argv)
    started = time.time()
    seeds = [run_seed(s) for s in a.seeds]
    summary = dict(environment=environment(), protocol=dict(
        validation="1주차 정답 쌍으로 학습 → 2주차 검증 NDCG@5로 설정 선택(정합 보정형은 검증 정합률 ≥ 운영안 − 1%p 조건)",
        test="1~2주차 정답 쌍으로 재학습 → 3주차 한 번 평가", bootstrap_resamples=BOOT, pgd_min_goal_weight=PGD_MIN_GOAL_W,
        grid=GRID, aligned_grid=ALIGNED_GRID, submitted=SUBMITTED),
        seeds=seeds, scoring_latency_ms=seeds[0]["scoring_latency_ms"])
    if not a.skip_sqlite:
        summary["sqlite"] = benchmark_sqlite()
    if not a.skip_e2e:
        summary["e2e"] = dict(runs=[benchmark_e2e(a.bundle) for _ in range(max(1, a.e2e_runs))],
                              without_torch=benchmark_e2e(a.bundle, block_torch=True),
                              memory_breakdown=dict(with_torch=memory_breakdown(a.bundle),
                                                    without_torch=memory_breakdown(a.bundle, block_torch=True)))
    summary["seconds"] = round(time.time() - started, 1)
    write_outputs(Path(a.out), summary)
    print(f"완료: {a.out}/survey_hybrid_numbers.md ({summary['seconds']}초)")


if __name__ == "__main__":
    main()
