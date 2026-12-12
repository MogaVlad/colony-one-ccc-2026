"""Hand-coded policy/value ONNX model for Colony: One (no training).

value  = tanh(material + kernel centrality - own-Kernel danger)
policy = capture bonus + central targets - Kernel moves into enemy 2-action reach - other moves into 1-action reach
Threat maps are fixed-weight 9x9 convolutions over the enemy planes; all ops are Conv/Gemm/Mul/Add/Tanh/Reshape.

Usage: python build_model.py [out.onnx]
"""
import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

N = 8
PIECE_VAL = {0: 0.25, 1: 0.35, 2: 0.30, 3: 0.30, 4: 0.40, 5: 0.0}  # Ping, Daemon, Exploit, Trace, Ice, Kernel
K = 9  # conv footprint (offsets -4..4)
KNIGHT = [(a, b) for a in (-2, -1, 1, 2) for b in (-2, -1, 1, 2) if abs(a) != abs(b)]


def ring(r, c):
    return min(r, c, N - 1 - r, N - 1 - c)


def footprint(offsets, w):
    m = np.zeros((K, K), np.float32)
    for dr, dc in offsets:
        if abs(dr) <= 4 and abs(dc) <= 4:
            m[4 + dr, 4 + dc] = max(m[4 + dr, 4 + dc], w)
    return m


def reach_sets():
    """Offsets (from the enemy piece) it can capture on, in 1 action and in 2 actions (blockers ignored)."""
    k1 = [(a, b) for a in (-1, 0, 1) for b in (-1, 0, 1) if a or b]
    k2 = list({(a + c, b + d) for a, b in k1 for c, d in k1} | set(k1))
    e1 = KNIGHT
    e2 = list({(a + c, b + d) for a, b in e1 for c, d in e1} | set(e1))
    diag = [(s * d, t * d) for d in (1, 2) for s in (-1, 1) for t in (-1, 1)]
    orth = [(s * d, 0) for d in (1, 2) for s in (-1, 1)] + [(0, s * d) for d in (1, 2) for s in (-1, 1)]
    p1 = diag
    p2 = list({(a + c, b + d) for a, b in orth for c, d in diag} | set(diag))
    return k1, k2, e1, e2, p1, p2


