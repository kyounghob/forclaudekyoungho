"""강의 10~14주차 딥러닝 추천 모델을 이 서비스의 데이터(학습자 × 66개 단원 반응, 주·일·시간대·분 순서가 있는 학습 시도)에 맞게 옮긴 것.

- ``neumf``        [10주차] NeuMF = GMF(요소곱) + MLP(결합 → 32 → 16 → 8) → 출력. mode="gmf"·"mlp"는 10-1의 GMF 단독·MLP 단독
                   모델(강의의 GMF, MLP_CF 구조). 손실은 10-2의 BCE(매 에폭 새로 뽑는 음성 표본) 또는 10-3의 BPR.
                   강의 예제는 음성을 뽑을 때 검증·시험 정답까지 빼서 미래 정보가 섞이므로, 여기서는 학습 기간의 양성만 뺀다.
- ``autorec``      [11주차] 사용자 행(66차원 0/1)을 은닉층으로 줄였다 복원하는 implicit AutoRec. 11-2의 마스크 BCE(양성 +
                   사용자별 양성 수 × 비율만큼 뽑은 음성. 비율 0은 11-2가 비교한 '양성만' 마스크)로 학습하고, 11-3의 입력 손상
                   (양성 일부를 0으로 지운 채 원래 행을 복원)을 선택할 수 있다. 사용자 임베딩이 없어 새 학습자도 기록 행만으로 점수를 낸다.
- ``vae``          [11-3] VAERec: 인코더 → 평균·로그분산 → 재매개화 → 디코더. 마스크 BCE + β·KL로 학습하고 점수는 평균으로 낸다.
- ``sequence_model`` [12·13주차] 학습자의 학습 순서(시도 순서 또는 퀴즈 통과 순서)로 다음 단원을 맞히는 순차 추천.
                   kind="rnn"·"lstm"·"gru"는 12-2의 순환 모델, "ssm"은 12-3의 Selective SSM(입력에 따라 바뀌는 감쇠·입력·출력),
                   "transformer"는 13-2의 Causal Transformer(단원 + 위치 임베딩, 미래를 가리는 마스크, 1층), "bert4rec"는 13-3의
                   BERT4Rec(양방향 주의, 한 위치를 MASK로 가리고 맞히는 학습, 추천할 때는 끝에 MASK를 붙인다).
                   손실은 강의와 같은 전체 단원 교차 엔트로피.
- ``lightgcn``     [14-2] 사용자–단원 이분 그래프의 정규화 인접 행렬로 임베딩을 L층 전파해 평균한 LightGCN. BPR로 학습한다.
- ``context_model`` [14-1] 기기(모바일·PC)와 시간대(하루 4구간을 sin·cos로)를 맥락으로 넣는 Context Gate 모델과, 같은 학습 행을 쓰는
                   ID 전용 모델.
- ``multimodal``   [14-3] 단원 ID에 콘텐츠 두 가지(단원 설명 TF-IDF, 주제·수준·짧은 단원 메타)를 게이트로 섞는 다중 모달 모델과 ID 내적
                   모델. 새 단원(학습 기록 없음)은 ID를 가리고 콘텐츠만으로 점수를 낸다. 강의의 이미지 특징은 단원에 없어서 메타로 대신한다.

학습에는 torch가 필요하다(없으면 neural.require_torch가 설치 안내와 함께 멈춘다). 학습이 끝나면 (학습자 × 단원) 점수표를
NumPy 배열로 만들어 ``MatrixScorer``에 담으므로 점수 계산에는 torch가 필요 없다. 모든 무작위는 seed로 고정한다.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import scipy.sparse as sp

from . import neural

ORDER = ["week", "day", "hour", "minute"]          # 학습 기록의 시간 순서(같은 시각은 기록 순서 유지)
HOUR_BANDS = 4                                     # 기록의 시간대: 하루를 4구간으로 나눈 번호 0~3
SEQUENCE_KINDS = {"rnn": ("RNN", "12-2"), "lstm": ("LSTM", "12-2"), "gru": ("GRU", "12-2"), "ssm": ("SelectiveSSM", "12-3"),
                  "transformer": ("CausalTransformer", "13-2"), "bert4rec": ("BERT4Rec", "13-3")}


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


def _sample_negatives(u: np.ndarray, n_items: int, pos_keys: np.ndarray, rng, tries: int = 50, pool=None) -> np.ndarray:
    """사용자 u마다 학습 기간에 반응하지 않은 단원 j를 균등하게 뽑는다(pos_keys = 정렬된 u·n_items + i).
    pool을 주면 그 단원들 안에서만 뽑는다(14-3: 학습 기록이 있는 단원만 음성으로)."""
    draw = (lambda size: rng.integers(0, n_items, size=size)) if pool is None else \
        (lambda size: np.asarray(pool)[rng.integers(0, len(pool), size=size)])
    j = draw(len(u))
    for _ in range(tries):
        bad = np.isin(u * n_items + j, pos_keys, assume_unique=False)
        if not bad.any():
            break
        j[bad] = draw(int(bad.sum()))
    return j


def _score_pairs(fn, n_users: int, n_items: int, torch, chunk: int = 2048) -> np.ndarray:
    """fn(사용자 텐서, 단원 텐서) → 점수. 모든 (학습자, 단원) 쌍을 묶음으로 계산해 점수표를 만든다."""
    S = np.zeros((n_users, n_items), np.float32)
    items = torch.arange(n_items)
    with torch.no_grad():
        for s in range(0, n_users, chunk):
            us = torch.arange(s, min(s + chunk, n_users))
            S[s:s + len(us)] = fn(us.repeat_interleave(n_items), items.repeat(len(us))).reshape(len(us), n_items).numpy()
    return S


# ------------------------------------------------------------------ 10주차 NeuMF (10-1 GMF·MLP 단독 포함)
def neumf(R, dim: int = 8, epochs: int = 8, neg: int = 3, loss: str = "bce", lr: float = 3e-3, weight_decay: float = 1e-5,
          seed: int = 42, batch: int = 4096, mode: str = "neumf") -> MatrixScorer:
    if mode not in ("neumf", "gmf", "mlp"):
        raise ValueError("mode는 neumf, gmf, mlp 중 하나입니다")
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

    class GMF(nn.Module):                                      # 10-1 GMF: 요소곱 → 선형 출력
        def __init__(self):
            super().__init__()
            self.user, self.item = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.output = nn.Linear(dim, 1)

        def forward(self, u, i):
            return self.output(self.user(u) * self.item(i)).squeeze(1)

    class MLPCF(nn.Module):                                    # 10-1 MLP_CF: 결합 → 16 → 8 → 1
        def __init__(self):
            super().__init__()
            self.user, self.item = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.mlp = nn.Sequential(nn.Linear(dim * 2, 16), nn.ReLU(), nn.Linear(16, 8), nn.ReLU(), nn.Linear(8, 1))

        def forward(self, u, i):
            return self.mlp(torch.cat([self.user(u), self.item(i)], dim=1)).squeeze(1)

    model = {"neumf": NeuMF, "gmf": GMF, "mlp": MLPCF}[mode]()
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
    S = _score_pairs(model, n_users, n_items, torch)
    return MatrixScorer(S, dict(model={"neumf": "NeuMF", "gmf": "GMF", "mlp": "MLP_CF"}[mode],
                                lecture="10-1·10-2·10-3" if mode == "neumf" else "10-1", dim=dim, epochs=epochs, negatives=neg,
                                loss=loss, positives=int(len(pu)), final_loss=last))


# ------------------------------------------------------------------ 11주차 AutoRec·VAE
def _reconstruction_mask(X: np.ndarray, npos: np.ndarray, neg_ratio: float, rng) -> np.ndarray:
    """11-2 마스크: 양성 + 사용자별 (양성 수 × neg_ratio)개의 음성(학습 기간에 반응하지 않은 단원에서 무작위)."""
    r = rng.random(X.shape); r[X > 0] = np.inf
    rank = r.argsort(1).argsort(1)
    return ((X > 0) | (rank < npos * neg_ratio)).astype(np.float32)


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
        mask = _reconstruction_mask(X, npos, neg_ratio, rng)   # neg_ratio=0이면 양성만(11-2 비교 조건)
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


def vae(R, hidden: int = 16, latent: int = 5, beta: float = 0.01, epochs: int = 200, neg_ratio: int = 2, lr: float = 0.01,
        weight_decay: float = 1e-5, seed: int = 42) -> MatrixScorer:
    torch, rng = _setup(seed, "VAE 학습")
    nn = torch.nn
    X = _positives(R).toarray().astype(np.float32)
    n_users, n_items = X.shape

    class VAERec(nn.Module):                                   # 11-3
        def __init__(self):
            super().__init__()
            self.encoder = nn.Sequential(nn.Linear(n_items, hidden), nn.ReLU())
            self.mu, self.logvar = nn.Linear(hidden, latent), nn.Linear(hidden, latent)
            self.decoder = nn.Linear(latent, n_items)

        def forward(self, x, sample=True):
            h = self.encoder(x)
            mu, logvar = self.mu(h), self.logvar(h)
            z = mu + torch.exp(0.5 * logvar) * torch.randn_like(mu) if sample else mu
            return self.decoder(z), mu, logvar

    model = VAERec()
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    lossf = nn.BCEWithLogitsLoss(reduction="none")
    Xt = torch.from_numpy(X)
    npos = X.sum(1, keepdims=True)
    last = float("nan")
    for _ in range(epochs):
        model.train()
        m = torch.from_numpy(_reconstruction_mask(X, npos, neg_ratio, rng))
        logits, mu, logvar = model(Xt)
        recon = (lossf(logits, Xt) * m).sum() / m.sum()
        kl = -0.5 * torch.mean(torch.sum(1 + logvar - mu.pow(2) - logvar.exp(), dim=1))
        out = recon + beta * kl
        opt.zero_grad(); out.backward(); opt.step(); last = out.detach().item()
    model.eval()
    with torch.no_grad():
        S = model(Xt, sample=False)[0].numpy()
    return MatrixScorer(S, dict(model="VAE", lecture="11-3", hidden=hidden, latent=latent, beta=beta, epochs=epochs,
                                negative_ratio=neg_ratio, final_loss=last))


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


def _cloze(rows, positions, max_len, mask_id):
    """13-3 학습 입력: 한 위치를 MASK로 바꾼 순서(양방향이라 그 뒤의 단원도 보인다)."""
    X, _ = _pad(rows, max_len)
    X[np.arange(len(X)), positions] = mask_id
    return X


def _mask_at_end(seqs, max_len, mask_id):
    """13-3 추천 입력: 최근 max_len−1개 단원 뒤에 MASK를 붙인다. 돌려주는 L이 MASK 위치다."""
    X, L = _pad([s[-(max_len - 1):] for s in seqs], max_len - 1)
    X = np.concatenate([X, np.zeros((len(X), 1), np.int64)], 1)
    X[np.arange(len(X)), L] = mask_id
    return X, L


def sequence_model(seqs: list, n_items: int, kind: str = "gru", dim: int = 32, epochs: int = 6, max_len: int = 20,
                   lr: float = 0.005, weight_decay: float = 1e-6, seed: int = 42, batch: int = 1024) -> MatrixScorer:
    if kind not in SEQUENCE_KINDS:
        raise ValueError("kind는 " + ", ".join(SEQUENCE_KINDS) + " 중 하나입니다")
    torch, rng = _setup(seed, "순차 추천 학습")
    nn, F = torch.nn, torch.nn.functional
    n_users = len(seqs)
    mask_id = n_items + 1                                      # BERT4Rec의 MASK(0 = PAD, 1..n_items = 단원)

    class RecurrentRec(nn.Module):                             # 12-2: RNN·LSTM·GRU
        def __init__(self):
            super().__init__()
            self.emb = nn.Embedding(n_items + 1, dim, padding_idx=0)
            self.rnn = {"rnn": nn.RNN, "lstm": nn.LSTM, "gru": nn.GRU}[kind](dim, dim, batch_first=True)
            self.out = nn.Linear(dim, n_items)

        def forward(self, x, lengths):
            h, _ = self.rnn(self.emb(x))
            return self.out(h[torch.arange(len(x)), lengths - 1])

    class SelectiveSSM(nn.Module):                             # 12-3
        def __init__(self):
            super().__init__()
            e = max(8, dim // 2)
            self.emb = nn.Embedding(n_items + 1, e, padding_idx=0)
            self.input_projection = nn.Linear(e, dim)
            self.delta_projection, self.b_projection, self.c_projection = nn.Linear(dim, dim), nn.Linear(dim, dim), nn.Linear(dim, dim)
            self.a_log = nn.Parameter(torch.zeros(dim))
            self.skip = nn.Parameter(torch.ones(dim))
            self.norm = nn.LayerNorm(dim)
            self.out = nn.Linear(dim, n_items)

        def forward(self, x, lengths):
            h = torch.tanh(self.input_projection(self.emb(x)))
            state = torch.zeros(len(x), dim)
            y = torch.zeros_like(state)
            A = -F.softplus(self.a_log)
            for t in range(x.shape[1]):
                xt = h[:, t]
                active = (t < lengths).float().unsqueeze(1)
                A_bar = torch.exp(F.softplus(self.delta_projection(xt)) * A)          # 입력에 따라 바뀌는 감쇠
                state = active * (A_bar * state + (1 - A_bar) * torch.tanh(self.b_projection(xt))) + (1 - active) * state
                y = active * (torch.sigmoid(self.c_projection(xt)) * state + self.skip * xt) + (1 - active) * y
            return self.out(self.norm(y))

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

    class BERT4Rec(nn.Module):                                 # 13-3: 미래를 가리지 않는 양방향 주의, MASK 위치를 읽는다
        def __init__(self):
            super().__init__()
            self.emb = nn.Embedding(n_items + 2, dim, padding_idx=0)
            self.pos = nn.Embedding(max_len, dim)
            layer = nn.TransformerEncoderLayer(d_model=dim, nhead=4, dim_feedforward=dim * 2, dropout=0.0, batch_first=True)
            self.enc = nn.TransformerEncoder(layer, num_layers=1, enable_nested_tensor=False)
            self.out = nn.Linear(dim, n_items)

        def forward(self, x, positions):
            T = x.shape[1]
            h = self.enc(self.emb(x) + self.pos(torch.arange(T)).unsqueeze(0), src_key_padding_mask=(x == 0))
            return self.out(h[torch.arange(len(x)), positions])

    model = {"ssm": SelectiveSSM, "transformer": CausalTransformerRec, "bert4rec": BERT4Rec}.get(kind, RecurrentRec)()
    inputs, read_at, targets = [], [], []
    for s in seqs:
        if kind == "bert4rec":                                 # 13-3: 첫 단원을 뺀 각 위치를 하나씩 가린 표본
            s = s[-max_len:]
            for t in range(1, len(s)):
                inputs.append(s); read_at.append(t); targets.append(s[t])
        else:                                                  # 접두어 → 다음 단원(강의의 prefix 학습)
            for t in range(1, len(s)):
                inputs.append(s[max(0, t - max_len):t]); targets.append(s[t])
    targets, read_at = np.asarray(targets, np.int64), np.asarray(read_at, np.int64)
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    ce = nn.CrossEntropyLoss()
    last = float("nan")
    for _ in range(epochs if len(targets) else 0):
        model.train()
        order = rng.permutation(len(targets))
        for s in range(0, len(order), batch):
            b = order[s:s + batch]
            if kind == "bert4rec":
                X, at = _cloze([inputs[k] for k in b], read_at[b], max_len, mask_id), read_at[b]
            else:
                X, at = _pad([inputs[k] for k in b], max_len)
            opt.zero_grad()
            out = ce(model(torch.from_numpy(X), torch.from_numpy(at)), torch.from_numpy(targets[b]))
            out.backward()
            if kind == "ssm":
                nn.utils.clip_grad_norm_(model.parameters(), 5.0)   # 12-3 강의와 같은 기울기 자르기
            opt.step(); last = out.detach().item()
    model.eval()
    S = np.zeros((n_users, n_items), np.float32)               # 기록이 없는 학습자는 0점(동점 순서는 비교 틀의 고정 순서)
    has = np.array([len(s) > 0 for s in seqs])
    idx = np.flatnonzero(has)
    with torch.no_grad():
        for s in range(0, len(idx), 2048):
            b = idx[s:s + 2048]
            group = [seqs[u] for u in b]
            X, at = _mask_at_end(group, max_len, mask_id) if kind == "bert4rec" else _pad(group, max_len)
            S[b] = model(torch.from_numpy(X), torch.from_numpy(at)).numpy()
    name, lecture = SEQUENCE_KINDS[kind]
    return MatrixScorer(S, dict(model=name, lecture=lecture, dim=dim, epochs=epochs, max_len=max_len,
                                training_prefixes=int(len(targets)), users_with_history=int(has.sum()), final_loss=last))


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


# ------------------------------------------------------------------ 14-1 맥락(기기·시간대)
def context_model(log: pd.DataFrame, mobile, n_users: int, n_items: int, kind: str = "context", dim: int = 16, epochs: int = 4,
                  neg: int = 3, lr: float = 0.01, weight_decay: float = 1e-5, seed: int = 42, batch: int = 4096) -> MatrixScorer:
    """학습 행 = 평가 주 이전의 학습 시도(학습자, 단원, 시간대)와, 같은 맥락에서 뽑은 음성 neg개. 손실은 강의와 같은 BCE.
    점수는 학습자의 기기와 가장 자주 공부한 시간대(기록이 없으면 전체 최빈 시간대)로 낸다."""
    if kind not in ("id", "context"):
        raise ValueError("kind는 id 또는 context입니다")
    torch, rng = _setup(seed, "맥락 모델 학습")
    nn = torch.nn
    lg = log[(log.user >= 0) & (log.user < n_users)]
    ev = lg[["user", "item", "hour"]].drop_duplicates()
    eu, ei = ev["user"].to_numpy(np.int64), ev["item"].to_numpy(np.int64)
    eh = np.clip(ev["hour"].to_numpy(np.int64), 0, HOUR_BANDS - 1)
    keys = np.unique(eu * n_items + ei)
    device = torch.from_numpy(np.asarray(mobile).astype(np.int64))   # 1 = 모바일, 0 = PC(학습자 속성)

    def cyclic(hours):                                         # 14-1 cyclic_time_features(주기 = 하루 4구간)
        angle = 2 * math.pi * hours.float() / HOUR_BANDS
        return torch.stack([torch.sin(angle), torch.cos(angle)], dim=1)

    class IDOnlyModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.user_embedding, self.item_embedding = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.mlp = nn.Sequential(nn.Linear(dim * 3, 32), nn.ReLU(), nn.Linear(32, 1))

        def forward(self, u, i, d, h):
            uv, iv = self.user_embedding(u), self.item_embedding(i)
            return self.mlp(torch.cat([uv, iv, uv * iv], dim=1)).squeeze(1)

    class ContextGateModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.user_embedding, self.item_embedding = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.device_embedding = nn.Embedding(2, 4)
            self.context_gate = nn.Linear(6, dim)                 # 기기 4차원 + 시간 2차원
            self.mlp = nn.Sequential(nn.Linear(dim * 3 + 6, 48), nn.ReLU(), nn.Dropout(0.1), nn.Linear(48, 16), nn.ReLU(),
                                     nn.Linear(16, 1))

        def forward(self, u, i, d, h):
            c = torch.cat([self.device_embedding(d), cyclic(h)], dim=1)
            cu = torch.sigmoid(self.context_gate(c)) * self.user_embedding(u)
            iv = self.item_embedding(i)
            return self.mlp(torch.cat([cu, iv, cu * iv, c], dim=1)).squeeze(1)

    model = IDOnlyModel() if kind == "id" else ContextGateModel()
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    bce = nn.BCEWithLogitsLoss()
    last = float("nan")
    for _ in range(epochs):
        model.train()
        u = np.r_[eu, np.repeat(eu, neg)]
        i = np.r_[ei, _sample_negatives(np.repeat(eu, neg), n_items, keys, rng)]
        h = np.r_[eh, np.repeat(eh, neg)]
        y = np.r_[np.ones(len(eu)), np.zeros(len(eu) * neg)].astype(np.float32)
        order = rng.permutation(len(u))
        for s in range(0, len(u), batch):
            b = order[s:s + batch]
            ub = torch.from_numpy(u[b])
            out = bce(model(ub, torch.from_numpy(i[b]), device[ub], torch.from_numpy(h[b])), torch.from_numpy(y[b]))
            opt.zero_grad(); out.backward(); opt.step(); last = out.detach().item()
    model.eval()
    counts = np.zeros((n_users, HOUR_BANDS))
    np.add.at(counts, (lg["user"].to_numpy(np.int64), np.clip(lg["hour"].to_numpy(np.int64), 0, HOUR_BANDS - 1)), 1)
    habitual = np.full(n_users, int(counts.sum(0).argmax()), np.int64)
    seen = counts.sum(1) > 0
    habitual[seen] = counts[seen].argmax(1)

    def scores(hours):
        ht = torch.from_numpy(hours)
        return _score_pairs(lambda uu, ii: model(uu, ii, device[uu], ht[uu]), n_users, n_items, torch)

    audit = dict(model="IDOnly" if kind == "id" else "ContextGate", lecture="14-1", dim=dim, epochs=epochs, negatives=neg,
                 training_rows=int(len(eu)), final_loss=last)
    scorer = MatrixScorer(scores(habitual), audit)
    scorer.habitual = habitual                                 # 학습자별 평소 시간대(점수에 쓴 맥락)
    if kind == "context":                                      # 시간대별 점수표와, 시간대만 바꿨을 때 상위 5개(전체 단원)가 바뀌는 학습자 비율
        scorer.by_band = [scores(np.full(n_users, b, np.int64)) for b in range(HOUR_BANDS)]
        top = [np.sort(np.argsort(-S_b, 1)[:, :5], 1) for S_b in scorer.by_band]
        audit["top5_changes_with_hour_band"] = float(np.any([(t != top[0]).any(1) for t in top[1:]], axis=0).mean())
    return scorer


# ------------------------------------------------------------------ 14-3 다중 모달(ID + 설명 텍스트 + 메타)
def multimodal(R, text, meta, kind: str = "multimodal", dim: int = 24, epochs: int = 10, lr: float | None = None,
               weight_decay: float = 1e-5, id_dropout: float = 0.35, cold_items=None, seed: int = 42,
               batch: int = 4096) -> MatrixScorer:
    """kind="id": 강의의 IDOnlyRecommender(내적, BPR). kind="multimodal": MultimodalRecommender(게이트가 ID·텍스트·메타 표현의
    비중을 정함, ID 드롭아웃, 텍스트·메타 정렬·게이트 균형·엔트로피 보조 손실). cold_items(불리언)는 ID 학습 기록이 없는 새 단원:
    양성·음성에서 빠지고, 다중 모달은 점수를 낼 때 그 단원의 ID를 가린다."""
    if kind not in ("id", "multimodal"):
        raise ValueError("kind는 id 또는 multimodal입니다")
    torch, rng = _setup(seed, "다중 모달 학습")
    nn, F = torch.nn, torch.nn.functional
    P = _positives(R).tocoo()
    n_users, n_items = P.shape
    cold = np.zeros(n_items, bool) if cold_items is None else np.asarray(cold_items, bool)
    pu, pi = P.row.astype(np.int64), P.col.astype(np.int64)
    pu, pi = pu[~cold[pi]], pi[~cold[pi]]
    keys = np.sort(pu * n_items + pi)
    warm = np.flatnonzero(~cold)
    T = torch.from_numpy(np.asarray(text.toarray() if sp.issparse(text) else text, np.float32))
    M = torch.from_numpy(np.asarray(meta, np.float32))

    class IDOnlyRecommender(nn.Module):
        def __init__(self):
            super().__init__()
            self.user_embedding, self.item_embedding = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            nn.init.normal_(self.user_embedding.weight, std=0.1); nn.init.normal_(self.item_embedding.weight, std=0.1)

        def forward(self, u, i, id_available=None, drop=0.0):
            return (self.user_embedding(u) * self.item_embedding(i)).sum(1), None

    class MultimodalRecommender(nn.Module):
        def __init__(self):
            super().__init__()
            self.user_embedding, self.item_embedding = nn.Embedding(n_users, dim), nn.Embedding(n_items, dim)
            self.text_projection = nn.Sequential(nn.Linear(T.shape[1], dim), nn.ReLU(), nn.Linear(dim, dim))
            self.meta_projection = nn.Sequential(nn.Linear(M.shape[1], dim), nn.ReLU(), nn.Linear(dim, dim))
            self.gate_network = nn.Sequential(nn.Linear(dim * 4, 64), nn.ReLU(), nn.Linear(64, 3))   # 사용자 + ID + 텍스트 + 메타
            nn.init.normal_(self.user_embedding.weight, std=0.1); nn.init.normal_(self.item_embedding.weight, std=0.1)

        def forward(self, u, i, id_available=None, drop=0.0):
            uv, idv = self.user_embedding(u), self.item_embedding(i)
            tv, mv = self.text_projection(T)[i], self.meta_projection(M)[i]
            logits = self.gate_network(torch.cat([uv, idv, tv, mv], dim=1))
            avail = torch.ones(len(i), dtype=torch.bool) if id_available is None else id_available
            if drop > 0:                                       # 학습 중 일부 ID를 가려 콘텐츠만으로도 맞히게 한다
                avail = avail & (torch.rand(len(i)) > drop)
            allowed = torch.stack([avail, torch.ones_like(avail), torch.ones_like(avail)], dim=1)
            g = F.softmax(logits.masked_fill(~allowed, -1e9), dim=1)
            item = g[:, 0:1] * idv + g[:, 1:2] * tv + g[:, 2:3] * mv
            return (uv * item).sum(1), (g, tv, mv)

    model = IDOnlyRecommender() if kind == "id" else MultimodalRecommender()
    lr = (0.01 if kind == "id" else 0.005) if lr is None else lr
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=(0.0 if kind == "id" else weight_decay))
    target_gate = torch.tensor([0.2, 0.4, 0.4])
    drop = id_dropout if kind == "multimodal" else 0.0
    last = float("nan")
    for _ in range(epochs):
        model.train()
        j = _sample_negatives(pu, n_items, keys, rng, pool=warm)
        order = rng.permutation(len(pu))
        for s in range(0, len(order), batch):
            b = order[s:s + batch]
            ub, ib, jb = (torch.from_numpy(x[b]) for x in (pu, pi, j))
            sp_pos, ep = model(ub, ib, drop=drop)
            sp_neg, en = model(ub, jb, drop=drop)
            bpr = -F.logsigmoid(sp_pos - sp_neg).mean()
            out = bpr
            if kind == "multimodal":
                align = (1.0 - F.cosine_similarity(ep[1], ep[2], dim=1)).mean()
                balance = ((ep[0].mean(0) + en[0].mean(0)) / 2.0 - target_gate).pow(2).sum()
                entropy = (-ep[0].clamp_min(1e-8) * ep[0].clamp_min(1e-8).log()).sum(1).mean()
                out = bpr + 0.03 * align + 0.15 * balance - 0.01 * entropy
            opt.zero_grad(); out.backward(); opt.step(); last = bpr.detach().item()
    model.eval()
    avail_items = torch.from_numpy(~cold)
    S = _score_pairs(lambda uu, ii: model(uu, ii, id_available=avail_items[ii])[0], n_users, n_items, torch)
    audit = dict(model="IDOnly" if kind == "id" else "Multimodal", lecture="14-3", dim=dim, epochs=epochs, positives=int(len(pu)),
                 cold_items=int(cold.sum()), final_loss=last)
    if kind == "multimodal":                                   # 단원별 평균 게이트 비중(ID·텍스트·메타)
        with torch.no_grad():
            us = torch.arange(min(n_users, 2048)).repeat_interleave(n_items)
            ii = torch.arange(n_items).repeat(min(n_users, 2048))
            g = model(us, ii, id_available=avail_items[ii])[1][0].reshape(-1, n_items, 3).mean(0).numpy()
        audit["gate_warm"] = [float(x) for x in g[~cold].mean(0)]
        if cold.any():
            audit["gate_cold"] = [float(x) for x in g[cold].mean(0)]
    return MatrixScorer(S, audit)
