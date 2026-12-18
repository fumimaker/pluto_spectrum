#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy", "pyqtgraph", "PyQt6", "pyadi-iio", "pylibiio<1"]  # 手元の libiio は 0.26 (1.x 用 pylibiio だと読めない)
# ///
"""PlutoSDR (ADALM-PLUTO) 簡易スペアナ: 916.8 MHz 付近の電力を見る。

  uv run pluto_spectrum.py                 # 実機 (USB 自動検出)
  uv run pluto_spectrum.py --sim           # 実機なし (合成信号)
  uv run pluto_spectrum.py --sim --headless --duration 3

電力の定義 (サンプルは 12bit, ±2048 = 0 dBFS で正規化):
  - スペクトル表示 / P@fc : Hann 窓のコヒーレントゲイン補正 (振幅1の複素正弦波 = 0 dBFS)
  - ch_power             : ENBW 補正した bin 電力を chbw 内で積分 (全 bin 合計 = 時間領域の平均電力)
  - peak                 : ピーク ±3bin の bin 電力積分 (スカロッピング誤差なし)
  - noise_floor          : bin 電力の中央値 [dBFS/bin]
  - dBm                  : dBFS + cal - gain
    cal 既定 2.5 dB = 熱雑音基準の概算 (gain60/71 の入力換算雑音 -144.8 dBFS/bin, kTB=-146.3 dBm/bin, NF≈4 dB 仮定。±3 dB 程度)
    正確に出すには信号発生器等の既知電力で --cal を決める
"""
from __future__ import annotations

import argparse
import sys
import time

import numpy as np

FULL_SCALE = 2048.0  # AD9363 12bit
PEAK_HALF_BINS = 3
DC_GUARD_BINS = 8  # LO 直上 (DC スパイク) をピーク探索から除外


def db(x):
    return 10.0 * np.log10(np.maximum(x, 1e-20))


# ---------------------------------------------------------------- 信号処理
class Spectrum:
    def __init__(self, n, fs, lo, fc, chbw, avg):
        self.n, self.fs, self.lo, self.fc, self.chbw = n, fs, lo, fc, chbw
        k = np.arange(n)
        self.win = 0.5 - 0.5 * np.cos(2 * np.pi * k / n)  # periodic Hann
        s1, s2 = self.win.sum(), (self.win ** 2).sum()
        self.bin_norm = 1.0 / (n * s2)          # |X|^2 -> bin 電力 (Parseval)
        self.enbw_bins = n * s2 / s1 ** 2        # Hann = 1.5
        self.freqs = lo + np.fft.fftshift(np.fft.fftfreq(n, 1.0 / fs))
        self.df = fs / n
        self.ch_mask = np.abs(self.freqs - fc) <= chbw / 2 + 1e-6
        self.fc_bin = int(np.argmin(np.abs(self.freqs - fc)))
        dc = int(np.argmin(np.abs(self.freqs - lo)))
        self.peak_mask = np.ones(n, bool)
        self.peak_mask[max(0, dc - DC_GUARD_BINS): dc + DC_GUARD_BINS + 1] = False
        self.alpha = 1.0 / max(1, avg)
        self.avg_bin = None   # 平均 bin 電力 (線形)
        self.inst_trace = None  # 最新フレーム表示値 (dBFS, コヒーレント補正)
        self.max_trace = None

    def reset_max(self):
        self.max_trace = None

    def process(self, raw):
        x = np.asarray(raw, dtype=np.complex128) / FULL_SCALE
        X = np.fft.fftshift(np.fft.fft(x * self.win))
        p = (X.real ** 2 + X.imag ** 2) * self.bin_norm
        if self.avg_bin is None:
            self.avg_bin = p
        else:
            self.avg_bin += self.alpha * (p - self.avg_bin)
        self.inst_trace = db(p * self.enbw_bins)
        self.max_trace = self.inst_trace.copy() if self.max_trace is None else np.maximum(self.max_trace, self.inst_trace)

    def avg_trace(self):
        """表示用 (コヒーレント補正, トーンが真値で読める) dBFS"""
        return db(self.avg_bin * self.enbw_bins)

    def band_power(self, f0, bw):
        m = np.abs(self.freqs - f0) <= bw / 2 + 1e-6
        return db(self.avg_bin[m].sum())

    def metrics(self):
        a = self.avg_bin
        tr = self.avg_trace()
        idx = np.flatnonzero(self.peak_mask)
        k = int(idx[np.argmax(tr[idx])])
        lo_k, hi_k = max(0, k - PEAK_HALF_BINS), min(self.n, k + PEAK_HALF_BINS + 1)
        # 放物線補間でピーク周波数を微調整
        if 0 < k < self.n - 1:
            y0, y1, y2 = tr[k - 1], tr[k], tr[k + 1]
            den = y0 - 2 * y1 + y2
            d = 0.5 * (y0 - y2) / den if den != 0 else 0.0
        else:
            d = 0.0
        return {
            "p_fc": float(tr[self.fc_bin]),
            "ch_power": float(db(a[self.ch_mask].sum())),
            "peak_f": float(self.freqs[k] + d * self.df),
            "peak_p": float(db(a[lo_k:hi_k].sum())),
            "noise": float(db(np.median(a))),
            "total": float(db(a.sum())),
        }


