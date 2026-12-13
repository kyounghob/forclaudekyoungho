"""SurveyHybridMLP(scripts/survey_hybrid_mlp_and_e2e_bench.py): 손으로 쓴 BPR 역전파를 수치 미분과 대조하고,
PGD 제약·정합 보정형(가중치 고정·잔차 한도)·PyTorch 동등 구현이 같은 점수를 내는지 확인한다."""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import survey_hybrid_mlp_and_e2e_bench as shb  # noqa: E402


def _toy(n_users=4, n_items=6, pairs=8, seed=0):
    rng = np.random.default_rng(seed)
    u = rng.integers(0, n_users, pairs)
    ip, jn = rng.integers(0, n_items, pairs), rng.integers(0, n_items, pairs)
    sp, sn = rng.normal(size=(pairs, 6)), rng.normal(size=(pairs, 6))
    return u, ip, jn, sp, sn


def _objective(m, batch, wd):
    loss, _ = m.pair_grads(*batch, wd)
    reg = 0.5 * wd * sum(float((x ** 2).sum()) for x in (m.P, m.Q, m.W1, m.w2))
    if not m.freeze_skip:
        reg += 0.5 * wd * float(((m.w_skip - shb.INIT_W / 5.0) ** 2).sum())
    return loss + reg


@pytest.mark.parametrize("bound,freeze", [(None, False), (0.3, True)])
def test_pair_grads_match_finite_differences(bound, freeze):
    m = shb.SurveyHybridMLP(4, 6, emb_dim=3, hidden=5, seed=1, bound=bound, freeze_skip=freeze)
    rng = np.random.default_rng(2)
    for p in (m.P, m.Q, m.W1, m.w2):                                      # 초깃값보다 크게 흔들어 ReLU 경계와 거리를 둔다
        p += rng.normal(0, 0.3, size=p.shape)
    batch, wd, eps = _toy(), 1e-2, 1e-6
    _, grads = m.pair_grads(*batch, wd)
    for name, p, g in zip(("P", "Q", "W1", "b1", "w2", "w_skip"), (m.P, m.Q, m.W1, m.b1, m.w2, m.w_skip), grads):
        if name == "w_skip" and freeze:                                    # 고정한 가중치는 학습하지 않는다(기울기 0)
            assert not g.any()
            continue
        for flat in rng.choice(p.size, size=min(6, p.size), replace=False):
            idx = np.unravel_index(flat, p.shape)
            old = p[idx]
            p[idx] = old + eps
            up = _objective(m, batch, wd)
            p[idx] = old - eps
            down = _objective(m, batch, wd)
            p[idx] = old
            assert g[idx] == pytest.approx((up - down) / (2 * eps), rel=1e-4, abs=1e-8), (name, idx)


def test_pgd_keeps_goal_and_roadmap_weights():
    m = shb.SurveyHybridMLP(4, 6, emb_dim=3, hidden=5, seed=3)
    u, ip, jn, sp, sn = _toy(pairs=64, seed=4)
    m.fit_pairs(u, ip, jn, -sp, sp, epochs=30, lr=0.05, wd=1e-3, batch_size=16, min_goal_w=0.65, seed=5)
    assert (m.w_skip >= 0.05 - 1e-12).all()
    assert (m.w_skip[4:6] >= 0.65 - 1e-12).all()
    assert [n for n, _ in shb.POLICY_WEIGHTS][4:6] == ["r:goal", "r:roadmap"]   # 4:6이 목적·로드맵 가중치라는 전제


def test_aligned_keeps_policy_weights_and_bounds_residual():
    m = shb.SurveyHybridMLP(4, 6, emb_dim=3, hidden=5, seed=6, bound=0.1, freeze_skip=True)
    u, ip, jn, sp, sn = _toy(pairs=64, seed=7)
    m.fit_pairs(u, ip, jn, sp, sn, epochs=20, lr=0.05, wd=1e-3, batch_size=16, seed=8)
    np.testing.assert_array_equal(m.w_skip, shb.INIT_W / 5.0)                # 운영안 비율 그대로
    rng = np.random.default_rng(9)
    users, items, sig = rng.integers(0, 4, 5), rng.integers(0, 6, (5, 6)), rng.normal(size=(5, 6, 6))
    residual = m.score_rows(users, items, sig) - sig @ m.w_skip
    assert np.abs(residual).max() <= 0.1 + 1e-12


@pytest.mark.skipif(shb.SurveyHybridMLPTorch is None, reason="torch 없음")
def test_torch_module_matches_numpy_scores():
    import torch
    m = shb.SurveyHybridMLP(5, 7, emb_dim=8, hidden=32, seed=10)
    rng = np.random.default_rng(11)
    for p in (m.P, m.Q, m.W1, m.b1, m.w2):
        p += rng.normal(0, 0.2, size=p.shape)
    t = shb.SurveyHybridMLPTorch(5, 7, emb_dim=8, hidden=32)
    with torch.no_grad():
        t.u_emb.weight.copy_(torch.tensor(m.P, dtype=torch.float32))
        t.i_emb.weight.copy_(torch.tensor(m.Q, dtype=torch.float32))
        t.fc1.weight.copy_(torch.tensor(m.W1.T, dtype=torch.float32))
        t.fc1.bias.copy_(torch.tensor(m.b1, dtype=torch.float32))
        t.fc2.weight.copy_(torch.tensor(m.w2[None, :], dtype=torch.float32))
        t.w_skip.copy_(torch.tensor(m.w_skip, dtype=torch.float32))
    u, i, s = rng.integers(0, 5, 12), rng.integers(0, 7, 12), rng.normal(size=(12, 6))
    expected = m.score_rows(u, i[:, None], s[:, None, :])[:, 0]
    got = t(torch.tensor(u), torch.tensor(i), torch.tensor(s, dtype=torch.float32)).detach().numpy()
    np.testing.assert_allclose(got, expected, rtol=1e-5, atol=1e-5)
    t.w_skip.data[:] = torch.tensor([0.0, 1.0, 1.0, 0.0, 0.1, 0.2])
    t.project_stage_weights(0.65)
    w = t.w_skip.detach()
    assert float(w.min()) >= 0.05 - 1e-6 and float(w[4:6].min()) >= 0.65 - 1e-6     # float32 반올림


def test_seed_data_uses_the_catalog_that_generated_the_data():
    """시드마다 짧은 단원 구분이 다르므로 기본(seed 42) 카탈로그를 다른 시드에 쓰면 신호가 데이터와 어긋난다."""
    from etfrec.catalog import Catalog
    _, ds, cat = shb.seed_data(20261023, n_learners=300)
    assert cat is ds.catalog
    assert np.array_equal(cat.item_short, Catalog.default(seed=20261023).item_short)
    assert int((cat.item_short != Catalog.default().item_short).sum()) == 24
