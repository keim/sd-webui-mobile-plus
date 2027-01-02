# SD WebUI Mobile Plus

[![JP](https://img.shields.io/badge/lang-JP-22a565.svg)](README.md) [![EN](https://img.shields.io/badge/lang-EN-1f6feb.svg)](README.en.md)

AUTOMATIC1111 Stable Diffusion WebUI をスマートフォン向けに最適化する拡張です。レイアウト変更だけでなく、様々な入力補助機能により文字入力を極力少なくして、ソフトウェアキーボードの煩わしさを緩和します。

## 概要

- 狭い画面で作業しやすいようにカスタマイズされたスタイルシートを挿入
- インターフェイスを整理して機能毎に画面を切り替える方式を採用する事で作業を効率化
- txt2img、img2img、saved の履歴ファイルを選択してパラメータを復元
- シンプルなテキストスニペット機能。よく使う文字列を登録して、1クリックで挿入/除去
- 単語単位のカーソル移動・範囲選択機能、選択範囲をカッコで囲う機能、重み表現の増減機能
- 基準ピクセルサイズ・ブロックサイズ・アスペクト比から、最適な画角を計算して設定する機能
- Android Chrome の localhost 環境で、WebUI 全体を PWA としてインストール可能
- 画面を効率よく利用するために､フルスクリーンモードを維持する機能（実験的）
- セッションを維持できないモバイルブラウザ向けに、主要パラメータの自動保存･復元に対応
- その他、ソフトウェアキーボード出現を抑制や、OSによる参照フォルダ制限の回避など

## インストール

### URL から導入

1. WebUI の Extensions を開く
2. Install from URL を選択
3. 下記 URL を入力

```text
https://github.com/keim/sd-webui-mobile-plus
```

4. Install を実行
5. WebUI を再起動

### 手動導入

```bash
cd stable-diffusion-webui/extensions
git clone https://github.com/keim/sd-webui-mobile-plus
```

導入後に WebUI を再起動してください。

## 使い方

### 1. モバイルUIの有効化

- 画面幅 768px 以下で「InjectCSS」ボタンと「new interface!」リンクが画面下部に表示されます。
- PWA の条件を満たす環境では、同じパネルに「Install App」ボタンが表示されます。
- ボタンクリックで操作パネルが出現します。

#### PWA としてインストール

- 初期対応ブラウザは Android Chrome です。
- installable になる条件は、localhost または HTTPS の secure context であることです。
- この拡張は WebUI 全体を PWA 化しますが、オフライン対応はキャッシュ済み UI と静的アセットの再表示に限定されます。
- 生成処理、履歴 API、外部画像取得は WebUI バックエンドが必要なため、オフラインでは利用できません。
- `Install App` ボタンが無効な場合は、Chrome 側のインストールプロンプトがまだ利用できないか、ブラウザメニューからのインストールに切り替わっています。

### 2. SP+ パネルの主な機能

- Generate: 現在のタブで生成実行（生成前に現在設定を保存）
- Switch / メニュー切替（文字入力支援モード、設定支援モード）
- Negative / Render / Sampler / Batch / Checkpoints / Lora: 表示UIの切替
- txt2img / img2img / saved: 履歴ファイルの参照・設定復元
- prev / select / next / emph / -0.1 / +0.1: 単語選択と強調編集
- Size: 基準ピクセルサイズ・ブロックサイズ・アスペクト比からサイズを設定
- ExtractCSS: モバイルUIモードの解除

### 3. 表示UI切り替え機能

- `Negative`:
   ネガティブプロンプト入力欄を中心にした表示に切り替えます。
- `Render`:
   解像度やimg2img元画像など画像設定に切り替えます。
- `Sampler`:
   Sampler / Schedule Type / Steps / CFG / Seed などの生成用設定に切り替えます。
- `Batch`:
   バッチ系設定（count / size など）に切り替えます。
- `Checkpoints` / `Lora`:
   追加タブ (`checkpoints` / `lora`) の表示状態に切り替えます。
- `Switch`:
   メニュー項目を「文字入力支援モード」「設定支援モード」に切り替えます。

### 4. 単語操作機能

- `prev` / `next`:
   前後の単語へ移動します。
- `select`:
   選択状態を維持しながら単語移動します。
- `emph`:
   選択中の語句を `( ... )` で囲み、重み表現を整形します。
- `-0.1` / `+0.1`:
   カーソル位置より後で最初に出現するを重み表現を 0.1 単位で増減します（例: `(word:1.2)`）。

### 5. 履歴呼び出し機能

- 参照元は 3 種類です。
   - `txt2img`: txt2img 出力履歴
   - `img2img`: img2img 出力履歴
   - `saved`: outdir_save 配下の保存履歴
- 画像メタ情報（Prompt / Size / Steps / Sampler / CFG / Seed / Schedule Type / Denoising など）を読み取り、UIへ反映します。
- クリップ一覧は無限スクロール方式で、1ページ 30 件ずつ追加読み込みします。
- `Apply Seed Value` のチェックを OFF にすると、履歴適用時に Seed は適用せず生成ごとに再抽選できます。

### 6. テキストスニペットの登録・挿入・除去機能

- スニペットは `sspp_text_list` として LocalStorage に保存されます。
- `Text` メニューで一覧を表示し、ラベルクリックで現在のプロンプトへ挿入します。
- 同一文言（重み表現の数字と連続する空白文字は対象外）が既に含まれる場合はトグル動作で除去します。
- 各行の編集ボタンから、編集・削除（空文字入力）を行えます。

### 7. パラメータ保存と復元

- `Generate` 実行時に LocalStorage へ現在設定を保存します。
   - 保存先: `sspp_sdWebUIParameters`
   - 保存対象:
      - model
      - txt2img/img2img の width, height, steps, sampler, cfg_scale, seed, schedule_type
      - img2img の denoising_strength
      - img2img の画像URL
- InjectCSS 有効中は、10秒ごとに現在タブの positive prompt を自動バックアップします。
   - 保存先: `sspp_txt2img_prompt`, `sspp_img2img_prompt`
- InjectCSS 有効化時に `restoreBackupParameters()` が実行され、
   現在の txt2img/img2img prompt とバックアップが異なる場合のみ確認ダイアログを表示します。
- ダイアログで OK を選ぶと `loadCurrentParameters()` を実行し、保存済み設定を一括復元します。


## 対応タブ

- txt2img
- img2img
- extras（Generate ボタン実行の対象として対応）

## 単独アプリとして使う（Termux 等）

ワークベンチ UI は SD 拡張としてだけでなく、単独の Starlette アプリとしても起動できます。コードは拡張と同一で、入口（`standalone.py`）と設定だけが異なります。Forge を起動しなくてもマンガ編集・画像加工・アーカイブ・スタンプ・フォント・履歴が使え、SD API（リモートの illu 等）に到達できれば生成もできます。到達できない場合や無効な機能（AI 補助・モデル管理・Civitai）はグレーアウト表示になります。

Termux での起動例:

```bash
pkg install python python-pillow git
pip install starlette uvicorn
git clone https://github.com/keim/sd-webui-mobile-plus
cd sd-webui-mobile-plus
python standalone.py --sdapi http://<illu-host>:7860
```

スマホのブラウザで `http://127.0.0.1:7861/mobileplus/` を開きます（localhost は secure context のため PWA インストールも可能です）。更新は `git pull` のみで、フロントエンドはビルド済み同梱のためスマホ側でのビルドは不要です。

`standalone.py` は自身を監督プロセスとして子サーバーを起動します。パラメータペインのリロードボタンの隣に「サーバー」ボタン（standalone でのみ表示）が現れ、**更新して再起動**（子停止後に `git pull --ff-only`、失敗時は旧版で再起動）／**再起動**／**停止**（完全停止、再起動は Termux でコマンド再実行）ができます。生成中ジョブがある場合は警告確認後に続行します。自動ロールバックは無いため、新版が起動できない場合は Termux で `git reset --hard <更新前のコミット>` して手動復帰してください（更新前後のコミットは結果トーストとログに残ります）。

主な設定（CLI フラグ／環境変数 `MOBILE_PLUS_*`／`mobile-plus.json`）:

- `--host` / `--port`: 待受（既定 `127.0.0.1:7861`。認証が無いため localhost 以外への公開は非推奨）
- `--sdapi`: SD API の URL（既定 `http://127.0.0.1:7860`）
- `--data-dir`: 状態の保存先（既定 `~/.mobile-plus/workbench-data`）
- `--checkpoint-dir` / `--lora-dir`: モデルフォルダを指定するとモデル管理が有効化
- `--enable-ai` / `--enable-model-management` / `--enable-civitai`: 機能グループの有効化

## プロジェクト構成

```text
sd-webui-mobile-plus/
   scripts/
      mobile-plus.py
      panel.html
   javascript/
      responsive_design.js
      modules/
         file_info_api.js
         geminiapi.js
         sd_generated_image.js
         size_selector.js
         ui_controller.js
         word_operations.js
   responsive.css
   style.css
   svg/
   LICENSE
   README.md
```

## 補足

- PNG 解析による履歴取得上限は `scripts/mobile-plus.py` の `MAX_IMAGES`（現状 200）
- WebUI 側の DOM 構造変更によって、一部セレクタ調整が必要になる場合があります
- PWA 用 service worker は拡張から配信されますが、キャッシュ対象は Mobile+ の静的資産と一部 UI シェルのみです
- 別端末から `http://192.168.x.x:7860` のような平文 HTTP で接続する場合、Android Chrome では PWA インストール対象になりません

## ライセンス

MIT License

---

## 📞 Support

- **Issues**: [GitHub Issues](https://github.com/keim/sd-webui-mobile-plus/issues)
- **Discussions**: [GitHub Discussions](https://github.com/keim/sd-webui-mobile-plus/discussions)

---

<div align="center">

**Made with passion for mobile AI art generation**

⭐ Star this repository if you find it useful!

</div>