# ---------------------------------------------------------------- 信号源
class SimSource:
    """fc にトーン + fc-600kHz に 200kHz 幅の帯域信号 + 白色雑音 (12bit 量子化)"""

    def __init__(self, n, fs, lo, fc, seed=1):
        self.n, self.fs, self.lo = n, fs, lo
        self.rng = np.random.default_rng(seed)
        self.tone_amp, self.tone_f = 0.1, fc                 # -20 dBFS
        self.band_f, self.band_bw, self.band_dbfs = fc - 600e3, 200e3, -40.0
        self.noise_dbfs = -60.0                              # 全帯域 (fs) の合計
        f = np.fft.fftfreq(n, 1.0 / fs)
        self.band_bins = np.flatnonzero(np.abs(f - (self.band_f - lo)) <= self.band_bw / 2)
        self.k = 0
        self.t_next = time.monotonic()

    def expected(self):
        noise_lin = 10 ** (self.noise_dbfs / 10)
        return {
            "tone": 20 * np.log10(self.tone_amp),
            "band": db(10 ** (self.band_dbfs / 10) + noise_lin * self.band_bw / self.fs),
            "noise_bin": self.noise_dbfs - 10 * np.log10(self.n),
        }

    def read(self):
        # 実機と同程度のレートに抑える
        self.t_next += self.n / self.fs
        dt = self.t_next - time.monotonic()
        if dt > 0:
            time.sleep(dt)
        else:
            self.t_next = time.monotonic()
        n, rng = self.n, self.rng
        t = (np.arange(n) + self.k * n) / self.fs
        self.k += 1
        x = self.tone_amp * np.exp(2j * np.pi * (self.tone_f - self.lo) * t)
        B = np.zeros(n, complex)
        B[self.band_bins] = np.exp(2j * np.pi * rng.random(self.band_bins.size))
        b = np.fft.ifft(B)
        b *= np.sqrt(10 ** (self.band_dbfs / 10) / np.mean(np.abs(b) ** 2))
        sig = np.sqrt(10 ** (self.noise_dbfs / 10) / 2)
        w = sig * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        y = (x + b + w) * FULL_SCALE
        return np.clip(np.round(y.real), -2048, 2047) + 1j * np.clip(np.round(y.imag), -2048, 2047)


class PlutoSource:
    def __init__(self, uri, n, fs, lo, gain):
        try:
            import adi  # noqa: PLC0415
        except Exception as e:  # libiio 未導入など
            raise SystemExit(
                f"[エラー] pyadi-iio / libiio を読み込めません: {e}\n"
                "  libiio 本体と pylibiio のメジャー版 (0.x / 1.x) が一致しているか確認してください。"
            ) from None
        if not uri:  # 未指定: USB 直結の Pluto を自動検出 (macOS は RNDIS 非対応で ip: が使えないことが多い)
            import iio  # noqa: PLC0415
            found = [u for u, d in iio.scan_contexts().items() if "PlutoSDR" in d or "0456:b673" in d]
            uri = next((u for u in found if u.startswith("usb:")), found[0] if found else "ip:192.168.2.1")
            print(f"[info] uri={uri}")
        try:
            sdr = adi.Pluto(uri)
            sdr.sample_rate = int(fs)
            sdr.rx_lo = int(lo)
            sdr.rx_rf_bandwidth = int(fs)
            sdr.rx_buffer_size = int(n)
            sdr.rx_enabled_channels = [0]
            sdr.gain_control_mode_chan0 = "manual"
            sdr.rx_hardwaregain_chan0 = float(gain)
            for _ in range(5):  # 設定直後のバッファは捨てる
                sdr.rx()
        except Exception as e:
            raise SystemExit(
                f"[エラー] PlutoSDR に接続できません (uri={uri}): {type(e).__name__}: {e}\n"
                "  - USB 接続と電源を確認\n"
                "  - `ping 192.168.2.1` が通るか確認 (USB の場合)\n"
                "  - `iio_info -s` でデバイスが見えるか確認、--uri を指定 (例 --uri usb:1.5.5 / ip:pluto.local)"
            ) from None
        self.sdr = sdr

    def read(self):
        return self.sdr.rx()

    def close(self):
        try:
            del self.sdr
        except Exception:
            pass


