"""강의 7·10~14주차 반영분: Top-K 지표(원래 함수와 대조), 노출 지표, NeuMF·GMF·MLP·AutoRec·VAE·RNN·LSTM·GRU·SSM·
Causal Transformer·BERT4Rec·LightGCN, 14-1 맥락 게이트, 14-3 다중 모달(새 단원)."""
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
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).neumf(R, dim=8, epochs=100, lr=0.01, batch=256, mode="gmf"),
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).neumf(R, dim=8, epochs=30, lr=0.01, batch=256, mode="mlp"),
    lambda R: __import__("etfrec.course_models", fromlist=["x"]).vae(R, hidden=16, latent=4, epochs=300),
], ids=["neumf_bce", "neumf_bpr", "autorec", "lightgcn", "gmf", "mlp", "vae"])
def test_collaborative_models_learn_the_group_structure(fit):
    R, held = _blocks()
    model = fit(R)
    assert model.S.shape == R.shape and np.isfinite(model.S).all()
    # 비워 둔 단원은 같은 무리의 단원이므로, 무리 밖 6개보다 위에 와야 한다: 무리 안 남은 후보는 그 단원 하나뿐
    assert _block_accuracy(model, R, held) > 0.9
    again = fit(R)
    np.testing.assert_allclose(model.S, again.S, rtol=1e-5, atol=1e-5)    # 같은 seed면 같은 결과


@needs_torch
@pytest.mark.parametrize("kind", ["rnn", "lstm", "gru", "ssm", "transformer", "bert4rec"])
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


@needs_torch
def test_positive_only_autorec_cannot_rank():
    """11-2의 비교: 양성만 마스크로 학습하면 모든 칸을 1로 맞추는 쪽으로 가서 무리 구조를 거의 구분하지 못한다."""
    from etfrec.course_models import autorec
    R, held = _blocks()
    negatives = _block_accuracy(autorec(R, hidden=8, epochs=300), R, held)
    positives_only = _block_accuracy(autorec(R, hidden=8, epochs=300, neg_ratio=0), R, held)
    assert negatives > 0.9 and positives_only < negatives


@needs_torch
def test_context_gate_uses_the_hour_band():
    """같은 학습자가 시간대 0에는 단원 0~3, 시간대 2에는 단원 4~7을 본다. ID만으로는 둘을 가를 수 없고, 맥락 게이트는 갈라야 한다."""
    from etfrec.course_models import HOUR_BANDS, context_model
    rng = np.random.default_rng(1)
    rows = []
    for u in range(80):
        for t, it in enumerate(rng.choice(4, 2, replace=False).tolist() + (4 + rng.choice(4, 2, replace=False)).tolist()):
            rows.append(dict(user=u, item=it, week=0, day=t, hour=0 if it < 4 else 2, minute=0, quiz_pass=True))
    log = pd.DataFrame(rows)
    model = context_model(log, np.zeros(80, int), 80, 8, kind="context", dim=8, epochs=60, batch=256)
    assert len(model.by_band) == HOUR_BANDS and model.habitual.shape == (80,)
    morning, evening = model.by_band[0], model.by_band[2]
    assert (morning[:, :4].mean(1) > morning[:, 4:].mean(1)).mean() > 0.9
    assert (evening[:, 4:].mean(1) > evening[:, :4].mean(1)).mean() > 0.9
    assert 0 <= model.audit["top5_changes_with_hour_band"] <= 1
    plain = context_model(log, np.zeros(80, int), 80, 8, kind="id", dim=8, epochs=5, batch=256)
    assert not hasattr(plain, "by_band") and plain.S.shape == (80, 8)


@needs_torch
def test_multimodal_scores_new_units_from_content():
    """14-3: 무리마다 한 단원씩 학습 기록이 없는 새 단원으로 둔다. 메타 특징(무리 표시)이 있으면 다중 모달은 새 단원도
    자기 무리 쪽을 위에 둔다. ID 내적의 새 단원 임베딩은 학습되지 않은 초기값이라 순서가 우연에 달린다(단정하지 않음)."""
    from etfrec.course_models import multimodal
    R, _ = _blocks(n_users=200, seed=3)
    R = R.toarray()
    cold = np.zeros(12, bool); cold[[5, 11]] = True
    R[:, cold] = 0
    meta = np.zeros((12, 2), np.float32); meta[:6, 0] = 1; meta[6:, 1] = 1
    text = sp.csr_matrix(np.eye(12, dtype=np.float32))                      # 단원마다 다른 단어(새 단원에는 정보가 없음)
    own = np.where(np.arange(200) < 100, 5, 11); other = np.where(np.arange(200) < 100, 11, 5)
    mm = multimodal(sp.csr_matrix(R), text, meta, kind="multimodal", dim=8, epochs=40, batch=256, cold_items=cold)
    rows = np.arange(200)
    assert (mm.S[rows, own] > mm.S[rows, other]).mean() > 0.9
    assert mm.audit["gate_cold"][0] == pytest.approx(0.0, abs=1e-6)          # 새 단원은 ID 비중 0
    plain = multimodal(sp.csr_matrix(R), text, meta, kind="id", dim=8, epochs=40, batch=256, cold_items=cold)
    assert plain.audit["cold_items"] == 2 and plain.audit["positives"] == mm.audit["positives"] == int((R > 0).sum())


def test_bert4rec_inputs_put_mask_where_it_is_read():
    from etfrec.course_models import _cloze, _mask_at_end
    seqs = [np.array([3, 1, 4]), np.array([2])]
    X = _cloze([seqs[0], seqs[0]], np.array([1, 2]), 20, 99)
    assert X.tolist() == [[4, 99, 5], [4, 2, 99]]                           # 단원 번호 + 1, 가린 자리는 MASK
    X, at = _mask_at_end(seqs, 20, 99)
    assert X[np.arange(2), at].tolist() == [99, 99] and at.tolist() == [3, 1]
    long = [np.arange(30)]
    X, at = _mask_at_end(long, 20, 99)
    assert X.shape[1] == 20 and at.tolist() == [19] and X[0, 0] == 12          # 최근 19개(단원 11~29 → 12~30) + MASK
