# pluto_spectrum

PlutoSDRで916.8 MHz付近のチャネル電力（dBm）を見る簡易スペアナ

![画面（--sim）](docs/screenshot.png)

## 準備

Pythonのライブラリは初回起動時にuvが入れる。

### macOS（Apple Silicon）

[uv](https://docs.astral.sh/uv/)（[Homebrew](https://brew.sh/ja/) を使用）

```bash
brew install uv
```

[libiio 0.26](https://github.com/analogdevicesinc/libiio/releases/tag/v0.26)（インストール時に管理者パスワードが必要）

```bash
curl -LO https://github.com/analogdevicesinc/libiio/releases/download/v0.26/libiio-0.26.ga0eca0d-macOS-13-arm64.pkg
sudo installer -pkg libiio-0.26.ga0eca0d-macOS-13-arm64.pkg -target /
```

Intel Macは、ファイル名の `arm64` を `x64` に読み替える。

### Windows（動作未確認）

1. uvを入れる

   ```powershell
   winget install --id=astral-sh.uv -e
   ```

2. [libiio-0.26.ga0eca0d2-setup.exe](https://github.com/analogdevicesinc/libiio/releases/download/v0.26/libiio-0.26.ga0eca0d2-setup.exe) を実行する
3. [PlutoのUSBドライバ](https://github.com/analogdevicesinc/plutosdr-m2k-drivers-win/releases/latest) を実行する

### 確認

PlutoをUSBでつないで実行する。

```bash
uv run --no-project --with "pylibiio<1" python -c "import iio; print(iio.version, iio.scan_contexts())"
```

`PlutoSDR` を含む行が出れば準備完了。`{}` ならPlutoが見えていない。

## 使い方

```bash
uv run pluto_spectrum.py --gain 0
```

| やりたいこと | オプション |
|---|---|
| 実機なしで試す | `--sim` |
| 数値だけ出す | `--headless` |
| 中心周波数を変える | `--fc 920.6e6` |
| 積分帯域を変える | `--chbw 400e3` |
| 接続先を指定する | `--uri usb:0.8.5` |

`R` キーでMax Holdをリセット。全オプションは `--help`。

## ゲインの決め方

```mermaid
flowchart LR
    A["--gain 0 で起動"] --> B{"⚠ 入力過大?"}
    B -- 出る --> C["ゲインを下げる<br/>0でも出るならアッテネータを入れ<br/>減衰量を --cal に足す"]
    B -- 出ない --> D{"信号がノイズに<br/>埋もれる?"}
    D -- はい --> E["--gain を上げる<br/>（最大71）"]
    E --> B
    D -- いいえ --> G["測定"]
```

入力過大のまま測ると、電力が実際より低く出る。

## dBmの校正

```
dBm = dBFS + cal − gain
```

`--cal` の既定値2.5 dBは、ノイズフロアから求めた概算値（雑音指数4 dBを仮定、誤差の目安は±3 dB）。

校正済みのスペアナと同じ信号を測り、差を足す。

```
新しい cal = 今の cal + (スペアナの値 − Plutoの値)
```

測定に使うゲインで校正する。

## つながらないとき

| 症状 | 対処 |
|---|---|
| macOSで `192.168.2.1` に届かない | `--uri` を付けずに起動する（USB直結になる） |
| USBでも見つからない | Plutoを使っている他のアプリを閉じる |
| libiioを読み込めない | libiioを0.xにする（1.xは非対応） |