# ---------------------------------------------------------------- 出力
CLIP_DBFS = -10.0  # 総電力がこれを超えたら入力過大 (ゲインを下げる)


def fmt_line(m, args):
    o = args.cal - args.gain
    warn = "  [入力過大: --gain を下げてください]" if m["total"] > CLIP_DBFS else ""
    return (
        f"ch_power={m['ch_power'] + o:.1f} dBm ({args.chbw / 1e3:.0f}kHz)  "
        f"peak={m['peak_f'] / 1e6:.4f} MHz {m['peak_p'] + o:.1f} dBm  "
        f"noise_floor={m['noise'] + o:.1f} dBm/bin  [{m['ch_power']:.1f} dBFS]{warn}"
    )


def run_headless(src, spec, args):
    t0 = time.monotonic()
    t_print = t0 + 1.0
    while True:
        spec.process(src.read())
        now = time.monotonic()
        if now >= t_print:
            t_print += 1.0
            m = spec.metrics()
            print(fmt_line(m, args), flush=True)
            if isinstance(src, SimSource):
                e = src.expected()
                band = spec.band_power(src.band_f, src.band_bw)
                print(
                    f"  [sim check] tone@fc {m['p_fc']:.2f} (exp {e['tone']:.2f}) / peak {m['peak_p']:.2f} dBFS | "
                    f"band@{src.band_f / 1e6:.1f}MHz 200k {band:.2f} (exp {e['band']:.2f}) dBFS | "
                    f"noise {m['noise']:.2f} (exp {e['noise_bin']:.2f}) dBFS/bin | total {m['total']:.2f} dBFS",
                    flush=True,
                )
        if args.duration and now - t0 >= args.duration:
            break