def build(path):
    # ---- value weights (linear on flattened planes)
    Wv = np.zeros((16, N, N), np.float32)
    for p, v in PIECE_VAL.items():
        Wv[p] += v
        Wv[p + 6] -= v
    for r in range(N):
        for c in range(N):
            Wv[5, r, c] += 0.08 * ring(r, c)
            Wv[11, r, c] -= 0.08 * ring(r, c)
    Wv = Wv.reshape(16 * N * N, 1)

    # ---- to-square score from planes (captures) + centrality bias
    Wt = np.zeros((16, N, N, N * N), np.float32)
    for r in range(N):
        for c in range(N):
            s = r * N + c
            for p in range(6, 11):
                Wt[p, r, c, s] += 3.0
            Wt[11, r, c, s] += 8.0
    base_to = np.array([0.3 * ring(r, c) for r in range(N) for c in range(N)], np.float32)
    Wt = Wt.reshape(16 * N * N, N * N)

    # ---- own-Kernel-at-from selector (plane 5)
    Wk = np.zeros((16, N, N, N * N), np.float32)
    for r in range(N):
        for c in range(N):
            Wk[5, r, c, r * N + c] = 1.0
    Wk = Wk.reshape(16 * N * N, N * N)

    # ---- threat conv: ch0 = 2-action reach (for Kernel moves), ch1 = 1-action reach (for other pieces)
    k1, k2, e1, e2, p1, p2 = reach_sets()
    Wc = np.zeros((2, 16, K, K), np.float32)
    # conv correlates: out[r,c] += w[dr,dc] * in[r+dr-4, c+dc-4]; enemy at (r+o) threatens r  ⇒ weight at offset -o
    neg = lambda s: [(-a, -b) for a, b in s]
    Wc[0, 11] = footprint(neg(k2), 1.0)
    Wc[0, 8] = np.maximum(footprint(neg(e1), 1.0), footprint(neg(e2), 0.6))
    Wc[0, 6] = np.maximum(footprint(neg(p1), 1.0), footprint(neg(p2), 0.6))
    Wc[1, 11] = footprint(neg(k1), 1.0)
    Wc[1, 8] = footprint(neg(e1), 1.0)
    Wc[1, 6] = footprint(neg(p1), 1.0)
    bc = np.zeros((2,), np.float32)

    # ---- expanders (B,64) -> (B,4096)
    A = np.zeros((N * N, 4096), np.float32)
    Bm = np.zeros((N * N, 4096), np.float32)
    for f in range(N * N):
        for t in range(N * N):
            A[f, f * 64 + t] = 1.0
            Bm[t, f * 64 + t] = 1.0

    W_KDANGER, W_DANGER, W_VDANGER, W_ESCAPE, W_DANGER2 = 4.0, 1.5, 0.6, 3.0, 0.5
    inits = [
        numpy_helper.from_array(Wv, 'Wv'), numpy_helper.from_array(np.zeros((1,), np.float32), 'bv'),
        numpy_helper.from_array(Wt, 'Wt'), numpy_helper.from_array(base_to, 'bt'),
        numpy_helper.from_array(Wk, 'Wk'), numpy_helper.from_array(np.zeros((N * N,), np.float32), 'b0'),
        numpy_helper.from_array(Wc, 'Wc'), numpy_helper.from_array(bc, 'bc'),
        numpy_helper.from_array(A, 'A'), numpy_helper.from_array(Bm, 'Bm'),
        numpy_helper.from_array(np.array([-1], np.int64), 'shape_b'),
        numpy_helper.from_array(np.array(-W_KDANGER, np.float32), 'c_kd'),
        numpy_helper.from_array(np.array(-W_DANGER, np.float32), 'c_d'),
        numpy_helper.from_array(np.array(-W_VDANGER, np.float32), 'c_vd'),
        numpy_helper.from_array(np.array(1.0, np.float32), 'one'),
        numpy_helper.from_array(np.array(W_ESCAPE, np.float32), 'c_esc'),
        numpy_helper.from_array(np.array(-W_DANGER2, np.float32), 'c_d2'),
        numpy_helper.from_array(np.array([64, 64], np.int64), 'split2'),
        numpy_helper.from_array(np.ones((N * N, 1), np.float32), 'ones64'),
    ]
    nodes = [
        helper.make_node('Flatten', ['observation'], ['flat'], axis=1),
        helper.make_node('Conv', ['observation', 'Wc', 'bc'], ['threat'], pads=[4, 4, 4, 4], kernel_shape=[K, K]),
        helper.make_node('Flatten', ['threat'], ['threat_flat'], axis=1),
        helper.make_node('Split', ['threat_flat', 'split2'], ['t2', 't1'], axis=1),
        helper.make_node('Gemm', ['flat', 'Wk', 'b0'], ['kfrom']),            # own kernel at square (B,64)
        # value
        helper.make_node('Gemm', ['flat', 'Wv', 'bv'], ['v1']),
        helper.make_node('Mul', ['kfrom', 't2'], ['kd']),
        helper.make_node('Gemm', ['kd', 'ones64'], ['kd_sum']),
        helper.make_node('Mul', ['kd_sum', 'c_vd'], ['kd_v']),
        helper.make_node('Add', ['v1', 'kd_v'], ['v2']),
        helper.make_node('Tanh', ['v2'], ['v3']),
        helper.make_node('Reshape', ['v3', 'shape_b'], ['value']),
        # policy
        helper.make_node('Gemm', ['flat', 'Wt', 'bt'], ['to_score']),
        helper.make_node('Gemm', ['to_score', 'Bm'], ['pt']),
        helper.make_node('Gemm', ['kfrom', 'A'], ['kf_x']),                 # 1 where from = own kernel
        helper.make_node('Gemm', ['t2', 'Bm'], ['t2_x']),
        helper.make_node('Gemm', ['t1', 'Bm'], ['t1_x']),
        helper.make_node('Mul', ['kf_x', 't2_x'], ['kpen0']),
        helper.make_node('Mul', ['kpen0', 'c_kd'], ['kpen']),
        helper.make_node('Sub', ['one', 'kf_x'], ['nkf_x']),
        helper.make_node('Mul', ['nkf_x', 't1_x'], ['pen0']),
        helper.make_node('Mul', ['pen0', 'c_d'], ['pen']),
        helper.make_node('Add', ['pt', 'kpen'], ['p1']),
        helper.make_node('Add', ['p1', 'pen'], ['p2']),
        # escape bonus: Kernel moves away from a threatened square
        helper.make_node('Gemm', ['kd', 'A'], ['kd_x']),                    # threat2 at the Kernel's own square, per from
        helper.make_node('Mul', ['kd_x', 'c_esc'], ['esc']),
        helper.make_node('Add', ['p2', 'esc'], ['p3']),
        # other pieces: mild penalty for 2-action reach too
        helper.make_node('Mul', ['nkf_x', 't2_x'], ['pen20']),
        helper.make_node('Mul', ['pen20', 'c_d2'], ['pen2']),
        helper.make_node('Add', ['p3', 'pen2'], ['policy']),
    ]
    graph = helper.make_graph(
        nodes, 'colony_handcoded',
        [helper.make_tensor_value_info('observation', TensorProto.FLOAT, ['batch', 16, N, N])],
        [helper.make_tensor_value_info('policy', TensorProto.FLOAT, ['batch', 4096]),
         helper.make_tensor_value_info('value', TensorProto.FLOAT, ['batch'])],
        initializer=inits)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 17)])
    model.ir_version = 8
    onnx.checker.check_model(model)
    onnx.save(model, path)
    print('saved', path, Path(path).stat().st_size, 'bytes')


if __name__ == '__main__':
    build(sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).parent / 'model.onnx'))
