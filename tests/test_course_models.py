"""강의 7·10~14주차 반영분: Top-K 지표(원래 함수와 대조), 노출 지표, NeuMF·AutoRec·GRU·Causal Transformer·LightGCN."""
import numpy as np
import pandas as pd
import pytest
import scipy.sparse as sp

from etfrec import neural
from etfrec.evaluation import exposure_stats, precision_at_k, recall_at_k, reciprocal_rank, topk_metrics
from etfrec.signals import CandidateBatch


def test_topk_metrics_match_lecture_functions():
    rng = np.random.default_rng(0)
    R, L, k = 40, 9, 5
    cand = rng.permutation(np.tile(np.arange(L), (R, 1)).T).T
    cand[rng.random((R, L)) < 0.15] = -1                                   # 빈 후보 칸
    rel = rng.random((R, L)) < 0.3
    cands = CandidateBatch(user=np.arange(R), cand=cand, rel=rel)
    sel = np.argsort(-rng.random((R, L)), 1)[:, :k]
    sel[rng.random((R, k)) < 0.1] = -1                                     # 짧은 목록
    p, r, rr = topk_metrics(sel, cands, k)
    for row in range(R):
        rec = [cand[row, s] if s >= 0 and cand[row, s] >= 0 else None for s in sel[row]]   # 빈칸도 자리를 차지(row_metrics의 NDCG와 같은 규칙)
        relevant = set(cand[row][cands.rel[row]].tolist())
        assert p[row] == pytest.approx(precision_at_k(rec, relevant, k))
        assert r[row] == pytest.approx(recall_at_k(rec, relevant, k))
        assert rr[row] == pytest.approx(reciprocal_rank(rec, relevant, k))
    cands.full_relevant_count = cands.rel.sum(1) + 1                       # 후보 밖 정답이 있으면 재현율 분모가 커진다
    assert (topk_metrics(sel, cands, k)[1] <= r + 1e-12).all()


def test_exposure_stats():
    even = exposure_stats(np.tile(np.arange(5), (4, 1)), n_pool=5)
    assert even["coverage"] == 1.0 and even["exposure_gini"] == pytest.approx(0.0) and even["top1_share"] == pytest.approx(0.2)
    one = exposure_stats(np.zeros((4, 5), int), n_pool=10)
    assert one["coverage"] == pytest.approx(0.1) and one["exposure_gini"] > 0.85 and one["top1_share"] == 1.0
    assert exposure_stats(np.full((3, 5), -1), n_pool=5)["coverage"] == 0.0


needs_torch = pytest.mark.skipif(not neural.HAS_TORCH, reason="torch 없음: 딥러닝 추천 모델을 학습하지 않음")


def _blocks(n_users=120, n_items=12, seed=0):
    """두 무리: 앞 절반 사용자는 단원 0~5, 뒤 절반은 6~11을 본다. 각자 한 단원씩 비워 두고 그 단원이 무리 쪽 위에 오는지 본다."""
    rng = np.random.default_rng(seed)
    R = np.zeros((n_users, n_items), np.float32)
    held = np.zeros(n_users, int)
    for u in range(n_users):
        block = np.arange(6) if u < n_users // 2 else np.arange(6, 12)
        held[u] = rng.choice(block)
        R[u, [i for i in block if i != held[u]]] = 1
    return sp.csr_matrix(R), held


def _block_accuracy(scorer, R, held):
    S = scorer.S.copy()
    S[R.toarray() > 0] = -np.inf                                             # 이미 본 단원 제외
    return float((S.argmax(1) == held).mean())


@needs_torch
@pytest.mark.parametrize("fit", [
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).neumf(R, dim=8, epochs=30, loss="bce", lr=0.01, batch=256),
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).neumf(R, dim=8, epochs=30, loss="bpr", lr=0.01, batch=256),
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).autorec(R, hidden=8, epochs=300, corruption=0.2),
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).lightgcn(R, dim=8, epochs=40, batch=256),
], ids=["neumf_bce", "neumf_bpr", "autorec", "lightgcn"])
def test_collaborative_models_learn_the_group_structure(fit):
    R, held = _blocks()
    model = fit(R)
    assert model.S.shape == R.shape and np.isfinite(model.S).all()
    # 비워 둔 단원은 같은 무리의 단원이므로, 무리 밖 6개보다 위에 와야 한다: 무리 안 남은 후보는 그 단원 하나뿐
    assert _block_accuracy(model, R, held) > 0.9
    again = fit(R)
    np.testing.assert_allclose(model.S, again.S, rtol=1e-5, atol=1e-5)    # 같은 seed면 같은 결과


@needs_torch
@pytest.mark.parametrize("kind", ["gru", "transformer"])
def test_sequence_models_learn_next_unit(kind):
    from etfrec.course_models import build_sequences, sequence_model
    # 학습 경로 0→1→2→3→4 를 반복: 마지막 단원 다음은 경로의 다음 단원이어야 한다
    rows = []
    for u in range(60):
        L = 2 + u % 4
        for t, it in enumerate(range(L)):
            rows.append(dict(user=u, item=it, week=0, day=t, hour=9, minute=0, quiz_pass=True))
            rows.append(dict(user=u, item=it, week=0, day=t, hour=9, minute=1, quiz_pass=False))   # 연속 재시도는 하나로
    log = pd.DataFrame(rows)
    seqs = build_sequences(log, 61, "attempt")
    assert seqs[0].tolist() == [0, 1] and seqs[60].size == 0
    assert build_sequences(log, 61, "pass")[1].tolist() == [0, 1, 2]
    model = sequence_model(seqs, 6, kind=kind, dim=16, epochs=40, lr=0.01, batch=64)
    pred = model.S[:60].argmax(1)
    expect = np.array([len(s) for s in seqs[:60]])                         # 길이 L 경로의 다음 단원 = L
    seen = expect <= 4                                                     # 학습에서 정답으로 나온 적 있는 다음 단원만
    assert (pred[seen] == expect[seen]).mean() > 0.9
    assert (model.S[60] == 0).all() and model.audit["users_with_history"] == 60


def test_sequences_respect_time_order():
    from etfrec.course_models import build_sequences
    log = pd.DataFrame(dict(user=[0, 0, 0], item=[5, 3, 4], week=[1, 0, 0], day=[0, 2, 1], hour=[0, 0, 0], minute=[0, 0, 0],
                            quiz_pass=[True, True, True]))
    assert build_sequences(log, 1, "attempt")[0].tolist() == [4, 3, 5]
    with pytest.raises(ValueError):
        build_sequences(log, 1, "other")
