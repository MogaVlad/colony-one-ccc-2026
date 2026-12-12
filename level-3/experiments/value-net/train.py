"""Value-only trainer: conv value net on MC outcome targets; policy head = constant zeros.
Usage: train.py <out.onnx> <epochs> <data1.npz[:weight]> [data2.npz[:weight] ...] [--init ckpt.pt] [--ch 48 --fc 128 --lr 1e-3]
"""
import sys, time
from pathlib import Path
import numpy as np
import torch, torch.nn as nn, torch.nn.functional as F

HERE = Path(__file__).resolve().parent


class ValueNet(nn.Module):
    def __init__(self, ch=48, fc=128):
        super().__init__()
        self.c1 = nn.Conv2d(16, ch, 3, padding=1)
        self.c2 = nn.Conv2d(ch, ch, 3, padding=1)
        self.c3 = nn.Conv2d(ch, ch, 3, padding=1)
        self.c4 = nn.Conv2d(ch, ch, 3, padding=1)
        self.f1 = nn.Linear(ch * 64, fc)
        self.f2 = nn.Linear(fc, 1)
        self.register_buffer("zero_w", torch.zeros(1, 4096))

    def forward(self, x):
        h = F.relu(self.c1(x))
        h = F.relu(self.c2(h)) + h
        h = F.relu(self.c3(h)) + h
        h = F.relu(self.c4(h)) + h
        h = F.relu(self.f1(h.flatten(1)))
        v = torch.tanh(self.f2(h))          # (B,1)
        pol = v @ self.zero_w                # (B,4096) zeros
        return pol, v.squeeze(1)


def to_planes(codes, scal, dev):
    """codes (B,64) uint8, scal (B,3) -> (B,16,8,8) float32"""
    c = codes.to(dev).long()
    oh = F.one_hot(c, 14)[..., 1:].permute(0, 2, 1).float().reshape(-1, 13, 8, 8)
    s = scal.to(dev).float()[:, :, None, None].expand(-1, 3, 8, 8)
    return torch.cat([oh, s], 1)


def load(specs):
    C, S, Z, G, W = [], [], [], [], []
    goff = 0
    for sp in specs:
        p, sep, w = sp.rpartition(".npz:")  # "file.npz" or "file.npz:weight"
        p, w = (p + ".npz", w) if sep else (sp, "1")
        d = np.load(p)
        C.append(d["codes"]); S.append(d["scal"]); Z.append(d["z"]); G.append(d["gid"] + goff); W.append(np.full(len(d["z"]), float(w), np.float32))
        goff += int(d["gid"].max()) + 1
        print(f"{p}: {len(d['z'])} positions, weight {w}")
    return np.concatenate(C), np.concatenate(S), np.concatenate(Z), np.concatenate(G), np.concatenate(W)


def export(net, path):
    net = net.cpu().eval()
    x = torch.zeros(2, 16, 8, 8)
    torch.onnx.export(net, x, str(path), input_names=["observation"], output_names=["policy", "value"],
                      dynamic_axes={"observation": {0: "batch"}, "policy": {0: "batch"}, "value": {0: "batch"}},
                      opset_version=17, dynamo=False, do_constant_folding=True)
    import onnx
    m = onnx.load(str(path)); onnx.checker.check_model(m)
    print("ops:", sorted({n.op_type for n in m.graph.node}), "size", Path(path).stat().st_size)


def main():
    out, epochs = sys.argv[1], int(sys.argv[2])
    args = sys.argv[3:]
    opt_ = {"--init": None, "--ch": 48, "--fc": 128, "--lr": 1e-3, "--bs": 2048}
    specs = []
    i = 0
    while i < len(args):
        if args[i] in opt_: opt_[args[i]] = args[i + 1]; i += 2
        else: specs.append(args[i]); i += 1
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(0); np.random.seed(0)
    codes, scal, z, gid, w = load(specs)
    val = (gid % 50 == 0)
    tr = ~val
    print(f"train {tr.sum()} val {val.sum()} mean z {z.mean():.3f}")
    codes_t = torch.from_numpy(codes); scal_t = torch.from_numpy(scal.astype(np.float32)); z_t = torch.from_numpy(z.astype(np.float32)); w_t = torch.from_numpy(w)
    tr_idx = np.nonzero(tr)[0]; va_idx = np.nonzero(val)[0]
    net = ValueNet(int(opt_["--ch"]), int(opt_["--fc"])).to(dev)
    if opt_["--init"]: net.load_state_dict(torch.load(opt_["--init"], map_location=dev)); print("init from", opt_["--init"])
    bs = int(opt_["--bs"]); lr = float(opt_["--lr"])
    steps = epochs * (len(tr_idx) // bs)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=lr, total_steps=steps, pct_start=0.1)
    t0 = time.time(); step = 0
    for ep in range(epochs):
        net.train()
        perm = np.random.permutation(tr_idx)
        tl = 0.0; n = 0
        for b in range(0, len(perm) - bs + 1, bs):
            idx = torch.from_numpy(perm[b:b + bs])
            x = to_planes(codes_t[idx], scal_t[idx], dev); y = z_t[idx].to(dev); ww = w_t[idx].to(dev)
            _, v = net(x)
            loss = (ww * (v - y) ** 2).sum() / ww.sum()
            opt.zero_grad(); loss.backward(); opt.step(); sched.step(); step += 1
            tl += loss.item() * bs; n += bs
        net.eval(); vl = 0.0; acc = 0.0; m = 0
        with torch.no_grad():
            for b in range(0, len(va_idx), 8192):
                idx = torch.from_numpy(va_idx[b:b + 8192])
                x = to_planes(codes_t[idx], scal_t[idx], dev); y = z_t[idx].to(dev)
                _, v = net(x)
                vl += ((v - y) ** 2).sum().item(); acc += ((v > 0) == (y > 0)).float().sum().item(); m += len(idx)
        print(f"ep {ep+1}/{epochs} train mse {tl/n:.4f} val mse {vl/m:.4f} val sign-acc {acc/m:.4f} {time.time()-t0:.0f}s", flush=True)
    torch.save(net.state_dict(), str(Path(out).with_suffix(".pt")))
    export(net, out)


if __name__ == "__main__":
    main()
