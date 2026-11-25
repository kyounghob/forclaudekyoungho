"""강의 10~14주차 딥러닝 추천 모델을 이 서비스의 데이터(학습자 × 66개 단원 반응, 주·일·시·분 순서가 있는 학습 시도)에 맞게 옮긴 것.

- ``neumf``        [10주차] NeuMF = GMF(요소곱) + MLP(결합 → 32 → 16 → 8) → 출력. 손실은 10-2의 BCE(매 에폭 새로 뽑는
                   음성 표본) 또는 10-3의 BPR. 강의 예제는 음성을 뽑을 때 검증·시험 정답까지 빼서 미래 정보가 섞이므로,
                   여기서는 학습 기간의 양성만 뺀다.
- ``autorec``      [11주차] 사용자 행(66차원 0/1)을 은닉층으로 줄였다 복원하는 implicit AutoRec. 11-2의 마스크 BCE(양성 +
                   사용자별 양성 수 × 비율만큼 뽑은 음성)로 학습하고, 11-3의 입력 손상(양성 일부를 0으로 지운 채 원래 행을
                   복원)을 선택할 수 있다. 사용자 임베딩이 없어 새 학습자도 기록 행만으로 점수를 낸다.
- ``sequence_model`` [12·13주차] 학습자의 학습 순서(시도 순서 또는 퀴즈 통과 순서)로 다음 단원을 맞히는 순차 추천.
                   kind="gru"는 12-2의 GRU, kind="transformer"는 13-2의 Causal Transformer(단원 + 위치 임베딩, 미래를 가리는
                   마스크, 1층). 손실은 강의와 같은 전체 단원 교차 엔트로피.
- ``lightgcn``     [14-2] 사용자–단원 이분 그래프의 정규화 인접 행렬로 임베딩을 L층 전파해 평균한 LightGCN. BPR로 학습한다.

학습에는 torch가 필요하다(없으면 neural.require_torch가 설치 안내와 함께 멈춘다). 학습이 끝나면 (학습자 × 단원) 점수표를
NumPy 배열로 만들어 ``MatrixScorer``에 담으므로 점수 계산에는 torch가 필요 없다. 모든 무작위는 seed로 고정한다.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import scipy.sparse as sp

from . import neural

ORDER = ["week", "day", "hour", "minute"]          # 학습 기록의 시간 순서(같은 시각은 기록 순서 유지)


class MatrixScorer:
    """(학습자 × 단원) 점수표. score(u, i)는 다른 비교 기법(MF·MLP)과 같은 모양의 벡터를 돌려준다."""

    def __init__(self, S: np.ndarray, audit: dict):
        self.S = np.asarray(S, dtype=np.float32)
        self.audit = audit

    def score(self, u, i):
        return self.S[np.asarray(u), np.asarray(i)]


def _setup(seed: int, what: str):
    neural.require_torch(what)
    import torch
    torch.manual_seed(seed)
    torch.set_num_threads(max(1, min(4, torch.get_num_threads())))
    return torch, np.random.default_rng(seed)


def _positives(R) -> sp.csr_matrix:
    R = sp.csr_matrix(R)
    P = (R > 0).astype(np.float32).tocsr()
    P.eliminate_zeros()
    return P


def _sample_negatives(u: np.ndarray, n_items: int, pos_keys: np.ndarray, rng, tries: int = 50) -> np.ndarray:
    """사용자 u마다 학습 기간에 반응하지 않은 단원 j를 균등하게 뽑는다(pos_keys = 정렬된 u·n_items + i)."""
    j = rng.integers(0, n_items, size=len(u))
    for _ in range(tries):
        bad = np.isin(u * n_items + j, pos_keys, assume_unique=False)
        if not bad.any():
            break
        j[bad] = rng.integers(0, n_items, size=int(bad.sum()))
    return j


# ------------------------------------------------------------------ 10주차 NeuMF
def neumf(R, dim: int = 8, epochs: int = 8, neg: int = 3, loss: str = "bce", lr: float = 3e-3, weight_decay: float = 1e-5,
          seed: int = 42, batch: int = 4096) -> MatrixScorer:
    torch, rng = _setup(seed, "NeuMF 학습")
    nn = torch.nn
    P = _positives(R).tocoo()
    n_users, n_items = P.shape
    pu, pi = P.row.astype(np.int64), P.col.astype(np.int64)
    keys = np.sort(pu * n_items + pi)

    class NeuMF(nn.Module):
        def __init__(self):
            super().__init__()
            self.user_gmf, self.item_gmf = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.user_mlp, self.item_mlp = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.mlp = nn.Sequential(nn.Linear(dim * 2, 32), nn.ReLU(), nn.Dropout(0.2), nn.Linear(32, 16), nn.ReLU(),
                                     nn.Linear(16, 8), nn.ReLU())
            self.output = nn.Linear(dim + 8, 1)

        def forward(self, u, i):
            g = self.user_gmf(u) * self.item_gmf(i)
            m = self.mlp(torch.cat([self.user_mlp(u), self.item_mlp(i)], dim=1))
            return self.output(torch.cat([g, m], dim=1)).squeeze(1)

    model = NeuMF()
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    bce = nn.BCEWithLogitsLoss()
    last = float("nan")
    for _ in range(epochs):
        model.train()
        if loss == "bce":                                     # 10-2: 양성 1개당 음성 neg개를 매 에폭 새로 뽑는다
            u = np.r_[pu, np.repeat(pu, neg)]
            i = np.r_[pi, _sample_negatives(np.repeat(pu, neg), n_items, keys, rng)]
            y = np.r_[np.ones(len(pu)), np.zeros(len(pu) * neg)].astype(np.float32)
            order = rng.permutation(len(u))
            for s in range(0, len(u), batch):
                b = order[s:s + batch]
                opt.zero_grad()
                out = bce(model(torch.from_numpy(u[b]), torch.from_numpy(i[b])), torch.from_numpy(y[b]))
                out.backward(); opt.step(); last = out.detach().item()
        else:                                                 # 10-3: BPR −ln σ(f(u,i) − f(u,j))
            j = _sample_negatives(pu, n_items, keys, rng)
            order = rng.permutation(len(pu))
            for s in range(0, len(pu), batch):
                b = order[s:s + batch]
                ub = torch.from_numpy(pu[b])
                diff = model(ub, torch.from_numpy(pi[b])) - model(ub, torch.from_numpy(j[b]))
                out = -torch.nn.functional.logsigmoid(diff).mean()
                opt.zero_grad(); out.backward(); opt.step(); last = out.detach().item()
    model.eval()
    S = np.zeros((n_users, n_items), np.float32)
    items = torch.arange(n_items)
    with torch.no_grad():
        for s in range(0, n_users, 2048):
            us = torch.arange(s, min(s + 2048, n_users))
            uu = us.repeat_interleave(n_items); ii = items.repeat(len(us))
            S[s:s + len(us)] = model(uu, ii).reshape(len(us), n_items).numpy()
    return MatrixScorer(S, dict(model="NeuMF", lecture="10-1·10-2·10-3", dim=dim, epochs=epochs, negatives=neg, loss=loss,
                                positives=int(len(pu)), final_loss=last))


# ------------------------------------------------------------------ 11주차 AutoRec
def autorec(R, hidden: int = 32, epochs: int = 60, neg_ratio: int = 2, corruption: float = 0.0, lr: float = 0.01,
            weight_decay: float = 1e-5, seed: int = 42) -> MatrixScorer:
    torch, rng = _setup(seed, "AutoRec 학습")
    nn = torch.nn
    X = _positives(R).toarray().astype(np.float32)
    n_users, n_items = X.shape
    model = nn.Sequential(nn.Linear(n_items, hidden), nn.ReLU(), nn.Linear(hidden, n_items))
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    lossf = nn.BCEWithLogitsLoss(reduction="none")
    Xt = torch.from_numpy(X)
    npos = X.sum(1, keepdims=True)
    last = float("nan")
    for _ in range(epochs):
        model.train()
        # 11-2: 마스크 = 양성 + 사용자별 (양성 수 × neg_ratio)개의 음성(학습 기간에 반응하지 않은 단원에서 무작위)
        r = rng.random(X.shape); r[X > 0] = np.inf
        rank = r.argsort(1).argsort(1)
        mask = ((X > 0) | (rank < npos * neg_ratio)).astype(np.float32)
        inp = X
        if corruption > 0:                                    # 11-3: 입력의 양성 일부를 지우고 원래 행을 복원(노이즈 제거)
            inp = X * (rng.random(X.shape) >= corruption)
        opt.zero_grad()
        m = torch.from_numpy(mask)
        out = (lossf(model(torch.from_numpy(inp.astype(np.float32))), Xt) * m).sum() / m.sum()
        out.backward(); opt.step(); last = out.detach().item()
    model.eval()
    with torch.no_grad():
        S = model(Xt).numpy()
    return MatrixScorer(S, dict(model="AutoRec", lecture="11-1·11-2·11-3", hidden=hidden, epochs=epochs, negative_ratio=neg_ratio,
                                corruption=corruption, final_loss=last))


# ------------------------------------------------------------------ 12·13주차 순차 추천
def build_sequences(log: pd.DataFrame, n_users: int, kind: str = "attempt") -> list:
    """학습자별 단원 순서. attempt = 시도 순서(같은 단원 연속 시도는 하나로), pass = 처음 퀴즈를 통과한 순서."""
    lg = log.sort_values(["user"] + ORDER, kind="mergesort")
    if kind == "pass":
        lg = lg[lg.quiz_pass.astype(bool)].drop_duplicates(["user", "item"])
    elif kind != "attempt":
        raise ValueError("kind는 attempt 또는 pass입니다")
    seqs = [np.zeros(0, np.int64)] * n_users
    for u, g in lg.groupby("user", sort=False):
        it = g["item"].to_numpy(np.int64)
        if kind == "attempt" and len(it):
            it = it[np.r_[True, it[1:] != it[:-1]]]
        if 0 <= int(u) < n_users:
            seqs[int(u)] = it
    return seqs


def _pad(prefixes, max_len):
    L = np.array([min(len(p), max_len) for p in prefixes])
    X = np.zeros((len(prefixes), max(int(L.max()), 1)), np.int64)
    for r, p in enumerate(prefixes):
        p = p[-max_len:]
        X[r, :len(p)] = p + 1                                 # 0 = 빈칸(PAD), 단원 번호는 1부터
    return X, L


def sequence_model(seqs: list, n_items: int, kind: str = "gru", dim: int = 32, epochs: int = 6, max_len: int = 20,
                   lr: float = 0.005, weight_decay: float = 1e-6, seed: int = 42, batch: int = 1024) -> MatrixScorer:
    torch, rng = _setup(seed, "순차 추천 학습")
    nn = torch.nn
    n_users = len(seqs)

    class GRURec(nn.Module):                                   # 12-2
        def __init__(self):
            super().__init__()
            self.emb = nn.Embedding(n_items + 1, dim, padding_idx=0)
            self.rnn = nn.GRU(dim, dim, batch_first=True)
            self.out = nn.Linear(dim, n_items)

        def forward(self, x, lengths):
            h, _ = self.rnn(self.emb(x))
            return self.out(h[torch.arange(len(x)), lengths - 1])

    class CausalTransformerRec(nn.Module):                     # 13-2
        def __init__(self):
            super().__init__()
            self.emb = nn.Embedding(n_items + 1, dim, padding_idx=0)
            self.pos = nn.Embedding(max_len, dim)
            layer = nn.TransformerEncoderLayer(d_model=dim, nhead=4, dim_feedforward=dim * 2, dropout=0.0, batch_first=True)
            self.enc = nn.TransformerEncoder(layer, num_layers=1, enable_nested_tensor=False)
            self.out = nn.Linear(dim, n_items)

        def forward(self, x, lengths):
            T = x.shape[1]
            h = self.emb(x) + self.pos(torch.arange(T)).unsqueeze(0)
            causal = torch.triu(torch.ones(T, T, dtype=torch.bool), diagonal=1)
            h = self.enc(h, mask=causal, src_key_padding_mask=(x == 0))
            return self.out(h[torch.arange(len(x)), lengths - 1])

    if kind not in ("gru", "transformer"):
        raise ValueError("kind는 gru 또는 transformer입니다")
    model = GRURec() if kind == "gru" else CausalTransformerRec()
    prefixes, targets = [], []
    for s in seqs:                                             # 접두어 → 다음 단원(강의의 prefix 학습)
        for t in range(1, len(s)):
            prefixes.append(s[max(0, t - max_len):t]); targets.append(s[t])
    targets = np.asarray(targets, np.int64)
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    ce = nn.CrossEntropyLoss()
    last = float("nan")
    for _ in range(epochs if len(targets) else 0):
        model.train()
        order = rng.permutation(len(targets))
        for s in range(0, len(order), batch):
            b = order[s:s + batch]
            X, L = _pad([prefixes[k] for k in b], max_len)
            opt.zero_grad()
            out = ce(model(torch.from_numpy(X), torch.from_numpy(L)), torch.from_numpy(targets[b]))
            out.backward(); opt.step(); last = out.detach().item()
    model.eval()
    S = np.zeros((n_users, n_items), np.float32)               # 기록이 없는 학습자는 0점(동점 순서는 비교 틀의 고정 순서)
    has = np.array([len(s) > 0 for s in seqs])
    idx = np.flatnonzero(has)
    with torch.no_grad():
        for s in range(0, len(idx), 2048):
            b = idx[s:s + 2048]
            X, L = _pad([seqs[u] for u in b], max_len)
            S[b] = model(torch.from_numpy(X), torch.from_numpy(L)).numpy()
    return MatrixScorer(S, dict(model="GRU" if kind == "gru" else "CausalTransformer", lecture="12-2" if kind == "gru" else "13-2",
                                dim=dim, epochs=epochs, max_len=max_len, training_prefixes=int(len(targets)),
                                users_with_history=int(has.sum()), final_loss=last))


# ------------------------------------------------------------------ 14-2 LightGCN
def lightgcn(R, dim: int = 32, layers: int = 2, epochs: int = 30, lr: float = 0.01, reg: float = 1e-4, seed: int = 42,
             batch: int = 8192) -> MatrixScorer:
    torch, rng = _setup(seed, "LightGCN 학습")
    P = _positives(R).tocoo()
    n_users, n_items = P.shape
    pu, pi = P.row.astype(np.int64), P.col.astype(np.int64)
    keys = np.sort(pu * n_items + pi)
    rows = np.r_[pu, n_users + pi]; cols = np.r_[n_users + pi, pu]   # 14-2 build_normalized_adjacency
    deg = np.bincount(rows, minlength=n_users + n_items).astype(np.float32)
    vals = 1.0 / np.sqrt((deg[rows] + 1e-8) * (deg[cols] + 1e-8))
    A = torch.sparse_coo_tensor(torch.from_numpy(np.vstack([rows, cols])), torch.from_numpy(vals.astype(np.float32)),
                                size=(n_users + n_items, n_users + n_items), check_invariants=True).coalesce()
    E = torch.nn.Parameter(torch.randn(n_users + n_items, dim) * 0.1)
    opt = torch.optim.Adam([E], lr=lr)

    def propagate():
        cur, outs = E, [E]
        for _ in range(layers):
            cur = torch.sparse.mm(A, cur); outs.append(cur)
        final = torch.stack(outs).mean(0)
        return final[:n_users], final[n_users:]

    last = float("nan")
    for _ in range(epochs):
        j = _sample_negatives(pu, n_items, keys, rng)
        order = rng.permutation(len(pu))
        for s in range(0, len(order), batch):
            b = order[s:s + batch]
            U, I = propagate()
            ub, ib, jb = (torch.from_numpy(x[b]) for x in (pu, pi, j))
            diff = (U[ub] * I[ib]).sum(1) - (U[ub] * I[jb]).sum(1)
            l2 = (E[ub].pow(2).sum() + E[n_users + ib].pow(2).sum() + E[n_users + jb].pow(2).sum()) / len(b)
            out = -torch.nn.functional.logsigmoid(diff).mean() + reg * l2
            opt.zero_grad(); out.backward(); opt.step(); last = out.detach().item()
    with torch.no_grad():
        U, I = propagate()
        S = (U @ I.T).numpy()
    return MatrixScorer(S, dict(model="LightGCN", lecture="14-2", dim=dim, layers=layers, epochs=epochs, reg=reg,
                                positives=int(len(pu)), final_loss=last))
