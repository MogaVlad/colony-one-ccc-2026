"""AlphaZero-style net: tiny ResNet policy/value net for Colony: One + ONNX export."""
import torch, torch.nn as nn, torch.nn.functional as F


class ResBlock(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.c1 = nn.Conv2d(c, c, 3, padding=1, bias=False); self.b1 = nn.BatchNorm2d(c)
        self.c2 = nn.Conv2d(c, c, 3, padding=1, bias=False); self.b2 = nn.BatchNorm2d(c)

    def forward(self, x):
        y = F.relu(self.b1(self.c1(x)))
        y = self.b2(self.c2(y))
        return F.relu(x + y)


class Net(nn.Module):
    def __init__(self, ch=48, blocks=4, pc=24):
        super().__init__()
        self.stem = nn.Sequential(nn.Conv2d(16, ch, 3, padding=1, bias=False), nn.BatchNorm2d(ch), nn.ReLU())
        self.blocks = nn.Sequential(*[ResBlock(ch) for _ in range(blocks)])
        self.pc = pc
        # policy: logits[from, to] = <f(from), t(to)> + bf(from) + bt(to)
        self.pf = nn.Conv2d(ch, pc, 1)
        self.pt = nn.Conv2d(ch, pc, 1)
        self.bf = nn.Conv2d(ch, 1, 1)
        self.bt = nn.Conv2d(ch, 1, 1)
        # value
        self.vc = nn.Sequential(nn.Conv2d(ch, 8, 1), nn.BatchNorm2d(8), nn.ReLU())
        self.v1 = nn.Linear(8 * 64, 64)
        self.v2 = nn.Linear(64, 1)

    def forward(self, x):
        h = self.blocks(self.stem(x))
        f = self.pf(h).reshape(-1, self.pc, 64)            # (B, pc, 64)
        t = self.pt(h).reshape(-1, self.pc, 64)            # (B, pc, 64)
        logits = torch.matmul(f.transpose(1, 2), t) / (self.pc ** 0.5)  # (B, 64from, 64to)
        logits = logits + self.bf(h).reshape(-1, 64, 1) + self.bt(h).reshape(-1, 1, 64)
        policy = logits.reshape(-1, 4096)
        v = self.vc(h).flatten(1)
        v = torch.tanh(self.v2(F.relu(self.v1(v)))).reshape(-1)
        return policy, v


def export_onnx(model, path):
    model = model.eval().cpu()
    dummy = torch.zeros(2, 16, 8, 8)
    torch.onnx.export(
        model, (dummy,), str(path), opset_version=17, dynamo=False,
        input_names=["observation"], output_names=["policy", "value"],
        dynamic_axes={"observation": {0: "batch"}, "policy": {0: "batch"}, "value": {0: "batch"}},
        do_constant_folding=True,
    )
    import onnx
    m = onnx.load(str(path))
    def set_shape(vi, dims):
        tp = vi.type.tensor_type
        del tp.shape.dim[:]
        for d in dims:
            nd = tp.shape.dim.add()
            if isinstance(d, str): nd.dim_param = d
            else: nd.dim_value = d
    # Constant nodes are not allowed: turn them into initializers
    from onnx import numpy_helper
    keep = []
    for node in m.graph.node:
        if node.op_type == "Constant":
            attr = node.attribute[0]
            t = attr.t if attr.name == "value" else None
            if t is None:
                raise ValueError("unsupported Constant attr " + attr.name)
            t = onnx.TensorProto(); t.CopyFrom(attr.t); t.name = node.output[0]
            m.graph.initializer.append(t)
        else:
            keep.append(node)
    del m.graph.node[:]
    m.graph.node.extend(keep)
    set_shape(m.graph.input[0], ["batch", 16, 8, 8])
    set_shape(m.graph.output[0], ["batch", 4096])
    set_shape(m.graph.output[1], ["batch"])
    onnx.checker.check_model(m)
    onnx.save(m, str(path))


if __name__ == "__main__":
    import sys
    n = Net()
    print("params", sum(p.numel() for p in n.parameters()))
    export_onnx(n, sys.argv[1] if len(sys.argv) > 1 else "model.onnx")