def run_gui(src, spec, args):
    import pyqtgraph as pg  # noqa: PLC0415
    from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: PLC0415

    app = QtWidgets.QApplication(sys.argv)
    pg.setConfigOptions(antialias=False)
    win = QtWidgets.QWidget()
    win.setWindowTitle(f"PlutoSDR Spectrum  fc={args.fc / 1e6:.3f} MHz{'  [SIM]' if args.sim else ''}")
    lay = QtWidgets.QVBoxLayout(win)

    big = QtWidgets.QLabel("---")
    f = QtGui.QFont()
    f.setPointSize(20)
    f.setBold(True)
    big.setFont(f)
    sub = QtWidgets.QLabel("")
    f2 = QtGui.QFont()
    f2.setPointSize(13)
    sub.setFont(f2)
    lay.addWidget(big)
    lay.addWidget(sub)

    pw = pg.PlotWidget()
    pw.setLabel("bottom", "周波数", units="MHz")
    pw.setLabel("left", "dBm")
    pw.showGrid(x=True, y=True, alpha=0.3)
    pw.setYRange(-130 + args.cal - args.gain, args.cal - args.gain)
    fx = spec.freqs / 1e6
    pw.setXRange(fx[0], fx[-1], padding=0)
    pw.addLegend()
    region = pg.LinearRegionItem(
        values=((args.fc - args.chbw / 2) / 1e6, (args.fc + args.chbw / 2) / 1e6),
        movable=False, brush=pg.mkBrush(255, 200, 0, 40), pen=pg.mkPen(None),
    )
    pw.addItem(region)
    pw.addItem(pg.InfiniteLine(pos=args.fc / 1e6, angle=90, pen=pg.mkPen((255, 200, 0), width=1, style=QtCore.Qt.PenStyle.DashLine)))
    max_curve = pw.plot(pen=pg.mkPen((255, 80, 80), width=1), name="Max Hold")
    avg_curve = pw.plot(pen=pg.mkPen((80, 200, 255), width=1), name=f"Avg ({args.avg})")
    peak_dot = pg.ScatterPlotItem(size=9, brush=pg.mkBrush(255, 255, 255))
    pw.addItem(peak_dot)
    lay.addWidget(pw, 1)

    row = QtWidgets.QHBoxLayout()
    btn = QtWidgets.QPushButton("Max Hold リセット (R)")
    btn.clicked.connect(spec.reset_max)
    row.addWidget(btn)
    row.addStretch(1)
    row.addWidget(QtWidgets.QLabel(
        f"LO={(args.fc + args.lo_offset) / 1e6:.3f} MHz  fs={args.fs / 1e6:.2f} MHz  FFT={args.fft} "
        f"(RBW≈{spec.enbw_bins * spec.df:.0f} Hz)  gain={args.gain} dB  cal={args.cal} dB"
    ))
    lay.addLayout(row)
    QtGui.QShortcut(QtGui.QKeySequence("R"), win, activated=spec.reset_max)

    state = {"last_text": 0.0}

    def tick():
        try:
            spec.process(src.read())
        except Exception as e:  # 実機の一時エラーで落とさない
            sub.setText(f"読み込みエラー: {e}")
            return
        o = args.cal - args.gain
        avg_curve.setData(fx, spec.avg_trace() + o)
        max_curve.setData(fx, spec.max_trace + o)
        now = time.monotonic()
        if now - state["last_text"] >= 0.2:
            state["last_text"] = now
            m = spec.metrics()
            big.setText(f"Channel Power {m['ch_power'] + o:.1f} dBm  ({args.fc / 1e6:.3f} MHz ± {args.chbw / 2e3:.0f} kHz)")
            sub.setText(
                ("⚠ 入力過大: --gain を下げてください   " if m["total"] > CLIP_DBFS else "")
                + f"Peak {m['peak_f'] / 1e6:.4f} MHz {m['peak_p'] + o:.1f} dBm   "
                f"Noise {m['noise'] + o:.1f} dBm/bin   ({m['ch_power']:.1f} dBFS)"
            )
            peak_dot.setData([m["peak_f"] / 1e6], [float(spec.avg_trace()[int(np.argmin(np.abs(spec.freqs - m['peak_f'])))]) + o])

    timer = QtCore.QTimer()
    timer.timeout.connect(tick)
    timer.start(20)
    if args.duration:
        QtCore.QTimer.singleShot(int(args.duration * 1000), app.quit)
    win.resize(1100, 650)
    win.show()
    app.exec()


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="PlutoSDR スペアナ (916.8 MHz 付近の電力測定)")
    ap.add_argument("--uri", default=None, help="省略時は USB の Pluto を自動検出 (例 usb:0.8.5 / ip:192.168.2.1)")
    ap.add_argument("--fc", type=float, default=916.8e6, help="中心周波数 Hz")
    ap.add_argument("--fs", type=float, default=2.4e6, help="サンプルレート (スパン) Hz")
    ap.add_argument("--fft", type=int, default=4096, help="FFT 点数")
    ap.add_argument("--gain", type=float, default=30.0, help="手動 RF ゲイン dB")
    ap.add_argument("--avg", type=int, default=10, help="指数移動平均の回数 (alpha=1/avg)")
    ap.add_argument("--chbw", type=float, default=200e3, help="チャネル電力の積分帯域 Hz")
    ap.add_argument("--cal", type=float, default=2.5, help="校正オフセット dB (dBm = dBFS + cal - gain)。既定は熱雑音基準の概算")
    ap.add_argument("--lo-offset", type=float, default=300e3, help="LO = fc + この値 (DC スパイク回避)")
    ap.add_argument("--sim", action="store_true", help="実機なしで合成信号")
    ap.add_argument("--headless", action="store_true", help="GUI なしで 1 秒ごとに数値出力")
    ap.add_argument("--duration", type=float, default=0.0, help="秒数経過で終了 (0=無限)")
    args = ap.parse_args()

    if abs(args.lo_offset) + args.chbw / 2 > args.fs / 2:
        ap.error("fc±chbw/2 がスパン外です (--lo-offset / --fs を見直してください)")

    lo = args.fc + args.lo_offset
    spec = Spectrum(args.fft, args.fs, lo, args.fc, args.chbw, args.avg)
    src = SimSource(args.fft, args.fs, lo, args.fc) if args.sim else PlutoSource(args.uri, args.fft, args.fs, lo, args.gain)
    try:
        (run_headless if args.headless else run_gui)(src, spec, args)
    except KeyboardInterrupt:
        pass
    finally:
        if hasattr(src, "close"):
            src.close()


if __name__ == "__main__":
    main()
