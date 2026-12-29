# FileCleaner

指定したフォルダの不要ファイルと、ブラウザやWindowsのキャッシュを探して削除するWindows用ツールです。
見つかった項目を一覧で確認してから、ごみ箱へ移動します。

## 必要なもの

- Windows 10 / 11（64ビット）
- Python 3.7以降（tkinterを含むもの）。追加のライブラリは不要です

exeはこのリポジトリに含みません。PyInstallerを入れたAnaconda3（`%USERPROFILE%\Anaconda3`）があれば、`build_exe.bat` で `dist\FileCleaner.exe` を作れます。exeはPythonのないPCでも動きます。

動作確認はPython 3.7で行っています。

## 使い方

1. `FileCleaner.exe` を開くか、`python file_cleaner_gui.py` を実行します。
2. フォルダと、探す種類を選んで「検索」を押します。ブラウザやWindowsのキャッシュだけなら、フォルダの指定は不要です。
3. 残したい項目のチェックを外し、「選択した n 件を削除」を押します。

見出しのクリックで並べ替え、右クリックで場所を開けます。絞り込み中は、表示されている項目だけが削除の対象です。

コマンドでも使えます。`--delete` を付けなければ、一覧を表示するだけです。

```
python file_cleaner.py フォルダ
python file_cleaner.py フォルダ --delete
python file_cleaner.py --system
```

## 探すもの

| 種類 | 対象 | 初期設定 |
|---|---|---|
| キャッシュ | `__pycache__`、`.pytest_cache`、`.mypy_cache`、元の `.py` がある `.pyc` など | オン |
| 一時ファイル | `*.tmp`、`*.temp`、`~$*`、`*.crdownload` | オン |
| OSの自動生成ファイル | `Thumbs.db`、`.DS_Store` など | オン |
| ログ、バックアップ、Jupyterチェックポイント、空のフォルダ | `*.log`、`*.bak`、`*.old`、`*~` など | オフ |
| ブラウザのキャッシュ | Chrome、Edge、Brave、Vivaldi、Opera、Firefox | オン |
| Windowsの一時ファイル・キャッシュ | TEMP、`Windows\Temp`、INetCache、DirectX | オン |

Cookie、履歴、パスワードは対象にしません。実際の環境で検索を確かめたブラウザは、ChromeとEdgeだけです。

## 誤削除を防ぐ仕組み

- System32などWindowsの動作に必要な場所は、候補に出しません
- Program FilesやAppDataなどで見つかった項目は「要注意」に分け、チェックなしで表示します。「完全に削除」を選んでも、必ずごみ箱へ移動します
- `.git`、`node_modules`、リンク先のフォルダは調べません
- 更新から1日以内の一時ファイル、ログ、バックアップは除きます（日数は変更できます）
- 削除の直前に、検索後に変更されていないかを確認します
- 起動中のブラウザのキャッシュは削除しません

## 注意

- 「ごみ箱を使わず完全に削除」を選ぶと、元に戻せません
- Dropboxなど同期フォルダの中は、リンクとして扱われて対象外になることがあります
- 削除する前に、必ず一覧の内容を確認してください

## ファイル構成

| ファイル | 内容 |
|---|---|
| `file_cleaner.py` | 検索と削除の本体、コマンド版 |
| `file_cleaner_gui.py` | 画面 |
| `test_file_cleaner.py` | テスト（`python -m unittest test_file_cleaner`） |
| `build_exe.bat` | exeの作成 |

## ライセンス

[MIT License](LICENSE)

このツールは [Claude Code](https://claude.com/claude-code) を使って作成しました。
